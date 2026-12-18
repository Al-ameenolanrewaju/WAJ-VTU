"""Owner-only Telegram command to set a data plan's provider cost before markup."""
import json
import logging
import re
from decimal import Decimal

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog

logger = logging.getLogger("waj.owner_telegram.set_plan_cost")
PENDING_KEY = "TELEGRAM_PENDING_SET_PLAN_COST"
NETWORKS = ("MTN", "AIRTEL", "GLO", "9MOBILE")
_SET_RE = re.compile(
    r"^\\s*(?:set|enable)\\s+(?P<network>MTN|AIRTEL|GLO|9MOBILE)\\s+"
    r"(?P<size>\\d+(?:\\.\\d+)?\\s*(?:GB|MB))\\s+"
    r"(?P<period>daily|weekly|monthly)\\s+(?:at|to|cost\\s+to)\\s*₦?\\s*"
    r"(?P<amount>\\d+(?:,\\d{3})*(?:\\.\\d{1,2})?)\\s*$",
    re.IGNORECASE,
)


def _size_key(value):
    match = re.search(r"(\\d+(?:\\.\\d+)?)\\s*(GB|MB)", str(value or ""), re.IGNORECASE)
    if not match:
        return ""
    amount = Decimal(match.group(1))
    if match.group(2).upper() == "GB":
        amount *= Decimal("1000")
    return str(amount.normalize())


def _pending():
    return MarketingSetting.query.filter_by(key=PENDING_KEY).first()


def _build_item(network, size, period, amount):
    from provider import _fetch_swiftbills_data_variations

    days_by_period = {"daily": "1", "weekly": "7", "monthly": "30"}
    wanted_size = _size_key(size)
    wanted_days = days_by_period[period.lower()]
    plans = _fetch_swiftbills_data_variations(network) or []
    matches = []
    for plan in plans:
        name = str(plan.get("name") or "")
        if _size_key(name) != wanted_size:
            continue
        days = re.search(r"\\((\\d+)\\s*days?\\)", name, re.IGNORECASE)
        if days and days.group(1) == wanted_days and str(plan.get("variation_code") or "").strip():
            matches.append(plan)
    unique = {str(p.get("variation_code")): p for p in matches}
    if len(unique) != 1:
        if not unique:
            raise ValueError(f"No live {network} {size} {period} plan matched. Include the exact network, size and validity.")
        raise ValueError(f"More than one {network} {size} {period} plan matched. No change prepared.")
    plan = next(iter(unique.values()))
    service_type = f"DATA_{network}"
    plan_code = str(plan["variation_code"]).strip()
    override = PlanPriceOverride.query.filter_by(service_type=service_type, plan_code=plan_code).first()
    current_cost = (
        Decimal(str(override.custom_cost))
        if override is not None and override.custom_cost is not None
        else Decimal(str(plan.get("variation_amount") or 0))
    )
    new_cost = Decimal(amount.replace(",", ""))
    if not current_cost.is_finite() or current_cost <= 0 or not new_cost.is_finite() or new_cost <= 0 or new_cost > Decimal("1000000"):
        raise ValueError("The current or proposed provider cost is invalid.")
    return {
        "service_type": service_type,
        "plan_code": plan_code,
        "plan_name": str(plan.get("name") or f"{network} {size} {period}"),
        "old_cost": str(current_cost.quantize(Decimal("0.01"))),
        "new_cost": str(new_cost.quantize(Decimal("0.01"))),
    }


def process_set_plan_cost(text):
    """Return (reply, has_preview, handled); the amount is provider cost before markup."""
    match = _SET_RE.match(str(text or ""))
    if not match:
        # Recognize incomplete set/enable commands so they get useful guidance, not generic help.
        if re.match(r"^\\s*(?:set|enable)\\b", str(text or ""), re.IGNORECASE):
            return (
                "⚠️ Specify the network, plan size, validity and provider cost. Example: "
                "'Enable MTN 5GB monthly at ₦1,850'. The amount is before customer markup.",
                False, True,
            )
        return None, False, False
    other_pending = MarketingSetting.query.filter(
        MarketingSetting.key.in_([
            "TELEGRAM_PENDING_SCREENSHOT_PRICE_UPDATE",
            "TELEGRAM_PENDING_MANUAL_PRICE_ADJUSTMENT",
        ])
    ).first()
    if _pending() is not None or other_pending is not None:
        return "⚠️ Another price update is already awaiting approval. Approve or cancel it first.", False, True
    try:
        item = _build_item(
            match.group("network").upper(), match.group("size"),
            match.group("period").lower(), match.group("amount"),
        )
    except ValueError as exc:
        return f"⚠️ {exc} No prices were changed.", False, True
    payload = {"item": item}
    db.session.add(MarketingSetting(
        key=PENDING_KEY,
        value=json.dumps(payload, ensure_ascii=False),
        description="Pending Telegram provider cost override before markup",
    ))
    db.session.commit()
    reply = (
        "🧾 SET PROVIDER COST PREVIEW\\n\\n"
        "No database changes have been made yet.\\n\\n"
        f"{item['plan_name']}\\n"
        f"Current provider cost: ₦{Decimal(item['old_cost']):,.2f}\\n"
        f"New provider cost: ₦{Decimal(item['new_cost']):,.2f}\\n\\n"
        "This is the cost BEFORE markup. Existing markup rules will calculate the customer selling price.\\n\\n"
        "Approve this change, or cancel it."
    )
    return reply, True, True


def set_plan_cost_keyboard():
    return {"inline_keyboard": [[
        {"text": "✅ Approve cost", "callback_data": "set_plan_cost:approve"},
        {"text": "❌ Cancel", "callback_data": "set_plan_cost:cancel"},
    ]]}


def apply_pending_set_plan_cost():
    row = _pending()
    if row is None:
        return "There is no pending provider cost update."
    try:
        item = json.loads(row.value or "{}").get("item") or {}
        plan = PlanPriceOverride.query.filter_by(
            service_type=item["service_type"], plan_code=item["plan_code"]
        ).with_for_update().first()
        if plan is None:
            plan = PlanPriceOverride(
                service_type=item["service_type"], plan_code=item["plan_code"],
                plan_name=item["plan_name"], custom_cost=None,
                custom_price=None, is_active=True,
            )
            db.session.add(plan)
        new_cost = Decimal(item["new_cost"])
        if not new_cost.is_finite() or new_cost <= 0 or new_cost > Decimal("1000000"):
            raise ValueError("Invalid provider cost.")
        plan.plan_name = item["plan_name"]
        plan.custom_cost = new_cost
        plan.custom_price = None
        db.session.add(AdminAuditLog(
            username="telegram_owner",
            action="telegram_set_plan_provider_cost",
            success=True,
            reason=f"Set provider cost to ₦{new_cost} for {item['plan_name']}"[:255],
        ))
        db.session.delete(row)
        db.session.commit()
        try:
            from services.deal_service import sync_daily_deal_price
            sync_daily_deal_price()
        except Exception:
            logger.exception("Daily deal sync failed after setting Telegram provider cost")
        return (
            f"✅ {item['plan_name']} provider cost set to ₦{new_cost:,.2f}. "
            "Existing markup rules still determine the customer selling price."
        )
    except Exception:
        db.session.rollback()
        logger.exception("Telegram provider cost update failed")
        raise


def cancel_pending_set_plan_cost():
    row = _pending()
    if row is not None:
        db.session.delete(row)
        db.session.commit()
    return "❌ Provider cost update cancelled. No prices were changed."

"""Owner-only natural-language manual data-plan cost adjustments."""
import json
import logging
import re
from decimal import Decimal, InvalidOperation

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog

logger = logging.getLogger("waj.owner_telegram.manual_pricing")
PENDING_KEY = "TELEGRAM_PENDING_MANUAL_PRICE_ADJUSTMENT"
NETWORKS = ("MTN", "AIRTEL", "GLO", "9MOBILE")

# Supported examples:
#   increase MTN 1GB weekly by ₦10
#   add ₦5 to MTN 2GB monthly
#   reduce MTN 500MB weekly by 5
_ADJUST_RE = re.compile(
    r"^\s*(?P<verb>increase|raise|add|reduce|decrease|subtract)\s+"
    r"(?:(?P<network>MTN|AIRTEL|GLO|9MOBILE)\s+"
    r"(?P<size>\d+(?:\.\d+)?\s*(?:GB|MB))\s+"
    r"(?P<period>weekly|monthly)\s+by\s+₦?\s*(?P<amount>\d+(?:\.\d{1,2})?)"
    r"|₦?\s*(?P<amount_first>\d+(?:\.\d{1,2})?)\s+to\s+"
    r"(?P<network_first>MTN|AIRTEL|GLO|9MOBILE)\s+"
    r"(?P<size_first>\d+(?:\.\d+)?\s*(?:GB|MB))\s+"
    r"(?P<period_first>weekly|monthly))\s*$",
    re.IGNORECASE,
)


def _pending():
    return MarketingSetting.query.filter_by(key=PENDING_KEY).first()


def _size_key(value):
    match = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", str(value or ""), re.IGNORECASE)
    if not match:
        return ""
    amount = Decimal(match.group(1))
    if match.group(2).upper() == "GB":
        amount *= Decimal("1000")
    return str(amount.normalize())


def _make_plan_preview(network, size, period, delta, verb):
    from provider import _fetch_swiftbills_data_variations

    plans = _fetch_swiftbills_data_variations(network) or []
    wanted_size = _size_key(size)
    wanted_days = "7" if period.lower() == "weekly" else "30"
    matches = []
    for plan in plans:
        name = str(plan.get("name") or "")
        normalized = _size_key(name)
        if wanted_size not in normalized:
            continue
        days = re.search(r"\((\d+)\s*days?\)", name, re.IGNORECASE)
        if not days or days.group(1) != wanted_days:
            continue
        code = str(plan.get("variation_code") or "").strip()
        if code:
            matches.append(plan)

    # Do not guess between provider plans that share size and duration.
    unique = {str(item.get("variation_code")): item for item in matches}
    if len(unique) != 1:
        if not unique:
            raise ValueError(f"No live {network} {size} {period} plan matched. Check the network, size and validity.")
        raise ValueError(f"More than one {network} {size} {period} plan matched. No change prepared.")

    plan = next(iter(unique.values()))
    service_type = f"DATA_{network}"
    plan_code = str(plan["variation_code"]).strip()
    override = PlanPriceOverride.query.filter_by(
        service_type=service_type, plan_code=plan_code
    ).first()
    old_cost = (
        Decimal(str(override.custom_cost))
        if override is not None and override.custom_cost is not None
        else Decimal(str(plan.get("variation_amount") or 0))
    )
    amount = Decimal(delta)
    if old_cost <= 0 or amount <= 0:
        raise ValueError("The current plan cost or adjustment amount is invalid.")
    operation = "subtract" if verb.lower() in {"reduce", "decrease", "subtract"} else "add"
    new_cost = old_cost - amount if operation == "subtract" else old_cost + amount
    if new_cost <= 0 or new_cost > Decimal("1000000"):
        raise ValueError("That adjustment would create an invalid plan cost.")
    return {
        "service_type": service_type,
        "plan_code": plan_code,
        "plan_name": str(plan.get("name") or f"{network} {size} {period}"),
        "old_cost": str(old_cost.quantize(Decimal("0.01"))),
        "new_cost": str(new_cost.quantize(Decimal("0.01"))),
        "adjustment": str(amount.quantize(Decimal("0.01"))),
        "operation": operation,
    }


def process_manual_price_adjustment(text):
    """Return (reply, has_preview, handled). Unmatched text is left for normal bot commands."""
    match = _ADJUST_RE.match(str(text or ""))
    if not match:
        return None, False, False
    screenshot_pending = MarketingSetting.query.filter_by(
        key="TELEGRAM_PENDING_SCREENSHOT_PRICE_UPDATE"
    ).first()
    if _pending() is not None or screenshot_pending is not None:
        return (
            "⚠️ A price update is already awaiting approval. Approve or cancel it before preparing another one.",
            False,
            True,
        )
    network = (match.group("network") or match.group("network_first")).upper()
    size = match.group("size") or match.group("size_first")
    period = (match.group("period") or match.group("period_first")).lower()
    amount = match.group("amount") or match.group("amount_first")
    verb = match.group("verb") or "add"
    try:
        item = _make_plan_preview(network, size, period, amount, verb)
    except ValueError as exc:
        return f"⚠️ {exc} No prices were changed.", False, True
    payload = {"items": [item], "source": "manual_adjustment"}
    row = MarketingSetting(
        key=PENDING_KEY,
        value=json.dumps(payload, ensure_ascii=False),
        description="Pending Telegram manual plan cost adjustment",
    )
    db.session.add(row)
    db.session.commit()
    old = Decimal(item["old_cost"])
    new = Decimal(item["new_cost"])
    sign = "+" if item["operation"] == "add" else "−"
    reply = (
        "🧾 MANUAL PRICE ADJUSTMENT PREVIEW\n\n"
        "No database changes have been made yet.\n\n"
        f"{item['plan_name']}\n"
        f"Current cost: ₦{old:,.2f}\n"
        f"Adjustment: {sign}₦{Decimal(item['adjustment']):,.2f}\n"
        f"Proposed cost: ₦{new:,.2f}\n\n"
        "Existing markup rules will continue to determine the customer selling price.\n\n"
        "Approve this adjustment, or cancel it."
    )
    return reply, True, True


def manual_adjustment_keyboard():
    return {
        "inline_keyboard": [[
            {"text": "✅ Approve adjustment", "callback_data": "manual_price_adjustment:approve"},
            {"text": "❌ Cancel", "callback_data": "manual_price_adjustment:cancel"},
        ]]
    }


def apply_pending_manual_adjustment():
    row = _pending()
    if row is None:
        return "There is no pending manual price adjustment."
    try:
        payload = json.loads(row.value or "{}")
        items = payload.get("items") or []
        if len(items) != 1:
            raise ValueError("The pending manual adjustment is invalid.")
        item = items[0]
        plan = PlanPriceOverride.query.filter_by(
            service_type=item["service_type"], plan_code=item["plan_code"]
        ).with_for_update().first()
        if plan is None:
            plan = PlanPriceOverride(
                service_type=item["service_type"],
                plan_code=item["plan_code"],
                plan_name=item["plan_name"],
                custom_cost=None,
                custom_price=None,
                is_active=True,
            )
            db.session.add(plan)
        new_cost = Decimal(item["new_cost"])
        if not new_cost.is_finite() or new_cost <= 0 or new_cost > Decimal("1000000"):
            raise ValueError("The proposed plan cost is invalid.")
        plan.plan_name = item["plan_name"]
        plan.custom_cost = new_cost
        plan.custom_price = None
        db.session.add(AdminAuditLog(
            username="telegram_owner",
            action="telegram_manual_price_adjustment",
            success=True,
            reason=f"Approved manual {item['operation']} of ₦{item['adjustment']} for {item['plan_name']}"[:255],
        ))
        db.session.delete(row)
        db.session.commit()
        try:
            from services.deal_service import sync_daily_deal_price
            sync_daily_deal_price()
        except Exception:
            logger.exception("Daily deal price sync failed after manual Telegram adjustment")
        return (
            f"✅ Successfully adjusted {item['plan_name']} cost to ₦{new_cost:,.2f}. "
            "Existing markup rules still determine customer selling prices."
        )
    except Exception:
        db.session.rollback()
        logger.exception("Telegram manual price adjustment failed")
        raise


def cancel_pending_manual_adjustment():
    row = _pending()
    if row is not None:
        db.session.delete(row)
        db.session.commit()
    return "❌ Manual price adjustment cancelled. No prices were changed."

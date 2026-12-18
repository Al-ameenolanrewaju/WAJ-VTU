"""Screenshot-driven owner price updates for the WAJ VTU Telegram bot.

Images are interpreted by Groq vision, matched conservatively against the live provider
plan catalogue, previewed to the owner, and only applied after approval.
"""
import base64
import json
import logging
import os
import re
from decimal import Decimal, InvalidOperation

import requests

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog

logger = logging.getLogger("waj.owner_telegram.pricing")
PENDING_KEY = "TELEGRAM_PENDING_SCREENSHOT_PRICE_UPDATE"
MAX_IMAGE_BYTES = 8 * 1024 * 1024
NETWORKS = ("MTN", "AIRTEL", "GLO", "9MOBILE")


def _normalise(value):
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _get_setting():
    return MarketingSetting.query.filter_by(key=PENDING_KEY).first()


def _save_pending(payload):
    row = _get_setting()
    if row is None:
        row = MarketingSetting(key=PENDING_KEY, value="{}", description="Pending Telegram screenshot price update")
        db.session.add(row)
    row.value = json.dumps(payload, ensure_ascii=False)
    db.session.commit()


def _clear_pending():
    row = _get_setting()
    if row is not None:
        db.session.delete(row)
        db.session.commit()


def _telegram_image_bytes(file_id):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Telegram bot token is not configured.")
    response = requests.get(
        f"https://api.telegram.org/bot{token}/getFile",
        params={"file_id": file_id},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram could not retrieve that image.")
    file_path = (payload.get("result") or {}).get("file_path")
    if not file_path:
        raise RuntimeError("Telegram did not return an image file.")
    image_response = requests.get(
        f"https://api.telegram.org/file/bot{token}/{file_path}",
        timeout=20,
    )
    image_response.raise_for_status()
    data = image_response.content
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Please send a clear image smaller than 8 MB.")
    return data


def _extract_rows(image_bytes, mime_type="image/jpeg"):
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not configured; screenshot reading is unavailable.")
    model = os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b").strip()
    encoded = base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        "Read the actual provider price-list in this screenshot. Return ONLY valid JSON in this schema: "
        '{"rows":[{"network":"MTN|AIRTEL|GLO|9MOBILE","plan_name":"plan label",'
        '"plan_id":"numeric provider plan ID if shown, otherwise empty",'
        '"data_size":"as shown or empty","validity":"as shown or empty",'
        '"price":"numeric naira amount"}]}. '
        "Extract only rows belonging to the main structured price list, not unrelated chat messages, "
        "old quoted messages, comments, or repeated announcements. A red X/cross means the plan is "
        "unavailable: OMIT that row entirely. A green check means available. Ignore unavailable rows. "
        "Do not guess unreadable values. Omit rows with unclear prices or unclear network. "
        "The number inside the ID marker is the provider plan ID, not part of the price. "
        "Preserve plan IDs exactly. Prices are provider cost prices as listed."
    )
    response = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {
                        "url": f"data:{mime_type};base64,{encoded}"
                    }},
                ],
            }],
        },
        timeout=60,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        # Keep the provider's diagnostic in server logs without exposing credentials.
        detail = (getattr(response, "text", "") or "")[:1200]
        logger.error(
            "Groq screenshot vision request failed: status=%s model=%s response=%s",
            response.status_code,
            model,
            detail,
        )
        raise RuntimeError(
            f"Screenshot reading service rejected the request (HTTP {response.status_code}). "
            "The administrator can inspect the server logs for the provider's diagnostic."
        ) from exc
    body = response.json()
    text = body["choices"][0]["message"]["content"]
    parsed = json.loads(text)
    rows = parsed.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("I couldn't identify any complete plan prices in that screenshot.")
    return rows


def _network_from_service(service_type):
    value = _normalise(service_type)
    matches = [network for network in NETWORKS if _normalise(network) in value]
    return matches[0] if len(matches) == 1 else None


def _build_preview(rows):
    # Use the raw SwiftBills catalogue here. fetch_data_variations() intentionally
    # deduplicates equivalent plans for customer display, which can discard a
    # supplier plan ID that is still valid and purchasable (e.g. ID 250).
    from provider import _fetch_swiftbills_data_variations

    live_plans = {}
    for network in NETWORKS:
        try:
            live_plans[network] = _fetch_swiftbills_data_variations(network) or []
        except Exception:
            logger.exception("Could not retrieve current %s plans for screenshot matching", network)
            live_plans[network] = None

    preview = []
    unmatched = []
    seen_plan_codes = set()
    duplicate_plan_codes = set()
    for raw in rows:
        network = str(raw.get("network", "")).upper().strip()
        if network not in NETWORKS:
            unmatched.append(str(raw.get("plan_name") or "Unknown plan"))
            continue
        try:
            price = Decimal(str(raw.get("price", "")).replace(",", "").replace("₦", "").strip())
            if not price.is_finite() or price <= 0 or price > Decimal("1000000"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            unmatched.append(str(raw.get("plan_name") or "Unreadable price"))
            continue
        label = str(raw.get("plan_name") or "").strip()
        if not label:
            unmatched.append("Plan label missing")
            continue
        current_plans = live_plans.get(network)
        if current_plans is None:
            unmatched.append(f"{network}: {label} (live provider plan list unavailable)")
            continue

        screenshot_plan_id = str(raw.get("plan_id") or "").strip()
        if screenshot_plan_id:
            exact = [
                item for item in current_plans
                if str(item.get("plan_id") or "").strip() == screenshot_plan_id
                or str(item.get("variation_code") or "").strip().endswith(f":{screenshot_plan_id}")
            ]
        else:
            exact = [
                item for item in current_plans
                if _normalise(item.get("name")) == _normalise(label)
                and str(item.get("variation_code") or "").strip()
            ]
        if len(exact) != 1:
            identifier = f" ID {screenshot_plan_id}" if screenshot_plan_id else ""
            unmatched.append(f"{network}: {label}{identifier} (no unique exact live plan match)")
            continue

        plan = exact[0]
        plan_code = str(plan["variation_code"]).strip()
        plan_key = (network, plan_code)
        if plan_key in duplicate_plan_codes:
            continue
        if plan_key in seen_plan_codes:
            duplicate_plan_codes.add(plan_key)
            preview = [
                item for item in preview
                if not (item["network"] == network and item["plan_code"] == plan_code)
            ]
            unmatched.append(f"{network}: {label} (duplicate plan row in screenshot; skipped to avoid conflicting prices)")
            continue
        seen_plan_codes.add(plan_key)
        service_type = f"DATA_{network}"
        override = PlanPriceOverride.query.filter_by(
            service_type=service_type, plan_code=plan_code
        ).first()
        api_cost = Decimal(str(plan.get("variation_amount") or 0))
        old_cost = (
            Decimal(str(override.custom_cost))
            if override is not None and override.custom_cost is not None
            else api_cost
        )
        preview.append({
            "service_type": service_type,
            "plan_code": plan_code,
            "plan_name": str(plan.get("name") or label),
            "network": network,
            "old_cost": str(old_cost) if old_cost > 0 else None,
            "new_cost": str(price.quantize(Decimal("0.01"))),
            "data_size": str(raw.get("data_size") or ""),
            "validity": str(raw.get("validity") or ""),
        })
    return preview, unmatched




def process_price_screenshot(file_id, mime_type="image/jpeg"):
    manual_pending = MarketingSetting.query.filter_by(
        key="TELEGRAM_PENDING_MANUAL_PRICE_ADJUSTMENT"
    ).first()
    if _get_setting() is not None or manual_pending is not None:
        return (
            "⚠️ There is already a price update awaiting approval. Approve or cancel it before sending another screenshot. "
            "This prevents one screenshot from silently replacing another.",
            False,
        )
    image_bytes = _telegram_image_bytes(file_id)
    rows = _extract_rows(image_bytes, mime_type=mime_type)
    preview, unmatched = _build_preview(rows)
    if not preview:
        details = "\n".join(f"• {item}" for item in unmatched[:8])
        return (
            "⚠️ I read the screenshot, but none of its prices matched a unique live plan. "
            "No prices were changed.\n" + details
        ), False
    _save_pending({"items": preview, "unmatched": unmatched})
    lines = ["🧾 PRICE UPDATE PREVIEW", "", "No database changes have been made yet."]
    for item in preview[:25]:
        old = f"₦{Decimal(item['old_cost']):,.2f}" if item["old_cost"] is not None else "Not set"
        new = f"₦{Decimal(item['new_cost']):,.2f}"
        label = item["plan_name"] or item["plan_code"]
        lines.append(f"\n{item['network']} — {label}\nOld cost: {old}\nNew cost: {new}")
    if len(preview) > 25:
        lines.append(f"\n…and {len(preview) - 25} more matched plans.")
    if unmatched:
        lines.append("\n⚠️ Skipped (not changed):")
        lines.extend(f"• {item}" for item in unmatched[:8])
    lines.append("\nApprove the update below, or cancel it.")
    return "\n".join(lines), True


def pending_price_keyboard():
    return {
        "inline_keyboard": [[
            {"text": "✅ Approve price updates", "callback_data": "price_update:approve"},
            {"text": "❌ Cancel", "callback_data": "price_update:cancel"},
        ]]
    }


def apply_pending_price_update():
    row = _get_setting()
    if row is None:
        return "There is no pending price update to approve."
    try:
        payload = json.loads(row.value or "{}")
        items = payload.get("items") or []
        if not items:
            db.session.delete(row)
            db.session.commit()
            return "The pending price update was empty. Nothing was changed."
        updated = 0
        for entry in items:
            plan = PlanPriceOverride.query.filter_by(
                service_type=entry["service_type"],
                plan_code=entry["plan_code"],
            ).with_for_update().first()
            if plan is None:
                plan = PlanPriceOverride(
                    service_type=entry["service_type"],
                    plan_code=entry["plan_code"],
                    plan_name=entry["plan_name"],
                    custom_cost=None,
                    custom_price=None,
                    is_active=True,
                )
                db.session.add(plan)
            price = Decimal(entry["new_cost"])
            if not price.is_finite() or price <= 0 or price > Decimal("1000000"):
                raise ValueError("A proposed price is invalid.")
            plan.plan_name = entry["plan_name"]
            plan.custom_cost = price
            plan.custom_price = None
            updated += 1
        db.session.add(AdminAuditLog(
            username="telegram_owner",
            action="telegram_screenshot_price_update",
            success=True,
            reason=f"Approved {updated} plan cost price update(s) from Telegram screenshot",
        ))
        db.session.delete(row)
        db.session.commit()
        try:
            from services.deal_service import sync_daily_deal_price
            sync_daily_deal_price()
        except Exception:
            logger.exception("Daily deal price sync failed after Telegram price update")
        return (
            f"✅ Successfully updated {updated} plan cost price(s). "
            "Existing markup rules still determine customer selling prices."
        )
    except Exception:
        db.session.rollback()
        logger.exception("Telegram screenshot price update failed")
        raise


def cancel_pending_price_update():
    _clear_pending()
    return "❌ Pending screenshot price update cancelled. No prices were changed."

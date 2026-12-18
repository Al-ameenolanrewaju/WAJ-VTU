"""Screenshot-driven owner price updates for the WAJ VTU Telegram bot.

Images are interpreted by Groq vision, matched conservatively against existing
PlanPriceOverride rows, previewed to the owner, and only applied after approval.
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
    model = os.getenv("GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct").strip()
    encoded = base64.b64encode(image_bytes).decode("ascii")
    prompt = (
        "Read this VTU/data-plan price-list screenshot. Return ONLY valid JSON in this schema: "
        '{"rows":[{"network":"MTN|AIRTEL|GLO|9MOBILE","plan_name":"exact plan label",'
        '"data_size":"as shown or empty","validity":"as shown or empty","price":"numeric naira amount"}]}. '
        "Do not guess unreadable values. Omit rows with unclear prices. Do not include selling prices "
        "unless they are explicitly shown as the listed price. Preserve plan labels faithfully."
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
    response.raise_for_status()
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
    from provider import fetch_data_variations

    live_plans = {}
    for network in NETWORKS:
        try:
            live_plans[network] = fetch_data_variations(network) or []
        except Exception:
            logger.exception("Could not retrieve current %s plans for screenshot matching", network)
            live_plans[network] = None

    preview = []
    unmatched = []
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

        exact = [
            item for item in current_plans
            if _normalise(item.get("name")) == _normalise(label)
            and str(item.get("variation_code") or "").strip()
        ]
        if len(exact) != 1:
            unmatched.append(f"{network}: {label} (no unique exact live plan match)")
            continue

        plan = exact[0]
        plan_code = str(plan["variation_code"]).strip()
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


"""Private owner-only Telegram event notifications for WAJ VTU.

Notifications are emitted only after a successful database commit. Telegram
failures are logged and never change or roll back a WAJ VTU transaction.
"""
import logging
import os
import threading
from decimal import Decimal

import requests
from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger("waj.owner_telegram")
_registered = False


def _enabled():
    return bool(
        os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        and os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip()
    )


def _money(value):
    try:
        return f"₦{Decimal(str(value or 0)):,.2f}"
    except Exception:
        return "₦0.00"


def _send(text):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=8,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}

        if response.status_code >= 400 or not payload.get("ok"):
            # Never log the request URL or raw response: the URL contains the bot token.
            description = payload.get("description") or "Telegram rejected the request"
            safe_description = str(description).replace(token, "[REDACTED]")
            logger.warning(
                "Could not deliver owner Telegram notification (HTTP %s): %s",
                response.status_code,
                safe_description[:300],
            )
    except requests.RequestException as exc:
        # Exception strings can include the full request URL, including the token.
        logger.warning(
            "Could not deliver owner Telegram notification (%s)",
            type(exc).__name__,
        )
    except Exception as exc:
        # Keep unexpected failures safe too: never log exception text or a traceback.
        logger.warning(
            "Unexpected owner Telegram notification error (%s)",
            type(exc).__name__,
        )


def _deliver_async(message):
    if _enabled():
        threading.Thread(target=_send, args=(message,), daemon=True).start()


def _after_flush(session, flush_context):
    if not _enabled():
        return
    queued = session.info.setdefault("waj_owner_telegram_events", {})
    for obj in session.new:
        if obj.__class__.__name__ == "User":
            queued[("user", getattr(obj, "id", None) or id(obj))] = (
                "user",
                {
                    "name": getattr(obj, "name", None) or "Customer",
                    "phone": getattr(obj, "phone", None) or "Unavailable",
                },
            )
        elif obj.__class__.__name__ == "Transaction":
            queued[("transaction", getattr(obj, "reference", None) or id(obj))] = (
                "transaction",
                {
                    "event": "created",
                    "reference": getattr(obj, "reference", ""),
                    "type": getattr(obj, "type", ""),
                    "amount": str(getattr(obj, "amount", 0)),
                    "status": getattr(obj, "status", "PENDING"),
                    "provider": getattr(obj, "provider_name", None) or "N/A",
                    "description": getattr(obj, "description", None) or "",
                },
            )
    for obj in session.dirty:
        if obj.__class__.__name__ != "Transaction":
            continue
        state = getattr(obj, "_sa_instance_state", None)
        if not state:
            continue
        history = state.attrs.status.history
        if history.has_changes():
            queued[("transaction", getattr(obj, "reference", None) or id(obj))] = (
                "transaction",
                {
                    "event": "status_updated",
                    "reference": getattr(obj, "reference", ""),
                    "type": getattr(obj, "type", ""),
                    "amount": str(getattr(obj, "amount", 0)),
                    "status": getattr(obj, "status", "UNKNOWN"),
                    "provider": getattr(obj, "provider_name", None) or "N/A",
                    "description": getattr(obj, "description", None) or "",
                },
            )


def _after_commit(session):
    events = session.info.pop("waj_owner_telegram_events", {})
    for kind, data in events.values():
        if kind == "user":
            message = (
                "👤 WAJ VTU — NEW CUSTOMER\n"
                f"Name: {data['name']}\nPhone: {data['phone']}"
            )
        else:
            heading = "NEW TRANSACTION" if data["event"] == "created" else "TRANSACTION STATUS UPDATE"
            status = str(data["status"]).upper()
            icon = "✅" if status == "SUCCESS" else "❌" if status == "FAILED" else "⏳"
            message = (
                f"{icon} WAJ VTU — {heading}\n"
                f"Reference: {data['reference']}\n"
                f"Type: {data['type']}\n"
                f"Amount: {_money(data['amount'])}\n"
                f"Status: {status}\n"
                f"Provider: {data['provider']}"
            )
            if data["description"]:
                message += f"\nDetails: {data['description'][:300]}"
        _deliver_async(message)


def _after_rollback(session):
    session.info.pop("waj_owner_telegram_events", None)


def register_owner_telegram_notifications():
    """Register SQLAlchemy commit hooks once per application process."""
    global _registered
    if _registered:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_rollback", _after_rollback)
    _registered = True
    if not _enabled():
        logger.info(
            "Owner Telegram notifications are disabled until "
            "TELEGRAM_BOT_TOKEN and TELEGRAM_OWNER_CHAT_ID are configured."
        )

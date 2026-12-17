"""Private owner-only Telegram activity notifications for WAJ VTU.

Only meaningful database-backed actions are reported; page views, polling,
background visitor logs and routine read operations are intentionally ignored.
Messages are queued during flush and sent only after a successful commit.
"""
import logging
import os
import json
import threading
from decimal import Decimal

import requests
from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger("waj.owner_telegram")
_registered = False


def _enabled():
    return bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                and os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip())


def _money(value):
    try:
        return f"₦{Decimal(str(value or 0)):,.2f}"
    except Exception:
        return "₦0.00"


def _safe(value, limit=120):
    # Do not include raw payloads, credentials, descriptions or arbitrary metadata.
    return str(value if value not in (None, "") else "N/A").replace("\n", " ")[:limit]


def _send(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message, "disable_web_page_preview": True},
            timeout=8,
        )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if response.status_code >= 400 or not payload.get("ok"):
            description = str(payload.get("description") or "Telegram rejected the request")
            logger.warning("Owner Telegram delivery failed (HTTP %s): %s",
                           response.status_code, description.replace(token, "[REDACTED]")[:200])
    except requests.RequestException as exc:
        logger.warning("Owner Telegram delivery failed (%s)", type(exc).__name__)
    except Exception as exc:
        logger.warning("Unexpected owner Telegram error (%s)", type(exc).__name__)


def _deliver_async(message):
    if _enabled():
        threading.Thread(target=_send, args=(message,), daemon=True).start()


def _redact_provider_payload(value, depth=0):
    if depth > 5:
        return "[TRUNCATED]"
    sensitive = ("token", "pin", "password", "secret", "api_key", "authorization", "access_code")
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if any(part in str(key).lower() for part in sensitive)
            else _redact_provider_payload(item, depth + 1)
            for key, item in list(value.items())[:40]
        }
    if isinstance(value, (list, tuple)):
        return [_redact_provider_payload(item, depth + 1) for item in value[:40]]
    if isinstance(value, str):
        return value[:1200]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:300]


def _provider_diagnostic_lines(transaction):
    """Build concise failure details from the persisted, redacted provider response."""
    raw_metadata = getattr(transaction, "meta_data", None)
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    provider_response = metadata.get("provider_response")
    if provider_response is None:
        provider_response = metadata.get("response")
    reason = (
        metadata.get("provider_reason")
        or metadata.get("reason")
        or transaction.description
    )
    lines = [
        f"Reason: {_safe(reason, 240)}",
        f"Provider: {_safe(transaction.provider_name)}",
    ]
    http_status = metadata.get("http_status")
    if http_status is not None:
        lines.append(f"HTTP status: {_safe(http_status, 30)}")
    if provider_response is not None:
        try:
            raw = json.dumps(_redact_provider_payload(provider_response), ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            raw = str(provider_response)
        lines.append(f"API response: {_safe(raw, 650)}")
    else:
        lines.append("API response: Not captured by the provider integration")
    return lines


def _queue(session, key, title, lines):
    events = session.info.setdefault("waj_owner_telegram_events", {})
    events[key] = (title, lines)


def _after_flush(session, flush_context):
    if not _enabled():
        return

    for obj in session.new:
        kind = type(obj).__name__
        oid = getattr(obj, "id", None) or id(obj)
        if kind == "User":
            _queue(session, ("user", oid), "👤 NEW CUSTOMER", [
                f"Name: {_safe(getattr(obj, 'name', None))}",
                f"Phone: {_safe(getattr(obj, 'phone', None))}",
            ])
        elif kind == "Transaction":
            status = _safe(getattr(obj, "status", "PENDING")).upper()
            icon = "✅" if status == "SUCCESS" else "❌" if status in {"FAILED", "REFUND", "REFUNDED"} else "⏳"
            lines = [
                f"Reference: {_safe(getattr(obj, 'reference', None))}",
                f"Customer ID: {_safe(getattr(obj, 'user_id', None))}",
                f"Type: {_safe(getattr(obj, 'type', None))}",
                f"Amount: {_money(getattr(obj, 'amount', 0))}",
                f"Recipient: {_safe(getattr(obj, 'recipient', None))}",
                f"Status: {status}",
                f"Provider: {_safe(getattr(obj, 'provider_name', None))}",
            ]
            if status in {"FAILED", "REFUND", "REFUNDED"}:
                lines.extend(_provider_diagnostic_lines(obj))
            _queue(session, ("transaction", getattr(obj, "reference", oid)),
                   f"{icon} NEW TRANSACTION", lines)
        elif kind == "AdminAuditLog":
            _queue(session, ("admin_audit", oid), "🛡️ ADMIN ACTION", [
                f"Admin: {_safe(getattr(obj, 'username', None))}",
                f"Action: {_safe(getattr(obj, 'action', None))}",
                f"Result: {'SUCCESS' if getattr(obj, 'success', False) else 'FAILED'}",
            ])
        elif kind == "SupportTicket":
            _queue(session, ("support", getattr(obj, "ticket_code", oid)), "🎫 NEW SUPPORT TICKET", [
                f"Ticket: {_safe(getattr(obj, 'ticket_code', None))}",
                f"Customer: {_safe(getattr(obj, 'customer_phone', None))}",
                f"Category: {_safe(getattr(obj, 'category', None))}",
                f"Service: {_safe(getattr(obj, 'service_type', None))}",
            ])
        elif kind == "Referral":
            _queue(session, ("referral", oid), "🤝 NEW REFERRAL", [
                f"Referral code: {_safe(getattr(obj, 'referral_code', None))}",
                f"Referrer ID: {_safe(getattr(obj, 'referrer_id', None))}",
                f"New customer ID: {_safe(getattr(obj, 'referred_user_id', None))}",
            ])
        elif kind == "ReferralReward":
            _queue(session, ("reward", oid), "🎁 REFERRAL REWARD", [
                f"Referrer ID: {_safe(getattr(obj, 'referrer_id', None))}",
                f"Reward: {_money(getattr(obj, 'amount', 0))}",
                f"Status: {_safe(getattr(obj, 'status', None))}",
            ])
        elif kind == "SavedService":
            _queue(session, ("saved_service", oid), "⭐ CUSTOMER SAVED SERVICE", [
                f"Customer ID: {_safe(getattr(obj, 'user_id', None))}",
                f"Service: {_safe(getattr(obj, 'service_type', None))}",
                f"Label: {_safe(getattr(obj, 'label', None))}",
            ])

    for obj in session.dirty:
        kind = type(obj).__name__
        state = getattr(obj, "_sa_instance_state", None)
        if state is None:
            continue
        oid = getattr(obj, "id", None) or id(obj)

        if kind == "Transaction" and state.attrs.status.history.has_changes():
            status = _safe(getattr(obj, "status", "UNKNOWN")).upper()
            icon = "✅" if status == "SUCCESS" else "❌" if status in {"FAILED", "REFUND", "REFUNDED"} else "⏳"
            lines = [
                f"Reference: {_safe(getattr(obj, 'reference', None))}",
                f"Type: {_safe(getattr(obj, 'type', None))}",
                f"Amount: {_money(getattr(obj, 'amount', 0))}",
                f"Recipient: {_safe(getattr(obj, 'recipient', None))}",
                f"Status: {status}",
                f"Provider: {_safe(getattr(obj, 'provider_name', None))}",
            ]
            if status in {"FAILED", "REFUND", "REFUNDED"}:
                lines.extend(_provider_diagnostic_lines(obj))
            _queue(session, ("transaction", getattr(obj, "reference", oid)),
                   f"{icon} TRANSACTION STATUS UPDATE", lines)
        elif kind == "User":
            changed = []
            for field in ("name", "phone", "email", "password_hash", "wallet_balance", "is_escalated"):
                if state.attrs[field].history.has_changes():
                    changed.append(field)
            if changed:
                labels = {
                    "name": "name", "phone": "phone", "email": "email",
                    "password_hash": "password/security credentials",
                    "wallet_balance": "wallet balance", "is_escalated": "account escalation status",
                }
                details = [f"Changed: {', '.join(labels[x] for x in changed)}"]
                if "wallet_balance" in changed:
                    history = state.attrs.wallet_balance.history
                    old = history.deleted[0] if history.deleted else "unknown"
                    details.extend([f"Previous balance: {_money(old)}",
                                    f"New balance: {_money(getattr(obj, 'wallet_balance', 0))}"])
                _queue(session, ("user_update", oid), "👤 CUSTOMER ACCOUNT UPDATE", [
                    f"Customer ID: {_safe(oid)}", *details,
                ])
        elif kind == "SupportTicket" and state.attrs.status.history.has_changes():
            _queue(session, ("support", getattr(obj, "ticket_code", oid)), "🎫 SUPPORT TICKET UPDATED", [
                f"Ticket: {_safe(getattr(obj, 'ticket_code', None))}",
                f"Status: {_safe(getattr(obj, 'status', None))}",
            ])
        elif kind in ("ServiceMarkup", "PaymentFeeTier", "PlanPriceOverride"):
            fields = ("markup_amount",) if kind == "ServiceMarkup" else (
                ("fee_percentage",) if kind == "PaymentFeeTier" else ("custom_price", "is_active"))
            changed = [f for f in fields if state.attrs[f].history.has_changes()]
            if changed:
                label = {"ServiceMarkup": "SERVICE MARKUP", "PaymentFeeTier": "PAYMENT FEE TIER",
                         "PlanPriceOverride": "PLAN PRICE OVERRIDE"}[kind]
                _queue(session, ("pricing", kind, oid), f"⚙️ PRICING CONFIGURATION UPDATED — {label}", [
                    f"Record ID: {_safe(oid)}", f"Changed fields: {', '.join(changed)}",
                ])

    # VisitorLog, page navigation, read-only polling and background jobs are
    # deliberately not monitored to avoid noisy owner alerts.


def _after_commit(session):
    events = session.info.pop("waj_owner_telegram_events", {})
    for title, lines in events.values():
        _deliver_async("WAJ VTU — " + title + "\n" + "\n".join(lines))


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
        logger.info("Owner Telegram alerts disabled: required credentials are not configured.")



def notify_auth_activity(action, user_id=None, email=None, success=True):
    """Emit a concise authentication event for a meaningful auth outcome."""
    if not _enabled():
        return
    outcome = "SUCCESS" if success else "FAILED"
    identity = f"Customer ID: {_safe(user_id)}" if user_id else f"Email: {_safe(email)}"
    icon = "🔐" if success else "⚠️"
    _deliver_async(
        f"WAJ VTU — {icon} AUTHENTICATION {outcome}\n"
        f"Action: {_safe(action)}\n{identity}"
    )

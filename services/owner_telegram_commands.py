"""Owner-only Telegram command interface for WAJ VTU statistics."""
import hmac
import logging
import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, current_app, request, jsonify
from sqlalchemy import func

from models import (db, User, Transaction, SupportTicket, AdminAuditLog,
                    MarketingCampaign, Referral, ReferralReward, MarketingSetting)

logger = logging.getLogger("waj.owner_telegram.commands")
owner_telegram_commands_bp = Blueprint("owner_telegram_commands", __name__)
LAGOS = ZoneInfo("Africa/Lagos")

# Persistent reply keyboard shown beneath the message composer in the owner's chat.
OWNER_REPLY_KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Today's Stats"}, {"text": "📅 Weekly Stats"}],
        [{"text": "🗓 Monthly Stats"}, {"text": "📈 All-Time Stats"}],
        [{"text": "👥 Total Users"}, {"text": "🧾 Transactions"}],
        [{"text": "💰 Wallet Overview"}, {"text": "🔎 Find Customer"}],
        [{"text": "🔍 Find Transaction"}, {"text": "🛠 Gateway Status"}],
        [{"text": "🩺 System Health"}, {"text": "🎫 Support Tickets"}],
        [{"text": "📋 Admin Audit"}, {"text": "🚨 Failed Transactions"}],
        [{"text": "⏳ Pending Transactions"}, {"text": "🧩 Service Overview"}],
        [{"text": "📣 Marketing Overview"}, {"text": "🤝 Referral Overview"}],
        [{"text": "⏸ Pause All Transactions"}, {"text": "▶️ Resume Transactions"}],
        [{"text": "❓ Help & Commands"}],
    ],
    "resize_keyboard": True,
    "one_time_keyboard": False,
    "is_persistent": True,
    "input_field_placeholder": "Choose a WAJ VTU report…",
}

MENU_COMMANDS = {
    "📊 today's stats": "/today",
    "today's stats": "/today",
    "📅 weekly stats": "/week",
    "weekly stats": "/week",
    "🗓 monthly stats": "/month",
    "monthly stats": "/month",
    "📈 all-time stats": "/alltime",
    "all-time stats": "/alltime",
    "👥 total users": "/users",
    "total users": "/users",
    "🧾 transactions": "/transactions",
    "transactions": "/transactions",
    "💰 wallet overview": "/wallet",
    "wallet overview": "/wallet",
    "🛠 gateway status": "/gateway",
    "gateway status": "/gateway",
    "🩺 system health": "/health",
    "system health": "/health",
    "🎫 support tickets": "/tickets",
    "support tickets": "/tickets",
    "📋 admin audit": "/audit",
    "admin audit": "/audit",
    "🚨 failed transactions": "/failures",
    "failed transactions": "/failures",
    "⏳ pending transactions": "/pending",
    "pending transactions": "/pending",
    "🧩 service overview": "/services",
    "service overview": "/services",
    "📣 marketing overview": "/marketing",
    "marketing overview": "/marketing",
    "🤝 referral overview": "/referrals",
    "referral overview": "/referrals",
    "⏸ pause all transactions": "/pause_transactions",
    "pause all transactions": "/pause_transactions",
    "▶️ resume transactions": "/resume_transactions",
    "resume transactions": "/resume_transactions",
    "❓ help & commands": "/help",
    "help & commands": "/help",
}


def _period_bounds(period):
    now = datetime.now(LAGOS)
    today = now.date()
    if period == "today":
        start_date = today
    elif period == "week":
        start_date = today - timedelta(days=today.weekday())
    elif period == "month":
        start_date = today.replace(day=1)
    else:
        return None, None
    start = datetime.combine(start_date, time.min, tzinfo=LAGOS).astimezone(timezone.utc)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=LAGOS).astimezone(timezone.utc)
    return start, end


def _count(query):
    return int(query.scalar() or 0)


def build_stats_message(session, period="today"):
    """Build a read-only owner report. Monetary figures are transaction volume, not profit."""
    period = period if period in {"today", "week", "month", "all"} else "today"
    start, end = _period_bounds(period)

    def scoped(query, column):
        if start is not None:
            query = query.filter(column >= start, column < end)
        return query

    users_total = _count(session.query(func.count(User.id)))
    users_new = _count(scoped(session.query(func.count(User.id)), User.created_at))

    base = session.query(Transaction)
    if start is not None:
        base = base.filter(Transaction.created_at >= start, Transaction.created_at < end)

    total_tx = _count(base.with_entities(func.count(Transaction.id)))
    success_tx = _count(base.filter(func.upper(Transaction.status) == "SUCCESS").with_entities(func.count(Transaction.id)))
    pending_tx = _count(base.filter(func.upper(Transaction.status) == "PENDING").with_entities(func.count(Transaction.id)))
    failed_tx = _count(base.filter(func.upper(Transaction.status) == "FAILED").with_entities(func.count(Transaction.id)))

    success_volume = base.filter(func.upper(Transaction.status) == "SUCCESS").with_entities(
        func.coalesce(func.sum(Transaction.amount), 0)
    ).scalar() or 0
    deposit_volume = base.filter(
        func.upper(Transaction.status) == "SUCCESS",
        func.upper(Transaction.type) == "DEPOSIT",
    ).with_entities(func.coalesce(func.sum(Transaction.amount), 0)).scalar() or 0
    service_volume = base.filter(
        func.upper(Transaction.status) == "SUCCESS",
        func.upper(Transaction.type) != "DEPOSIT",
    ).with_entities(func.coalesce(func.sum(Transaction.amount), 0)).scalar() or 0

    wallet_total = session.query(func.coalesce(func.sum(User.wallet_balance), 0)).scalar() or 0
    label = {"today": "TODAY", "week": "THIS WEEK", "month": "THIS MONTH", "all": "ALL TIME"}[period]
    return (
        f"📊 WAJ VTU — {label} REPORT\n"
        f"\n👥 CUSTOMERS\n"
        f"Total customers: {users_total:,}\n"
        f"New customers: {users_new:,}\n"
        f"\n🧾 TRANSACTIONS\n"
        f"Total: {total_tx:,}\n"
        f"Successful: {success_tx:,}\n"
        f"Pending: {pending_tx:,}\n"
        f"Failed: {failed_tx:,}\n"
        f"\n💰 SUCCESSFUL VOLUME\n"
        f"All transactions: ₦{float(success_volume):,.2f}\n"
        f"VTU services: ₦{float(service_volume):,.2f}\n"
        f"Wallet deposits: ₦{float(deposit_volume):,.2f}\n"
        f"\n🏦 Current customer wallet balances: ₦{float(wallet_total):,.2f}\n"
        f"\n_Timezone: Africa/Lagos. Volume is not profit._"
    )


def build_wallet_message(session):
    total_users = _count(session.query(func.count(User.id)))
    wallet_total = session.query(func.coalesce(func.sum(User.wallet_balance), 0)).scalar() or 0
    return (
        "💰 WAJ VTU — WALLET OVERVIEW\n\n"
        f"Registered customers: {total_users:,}\n"
        f"Combined customer wallet balance: ₦{float(wallet_total):,.2f}\n\n"
        "_This is the current combined customer balance, not business revenue._"
    )


def _search_customer(session, query):
    """Read-only exact customer lookup."""
    from sqlalchemy import or_
    value = (query or "").strip()
    if not value:
        return "Send /customer followed by phone, WhatsApp ID, email or customer ID."
    filters = [User.phone == value, User.whatsapp_id == value, User.email == value.lower()]
    if value.isdigit():
        filters.append(User.id == int(value))
    rows = session.query(User).filter(or_(*filters)).limit(6).all()
    if not rows:
        return "No matching customer found."
    lines = ["CUSTOMER LOOKUP — READ ONLY"]
    for user in rows:
        lines.append(f"\nID: {user.id}\nName: {user.name or 'User'}\nPhone: {user.phone}\nEmail: {user.email or 'Not provided'}\nWallet: ₦{float(user.wallet_balance or 0):,.2f}")
    lines.append("\nWallet information is view-only.")
    return "".join(lines)


def _search_transaction(session, query):
    """Read-only exact transaction lookup."""
    from sqlalchemy import or_
    value = (query or "").strip()
    if not value:
        return "Send /transaction followed by exact reference or numeric ID."
    filters = [Transaction.reference == value, Transaction.provider_reference == value]
    if value.isdigit():
        filters.append(Transaction.id == int(value))
    rows = session.query(Transaction).filter(or_(*filters)).limit(6).all()
    if not rows:
        return "No matching transaction found."
    lines = ["TRANSACTION LOOKUP — READ ONLY"]
    for tx in rows:
        lines.append(f"\nID: {tx.id}\nReference: {tx.reference}\nType: {tx.type}\nAmount: ₦{float(tx.amount or 0):,.2f}\nStatus: {tx.status}\nCustomer ID: {tx.user_id}\nProvider: {tx.provider_name or 'N/A'}")
    return "".join(lines)


def _support_report(session, code=None):
    if code:
        ticket = session.query(SupportTicket).filter(SupportTicket.ticket_code == code.strip()).first()
        if ticket is None:
            return 'No support ticket found for that exact ticket code.'
        return (f'SUPPORT TICKET — READ ONLY\nTicket: {ticket.ticket_code}\nStatus: {ticket.status}\nCustomer: {ticket.customer_phone}\nReference: {ticket.reference or "N/A"}\nService: {ticket.service_type}\nCategory: {ticket.category or "N/A"}\nDescription: {ticket.description[:700]}')
    rows = session.query(SupportTicket).order_by(SupportTicket.created_at.desc()).limit(8).all()
    counts = {s: session.query(func.count(SupportTicket.id)).filter(func.upper(SupportTicket.status) == s).scalar() or 0 for s in ('OPEN', 'IN_PROGRESS', 'RESOLVED')}
    lines = [f'SUPPORT QUEUE — READ ONLY\nOpen: {counts["OPEN"]} | In progress: {counts["IN_PROGRESS"]} | Resolved: {counts["RESOLVED"]}']
    lines.extend([f'{t.ticket_code} · {t.status} · {t.customer_phone}' for t in rows])
    lines.append('Use /ticket <ticket_code> to inspect one ticket.')
    return '\n'.join(lines)


def _audit_report(session):
    rows = session.query(AdminAuditLog).order_by(AdminAuditLog.created_at.desc()).limit(8).all()
    if not rows:
        return 'ADMIN AUDIT — No audit events found.'
    return 'RECENT ADMIN AUDIT — READ ONLY\n' + '\n'.join(f'{x.username} · {x.action} · {"SUCCESS" if x.success else "FAILED"} · {x.created_at.strftime("%d %b %H:%M UTC") if x.created_at else "Unknown"}' for x in rows)



def _transaction_status_report(session, status):
    """Show recent transactions in one status without exposing provider payloads."""
    rows = (session.query(Transaction)
            .filter(func.upper(Transaction.status) == status)
            .order_by(Transaction.created_at.desc()).limit(8).all())
    count = session.query(func.count(Transaction.id)).filter(
        func.upper(Transaction.status) == status
    ).scalar() or 0
    if not rows:
        return f"{status} TRANSACTIONS — No matching transactions found."
    lines = [f"{status} TRANSACTIONS — {count:,} total (latest 8)"]
    for tx in rows:
        lines.append(
            f"\n{tx.reference} · {tx.type} · ₦{float(tx.amount or 0):,.2f}"
            f" · {tx.created_at.strftime('%d %b %H:%M') if tx.created_at else 'Unknown date'}"
        )
    lines.append("\nRead-only report. No transaction status or wallet was changed.")
    return "".join(lines)


def _service_overview(session):
    rows = (session.query(func.upper(Transaction.type), func.count(Transaction.id),
                          func.coalesce(func.sum(Transaction.amount), 0))
            .filter(func.upper(Transaction.status) == "SUCCESS")
            .group_by(func.upper(Transaction.type)).order_by(func.upper(Transaction.type)).all())
    if not rows:
        return "SERVICE OVERVIEW — No successful transactions found."
    lines = ["SERVICE OVERVIEW — SUCCESSFUL TRANSACTIONS"]
    for service, count, volume in rows:
        lines.append(f"{service}: {int(count):,} transactions · ₦{float(volume):,.2f}")
    lines.append("\nFigures are transaction volume, not profit.")
    return "\n".join(lines)


def _marketing_overview(session):
    rows = (session.query(MarketingCampaign)
            .order_by(MarketingCampaign.created_at.desc()).limit(5).all())
    total = session.query(func.count(MarketingCampaign.id)).scalar() or 0
    status_rows = (session.query(func.upper(MarketingCampaign.status), func.count(MarketingCampaign.id))
                   .group_by(func.upper(MarketingCampaign.status)).all())
    lines = [f"MARKETING OVERVIEW — {total:,} campaigns"]
    lines.extend(f"{status}: {int(count):,}" for status, count in status_rows)
    if rows:
        lines.append("\nLATEST CAMPAIGNS")
        lines.extend(
            f"{campaign.title[:60]} · {campaign.status} · sent {campaign.sent_count:,}/{campaign.total_recipients:,}"
            for campaign in rows
        )
    else:
        lines.append("No campaigns found.")
    return "\n".join(lines)


def _referral_overview(session):
    total = session.query(func.count(Referral.id)).scalar() or 0
    statuses = (session.query(func.upper(Referral.status), func.count(Referral.id))
                .group_by(func.upper(Referral.status)).all())
    rewards = session.query(func.count(ReferralReward.id),
                            func.coalesce(func.sum(ReferralReward.amount), 0)).first()
    lines = [f"REFERRAL OVERVIEW — {total:,} referrals"]
    lines.extend(f"{status}: {int(count):,}" for status, count in statuses)
    lines.append(
        f"Recorded rewards: {int(rewards[0] or 0):,} · "
        f"₦{float(rewards[1] or 0):,.2f}"
    )
    lines.append("Read-only report. No referral rewards or wallet balances were changed.")
    return "\n".join(lines)


def _gateway_report():
    """Report configured payment gateway readiness without exposing credentials."""
    from wallet_service import get_active_payment_provider
    active = get_active_payment_provider()
    paystack = bool(os.getenv("PAYSTACK_SECRET_KEY", "").strip())
    flutterwave = bool(os.getenv("FLW_SECRET_KEY", "").strip())
    lines = [
        "PAYMENT GATEWAY STATUS — READ ONLY",
        f"Active for new deposits: {active.title()}",
        f"Paystack credentials: {'Configured' if paystack else 'Missing'}",
        f"Flutterwave credentials: {'Configured' if flutterwave else 'Missing'}",
        "",
        "Both gateway integrations remain available; existing transactions retain their original provider.",
        "This report checks configuration only, not live gateway API availability.",
    ]
    return "\n".join(lines)


def _system_health_report(session):
    """Check local application configuration and database query availability only."""
    checks = []
    try:
        session.query(func.count(User.id)).scalar()
        checks.append(("Database read", "OK"))
    except Exception:
        session.rollback()
        checks.append(("Database read", "FAILED"))
    checks.extend([
        ("WhatsApp Cloud API", "Configured" if os.getenv("META_API_TOKEN", "").strip() and os.getenv("META_PHONE_NUMBER_ID", "").strip() else "Missing configuration"),
        ("Telegram bot", "Configured" if os.getenv("TELEGRAM_BOT_TOKEN", "").strip() else "Missing configuration"),
        ("Paystack", "Configured" if os.getenv("PAYSTACK_SECRET_KEY", "").strip() else "Missing configuration"),
        ("Flutterwave", "Configured" if os.getenv("FLW_SECRET_KEY", "").strip() else "Missing configuration"),
    ])
    lines = ["WAJ VTU SYSTEM HEALTH — READ ONLY"]
    lines.extend(f"{name}: {status}" for name, status in checks)
    lines.append("\nThis is a configuration/database check, not a live provider uptime test.")
    return "\n".join(lines)


def _transactions_are_paused(session):
    setting = session.query(MarketingSetting).filter_by(key="global_transactions_paused").first()
    return bool(setting and str(setting.value).strip().lower() in {"1", "true", "yes", "on"})


def _transaction_control_prompt(action):
    paused = action == "pause"
    label = "PAUSE all new VTU purchases" if paused else "RESUME all VTU purchases"
    callback = "transactions:pause:confirm" if paused else "transactions:resume:confirm"
    return (
        f"⚠️ Confirm: {label}?\n\nWallet deposits, payment callbacks, automatic refunds and reconciliation remain available.",
        {"inline_keyboard": [[
            {"text": "Confirm", "callback_data": callback},
            {"text": "Cancel", "callback_data": "transactions:cancel"},
        ]]},
    )


def _set_transaction_pause(session, paused):
    setting = session.query(MarketingSetting).filter_by(key="global_transactions_paused").first()
    if setting is None:
        setting = MarketingSetting(key="global_transactions_paused", value="true" if paused else "false")
        session.add(setting)
    else:
        setting.value = "true" if paused else "false"
    session.add(AdminAuditLog(
        username="telegram_owner",
        action="global_transactions_paused" if paused else "global_transactions_resumed",
        success=True,
        reason="Changed through owner-only Telegram control; wallet deposits and refunds remain enabled.",
    ))
    session.commit()
    return (
        "⏸ ALL VTU PURCHASES ARE NOW PAUSED."
        if paused else "▶️ ALL VTU PURCHASES HAVE BEEN RESUMED."
    ) + "\n\nWallet deposits, payment callbacks, automatic refunds and reconciliation remain enabled."


def _help_message():
    return (
        "🤖 WAJ VTU OWNER DASHBOARD\n\n"
        "Use the buttons below for reports, or send a command:\n"
        "/stats or /today — today's overview\n"
        "/week — this week's statistics\n"
        "/month — this month's statistics\n"
        "/alltime — all-time statistics\n"
        "/users — total customer count\n"
        "/transactions — today's transaction overview\n"
        "/wallet — combined customer wallet balance\n"
        "/customer <phone|email|ID> — find a customer\n"
        "/transaction <reference|ID> — find a transaction\n"
        "/tickets — latest support queue\n"
        "/ticket <ticket_code> — inspect one ticket\n"
        "/audit — recent admin audit events\n"
        "/gateway — active payment gateway and credential configuration\n"
        "/health — database and integration configuration checks\n"
        "/failures — latest failed transactions\n"
        "/pending — latest pending transactions\n"
        "/services — successful service volume overview\n"
        "/marketing — campaign status overview\n"
        "/referrals — referral and reward totals\n"
        "/pause_transactions — pause all VTU purchases (confirmation required)\n"
        "/resume_transactions — resume all VTU purchases (confirmation required)\n"
        "/transaction_status — check global purchase status\n"
        "Send a data-plan price screenshot to prepare a price update for approval.\n"
        "/help — show this guide"
    )


def handle_owner_command(text, session):
    raw = (text or "").strip()
    if not raw:
        return "Choose a report using the buttons below or send /help."
    normalized = raw.lower()
    command = MENU_COMMANDS.get(normalized, raw.split()[0].lower().split("@")[0])
    if command in {"/start", "/help"}:
        return _help_message()
    if command in {"/stats", "/today"}:
        return build_stats_message(session, "today")
    if command == "/week":
        return build_stats_message(session, "week")
    if command == "/month":
        return build_stats_message(session, "month")
    if command == "/alltime":
        return build_stats_message(session, "all")
    if command == "/users":
        total = _count(session.query(func.count(User.id)))
        return f"👥 WAJ VTU CUSTOMERS\nTotal registered customers: {total:,}"
    if command == "/transactions":
        return build_stats_message(session, "today")
    if command == "/wallet":
        return build_wallet_message(session)
    if command == "/customer":
        parts = raw.split(maxsplit=1)
        return _search_customer(session, parts[1] if len(parts) > 1 else "")
    if command in {"/transaction", "/tx"}:
        parts = raw.split(maxsplit=1)
        return _search_transaction(session, parts[1] if len(parts) > 1 else "")
    if command == "/tickets":
        return _support_report(session)
    if command == "/ticket":
        parts = raw.split(maxsplit=1)
        return _support_report(session, parts[1] if len(parts) > 1 else "")
    if command == "/audit":
        return _audit_report(session)
    if command == "/gateway":
        return _gateway_report()
    if command == "/health":
        return _system_health_report(session)
    if command == "/failures":
        return _transaction_status_report(session, "FAILED")
    if command == "/pending":
        return _transaction_status_report(session, "PENDING")
    if command == "/services":
        return _service_overview(session)
    if command == "/marketing":
        return _marketing_overview(session)
    if command == "/referrals":
        return _referral_overview(session)
    if command == "/transaction_status":
        status = "PAUSED" if _transactions_are_paused(session) else "ACTIVE"
        return f"GLOBAL TRANSACTION STATUS: {status}\\nWallet deposits and automatic refunds remain enabled."
    if normalized in {"🔎 find customer", "find customer"}:
        return "Send /customer followed by exact phone, email or customer ID."
    if normalized in {"🔍 find transaction", "find transaction"}:
        return "Send /transaction followed by exact transaction reference or ID."
    return "I don't recognize that option. Use the buttons below or send /help."


def _answer_callback(callback_query_id, text):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not callback_query_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json={"callback_query_id": callback_query_id, "text": text, "show_alert": False},
            timeout=8,
        ).raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Owner Telegram callback acknowledgement failed (%s)", type(exc).__name__)


def _send_reply(chat_id, message, reply_markup=None):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": str(chat_id),
                "text": message,
                "disable_web_page_preview": True,
                "reply_markup": reply_markup or OWNER_REPLY_KEYBOARD,
            },
            timeout=8,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Owner Telegram command reply failed (%s)", type(exc).__name__)


@owner_telegram_commands_bp.route("/telegram/webhook", methods=["POST"])
def telegram_webhook():
    expected_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip()
    supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected_secret or not hmac.compare_digest(supplied_secret, expected_secret):
        return jsonify({"ok": False}), 403

    update = request.get_json(silent=True) or {}
    callback = update.get("callback_query") or {}
    message = update.get("message") or update.get("edited_message") or callback.get("message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    owner_chat_id = os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip()
    if not chat_id or str(chat_id) != owner_chat_id:
        return jsonify({"ok": True}), 200

    callback = update.get("callback_query") or {}
    if callback:
        callback_message = callback.get("message") or {}
        callback_chat = callback_message.get("chat") or {}
        if str(callback_chat.get("id", "")) != owner_chat_id:
            return jsonify({"ok": True}), 200
        callback_id = callback.get("id")
        action = callback.get("data", "")
        try:
            if action == "transactions:cancel":
                reply = "Transaction control cancelled. No setting was changed."
            elif action == "transactions:pause:confirm":
                reply = _set_transaction_pause(db.session, True)
            elif action == "transactions:resume:confirm":
                reply = _set_transaction_pause(db.session, False)
            elif action == "price_update:approve":
                from services.telegram_screenshot_pricing import apply_pending_price_update
                reply = apply_pending_price_update()
            elif action == "price_update:cancel":
                from services.telegram_screenshot_pricing import cancel_pending_price_update
                reply = cancel_pending_price_update()
            elif action == "manual_price_adjustment:approve":
                from services.telegram_manual_price_adjustments import apply_pending_manual_adjustment
                reply = apply_pending_manual_adjustment()
            elif action == "manual_price_adjustment:cancel":
                from services.telegram_manual_price_adjustments import cancel_pending_manual_adjustment
                reply = cancel_pending_manual_adjustment()
            elif action == "set_plan_cost:approve":
                from services.telegram_set_plan_cost import apply_pending_set_plan_cost
                reply = apply_pending_set_plan_cost()
            elif action == "set_plan_cost:cancel":
                from services.telegram_set_plan_cost import cancel_pending_set_plan_cost
                reply = cancel_pending_set_plan_cost()
            else:
                reply = "Unknown action."
            if callback_id:
                _answer_callback(callback_id, "Price update processed.")
            _send_reply(chat_id, reply)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Owner Telegram price approval failed")
            if callback_id:
                _answer_callback(callback_id, "Update failed. No prices were confirmed.")
            _send_reply(chat_id, "⚠️ The price update failed. No prices were changed. Please retry or inspect the server logs.")
        return jsonify({"ok": True}), 200

    photos = message.get("photo") or []
    document = message.get("document") or {}
    is_image_document = str(document.get("mime_type") or "").lower().startswith("image/")
    if photos or is_image_document:
        try:
            from services.telegram_screenshot_pricing import process_price_screenshot, pending_price_keyboard
            if photos:
                image_file_id, mime_type = photos[-1].get("file_id"), "image/jpeg"
            else:
                image_file_id, mime_type = document.get("file_id"), document.get("mime_type")
            reply, has_preview = process_price_screenshot(
                image_file_id,
                mime_type=mime_type,
            )
            _send_reply(chat_id, reply, reply_markup=pending_price_keyboard() if has_preview else None)
        except Exception as exc:
            db.session.rollback()
            current_app.logger.exception("Owner Telegram screenshot price extraction failed")
            _send_reply(chat_id, "⚠️ I couldn't process that screenshot. No prices were changed. Check the server logs for details.")
        return jsonify({"ok": True}), 200

    text = message.get("text", "")
    if text:
        try:
            from services.telegram_set_plan_cost import process_set_plan_cost, set_plan_cost_keyboard
            set_reply, has_set_preview, set_handled = process_set_plan_cost(text)
            if set_handled:
                _send_reply(chat_id, set_reply, reply_markup=set_plan_cost_keyboard() if has_set_preview else None)
                return jsonify({"ok": True}), 200
            from services.telegram_manual_price_adjustments import (
                process_manual_price_adjustment,
                manual_adjustment_keyboard,
            )
            adjustment_reply, has_adjustment_preview, handled = process_manual_price_adjustment(text)
            if handled:
                _send_reply(
                    chat_id,
                    adjustment_reply,
                    reply_markup=manual_adjustment_keyboard() if has_adjustment_preview else None,
                )
                return jsonify({"ok": True}), 200
            normalized = text.strip().lower()
            if normalized in {"/pause_transactions", "⏸ pause all transactions", "pause all transactions"}:
                prompt, markup = _transaction_control_prompt("pause")
                _send_reply(chat_id, prompt, reply_markup=markup)
            elif normalized in {"/resume_transactions", "▶️ resume transactions", "resume transactions"}:
                prompt, markup = _transaction_control_prompt("resume")
                _send_reply(chat_id, prompt, reply_markup=markup)
            else:
                reply = handle_owner_command(text, db.session)
                _send_reply(chat_id, reply)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Owner Telegram stats command failed")
            _send_reply(chat_id, "Unable to retrieve statistics right now. Please try again.")
    return jsonify({"ok": True}), 200

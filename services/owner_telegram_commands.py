"""Owner-only Telegram command interface for WAJ VTU statistics."""
import hmac
import logging
import os
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, current_app, request, jsonify
from sqlalchemy import func

from models import db, User, Transaction

logger = logging.getLogger("waj.owner_telegram.commands")
owner_telegram_commands_bp = Blueprint("owner_telegram_commands", __name__)
LAGOS = ZoneInfo("Africa/Lagos")

# Persistent reply keyboard shown beneath the message composer in the owner's chat.
OWNER_REPLY_KEYBOARD = {
    "keyboard": [
        [{"text": "📊 Today's Stats"}, {"text": "📅 Weekly Stats"}],
        [{"text": "🗓 Monthly Stats"}, {"text": "📈 All-Time Stats"}],
        [{"text": "👥 Total Users"}, {"text": "🧾 Transactions"}],
        [{"text": "💰 Wallet Overview"}, {"text": "❓ Help & Commands"}],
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
    return "I don't recognize that option. Use the buttons below or send /help."


def _send_reply(chat_id, message):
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
                "reply_markup": OWNER_REPLY_KEYBOARD,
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
    message = update.get("message") or update.get("edited_message") or {}
    chat = message.get("chat") or {}
    chat_id = chat.get("id")
    owner_chat_id = os.getenv("TELEGRAM_OWNER_CHAT_ID", "").strip()
    if not chat_id or str(chat_id) != owner_chat_id:
        return jsonify({"ok": True}), 200

    text = message.get("text", "")
    if text:
        try:
            reply = handle_owner_command(text, db.session)
            _send_reply(chat_id, reply)
        except Exception:
            db.session.rollback()
            current_app.logger.exception("Owner Telegram stats command failed")
            _send_reply(chat_id, "Unable to retrieve statistics right now. Please try again.")
    return jsonify({"ok": True}), 200

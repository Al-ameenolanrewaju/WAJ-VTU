import pytest
from flask import Flask
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models import db, User, Transaction
from services import owner_telegram_commands as commands


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(commands.owner_telegram_commands_bp)
    app.config["TESTING"] = True
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    return app.test_client()


@pytest.fixture
def stats_session():
    engine = create_engine("sqlite:///:memory:")
    db.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        yield session
    finally:
        session.close()
        db.metadata.drop_all(engine)
        engine.dispose()


def make_user(session, suffix, balance, created_at):
    user = User(
        whatsapp_id=f"23480000000{suffix}",
        phone=f"080000000{suffix}",
        name=f"Customer {suffix}",
        wallet_balance=Decimal(balance),
        created_at=created_at,
    )
    session.add(user)
    session.flush()
    return user


def make_transaction(session, user, suffix, kind, amount, status, created_at):
    session.add(Transaction(
        user_id=user.id,
        reference=f"TEST-{suffix}",
        type=kind,
        amount=Decimal(amount),
        status=status,
        created_at=created_at,
    ))


def test_stats_all_time_calculates_customers_transactions_and_volumes(stats_session):
    now = datetime(2026, 12, 17, 10, 0, 0)
    first = make_user(stats_session, "1", "1250.00", now)
    second = make_user(stats_session, "2", "250.00", now - timedelta(days=1))
    make_transaction(stats_session, first, "1", "DEPOSIT", "1000.00", "SUCCESS", now)
    make_transaction(stats_session, first, "2", "DATA", "500.00", "success", now)
    make_transaction(stats_session, second, "3", "AIRTIME", "25.00", "FAILED", now)
    make_transaction(stats_session, second, "4", "DEPOSIT", "10.00", "PENDING", now)
    stats_session.commit()

    report = commands.build_stats_message(stats_session, "all")

    assert "Total customers: 2" in report
    assert "New customers: 2" in report
    assert "Total: 4" in report
    assert "Successful: 2" in report
    assert "Pending: 1" in report
    assert "Failed: 1" in report
    assert "All transactions: ₦1,500.00" in report
    assert "VTU services: ₦500.00" in report
    assert "Wallet deposits: ₦1,000.00" in report
    assert "Current customer wallet balances: ₦1,500.00" in report
    assert "not profit" in report


def test_today_stats_exclude_records_outside_period(stats_session, monkeypatch):
    start = datetime(2026, 12, 17, 0, 0, 0)
    end = start + timedelta(days=1)
    monkeypatch.setattr(commands, "_period_bounds", lambda period: (start, end))
    today_user = make_user(stats_session, "3", "300.00", start + timedelta(hours=2))
    yesterday_user = make_user(stats_session, "4", "700.00", start - timedelta(seconds=1))
    make_transaction(stats_session, today_user, "5", "DATA", "200.00", "SUCCESS", start + timedelta(hours=3))
    make_transaction(stats_session, yesterday_user, "6", "DATA", "900.00", "SUCCESS", start - timedelta(seconds=1))
    stats_session.commit()

    report = commands.build_stats_message(stats_session, "today")

    assert "Total customers: 2" in report
    assert "New customers: 1" in report
    assert "Total: 1" in report
    assert "Successful: 1" in report
    assert "All transactions: ₦200.00" in report
    assert "VTU services: ₦200.00" in report
    assert "Wallet deposits: ₦0.00" in report


def test_help_command_does_not_need_database():
    reply = commands.handle_owner_command("/help", None)
    assert "/today" in reply
    assert "/week" in reply
    assert "/month" in reply
    assert "/alltime" in reply
    assert "/wallet" in reply


def test_persistent_keyboard_labels_map_to_commands():
    assert "WAJ VTU OWNER DASHBOARD" in commands.handle_owner_command("❓ Help & Commands", None)
    assert commands.MENU_COMMANDS["📊 today's stats"] == "/today"
    assert commands.MENU_COMMANDS["📅 weekly stats"] == "/week"
    assert commands.MENU_COMMANDS["🗓 monthly stats"] == "/month"
    assert commands.MENU_COMMANDS["📈 all-time stats"] == "/alltime"
    assert commands.MENU_COMMANDS["💰 wallet overview"] == "/wallet"
    assert commands.OWNER_REPLY_KEYBOARD["one_time_keyboard"] is False
    assert commands.OWNER_REPLY_KEYBOARD["is_persistent"] is True


def test_wallet_button_returns_combined_wallet_balance(stats_session):
    now = datetime(2026, 12, 17, 10, 0, 0)
    make_user(stats_session, "7", "1250.00", now)
    make_user(stats_session, "8", "250.00", now)
    stats_session.commit()

    report = commands.handle_owner_command("💰 Wallet Overview", stats_session)

    assert "Combined customer wallet balance: ₦1,500.00" in report
    assert "not business revenue" in report


def test_unknown_command_returns_help_hint():
    assert "/help" in commands.handle_owner_command("/unknown", None)


def test_webhook_rejects_missing_or_invalid_secret(client, monkeypatch):
    monkeypatch.setattr(commands, "_send_reply", lambda *args: pytest.fail("must not reply"))
    response = client.post("/telegram/webhook", json={"message": {"chat": {"id": 123456}, "text": "/help"}})
    assert response.status_code == 403
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
        json={"message": {"chat": {"id": 123456}, "text": "/help"}},
    )
    assert response.status_code == 403


def test_webhook_ignores_non_owner_chat(client, monkeypatch):
    monkeypatch.setattr(commands, "_send_reply", lambda *args: pytest.fail("must not reply"))
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"message": {"chat": {"id": 999999}, "text": "/help"}},
    )
    assert response.status_code == 200


def test_owner_help_command_replies(client, monkeypatch):
    sent = []
    monkeypatch.setattr(commands, "_send_reply", lambda chat_id, message: sent.append((chat_id, message)))
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"message": {"chat": {"id": 123456}, "text": "/help"}},
    )
    assert response.status_code == 200
    assert sent and sent[0][0] == 123456
    assert "/alltime" in sent[0][1]


def test_webhook_accepts_keyboard_button_text(client, monkeypatch):
    sent = []
    monkeypatch.setattr(commands, "handle_owner_command", lambda text, session: f"handled: {text}")
    monkeypatch.setattr(commands, "_send_reply", lambda chat_id, message: sent.append((chat_id, message)))
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"message": {"chat": {"id": 123456}, "text": "📊 Today's Stats"}},
    )
    assert response.status_code == 200
    assert sent == [(123456, "handled: 📊 Today's Stats")]



def test_owner_photo_creates_price_preview_without_applying(client, monkeypatch):
    sent = []
    monkeypatch.setattr(
        "services.telegram_screenshot_pricing.process_price_screenshot",
        lambda file_id, mime_type: ("PRICE PREVIEW", True),
    )
    monkeypatch.setattr(
        "services.telegram_screenshot_pricing.pending_price_keyboard",
        lambda: {"inline_keyboard": [[{"text": "Approve", "callback_data": "price_update:approve"}]]},
    )
    monkeypatch.setattr(commands, "_send_reply", lambda chat_id, message, reply_markup=None: sent.append((chat_id, message, reply_markup)))
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"message": {"chat": {"id": 123456}, "photo": [{"file_id": "small"}, {"file_id": "large"}]}},
    )
    assert response.status_code == 200
    assert sent[0][0:2] == (123456, "PRICE PREVIEW")
    assert sent[0][2]["inline_keyboard"]


def test_owner_approval_callback_is_owner_scoped(client, monkeypatch):
    sent = []
    monkeypatch.setattr(
        "services.telegram_screenshot_pricing.apply_pending_price_update",
        lambda: "UPDATED 2 PLANS",
    )
    monkeypatch.setattr(commands, "_answer_callback", lambda *args: None)
    monkeypatch.setattr(commands, "_send_reply", lambda chat_id, message, reply_markup=None: sent.append((chat_id, message)))
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"callback_query": {
            "id": "callback-1",
            "data": "price_update:approve",
            "message": {"chat": {"id": 123456}},
        }},
    )
    assert response.status_code == 200
    assert sent == [(123456, "UPDATED 2 PLANS")]


def test_non_owner_photo_is_ignored(client, monkeypatch):
    monkeypatch.setattr(
        "services.telegram_screenshot_pricing.process_price_screenshot",
        lambda *args, **kwargs: pytest.fail("non-owner image must not be processed"),
    )
    response = client.post(
        "/telegram/webhook",
        headers={"X-Telegram-Bot-Api-Secret-Token": "webhook-test-secret"},
        json={"message": {"chat": {"id": 999999}, "photo": [{"file_id": "private"}]}},
    )
    assert response.status_code == 200


def test_read_only_customer_lookup_by_phone_and_id(stats_session):
    user = make_user(stats_session, "9", "75.00", datetime(2026, 12, 18, 10, 0, 0))
    stats_session.commit()
    by_phone = commands.handle_owner_command(f"/customer {user.phone}", stats_session)
    by_id = commands.handle_owner_command(f"/customer {user.id}", stats_session)
    assert "CUSTOMER LOOKUP — READ ONLY" in by_phone
    assert user.phone in by_phone
    assert "Wallet information is view-only" in by_id


def test_read_only_transaction_lookup_by_reference(stats_session):
    user = make_user(stats_session, "10", "0.00", datetime(2026, 12, 18, 10, 0, 0))
    make_transaction(stats_session, user, "LOOKUP", "DATA", "350.00", "SUCCESS", datetime(2026, 12, 18, 11, 0, 0))
    stats_session.commit()
    report = commands.handle_owner_command("/transaction TEST-LOOKUP", stats_session)
    assert "TRANSACTION LOOKUP — READ ONLY" in report
    assert "TEST-LOOKUP" in report
    assert "₦350.00" in report


def test_lookup_commands_require_exact_identifiers(stats_session):
    assert "Send /customer" in commands.handle_owner_command("/customer", stats_session)
    assert "Send /transaction" in commands.handle_owner_command("/transaction", stats_session)
    assert "No matching customer" in commands.handle_owner_command("/customer unknown", stats_session)
    assert "No matching transaction" in commands.handle_owner_command("/transaction unknown", stats_session)


def test_support_queue_and_ticket_lookup_are_read_only(stats_session):
    ticket = commands.SupportTicket(
        ticket_code="WAJ-SUP-TEST1",
        customer_phone="08012345678",
        service_type="DATA",
        category="Failed data purchase",
        description="Customer reports that the data bundle was not received.",
        status="OPEN",
    )
    stats_session.add(ticket)
    stats_session.commit()
    queue = commands.handle_owner_command("/tickets", stats_session)
    detail = commands.handle_owner_command("/ticket WAJ-SUP-TEST1", stats_session)
    assert "SUPPORT QUEUE — READ ONLY" in queue
    assert "WAJ-SUP-TEST1" in queue
    assert "SUPPORT TICKET — READ ONLY" in detail
    assert "Failed data purchase" in detail
    assert "not received" in detail


def test_audit_report_is_read_only(stats_session):
    stats_session.add(commands.AdminAuditLog(
        username="admin",
        action="provider_settings_viewed",
        success=True,
        reason="Viewed provider configuration",
    ))
    stats_session.commit()
    report = commands.handle_owner_command("/audit", stats_session)
    assert "RECENT ADMIN AUDIT — READ ONLY" in report
    assert "provider_settings_viewed" in report
    assert "SUCCESS" in report



def test_gateway_report_shows_active_provider_and_secret_presence(monkeypatch):
    monkeypatch.setenv("PAYSTACK_SECRET_KEY", "test-secret")
    monkeypatch.delenv("FLW_SECRET_KEY", raising=False)
    monkeypatch.setattr("wallet_service.get_active_payment_provider", lambda: "paystack")
    report = commands.handle_owner_command("/gateway", None)
    assert "Active for new deposits: Paystack" in report
    assert "Paystack credentials: Configured" in report
    assert "Flutterwave credentials: Missing" in report
    assert "test-secret" not in report
    assert "not live gateway API availability" in report


def test_system_health_report_checks_database_and_integration_configuration(stats_session, monkeypatch):
    monkeypatch.setenv("META_API_TOKEN", "meta-test")
    monkeypatch.setenv("META_PHONE_NUMBER_ID", "phone-test")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-test")
    monkeypatch.delenv("PAYSTACK_SECRET_KEY", raising=False)
    monkeypatch.setenv("FLW_SECRET_KEY", "flw-test")
    report = commands.handle_owner_command("/health", stats_session)
    assert "Database read: OK" in report
    assert "WhatsApp Cloud API: Configured" in report
    assert "Telegram bot: Configured" in report
    assert "Paystack: Missing configuration" in report
    assert "Flutterwave: Configured" in report
    assert "not a live provider uptime test" in report


def test_gateway_and_health_buttons_are_persistent_menu_options():
    assert commands.MENU_COMMANDS["🛠 gateway status"] == "/gateway"
    assert commands.MENU_COMMANDS["🩺 system health"] == "/health"
    assert "PAYMENT GATEWAY STATUS" in commands.handle_owner_command("🛠 Gateway Status", None)


def test_expanded_owner_keyboard_buttons_are_registered():
    expected = {
        "🎫 support tickets": "/tickets",
        "📋 admin audit": "/audit",
        "🚨 failed transactions": "/failures",
        "⏳ pending transactions": "/pending",
        "🧩 service overview": "/services",
        "📣 marketing overview": "/marketing",
        "🤝 referral overview": "/referrals",
    }
    assert all(commands.MENU_COMMANDS[key] == value for key, value in expected.items())
    keyboard_text = {
        button["text"]
        for row in commands.OWNER_REPLY_KEYBOARD["keyboard"]
        for button in row
    }
    assert {"🎫 Support Tickets", "📋 Admin Audit", "🚨 Failed Transactions",
            "⏳ Pending Transactions", "🧩 Service Overview",
            "📣 Marketing Overview", "🤝 Referral Overview"} <= keyboard_text


def test_failed_and_pending_transaction_reports_are_read_only(stats_session):
    user = make_user(stats_session, "91", "0.00", datetime(2026, 12, 18, 10, 0, 0))
    make_transaction(stats_session, user, "FAIL", "DATA", "250.00", "FAILED", datetime(2026, 12, 18, 11, 0, 0))
    make_transaction(stats_session, user, "WAIT", "AIRTIME", "100.00", "PENDING", datetime(2026, 12, 18, 12, 0, 0))
    stats_session.commit()
    failed = commands.handle_owner_command("/failures", stats_session)
    pending = commands.handle_owner_command("/pending", stats_session)
    assert "FAILED TRANSACTIONS" in failed and "TEST-FAIL" in failed
    assert "PENDING TRANSACTIONS" in pending and "TEST-WAIT" in pending
    assert stats_session.query(Transaction).filter_by(reference="TEST-FAIL").one().status == "FAILED"


def test_service_marketing_and_referral_reports_handle_empty_database(stats_session):
    assert "SERVICE OVERVIEW" in commands.handle_owner_command("/services", stats_session)
    assert "MARKETING OVERVIEW — 0 campaigns" in commands.handle_owner_command("/marketing", stats_session)
    assert "REFERRAL OVERVIEW — 0 referrals" in commands.handle_owner_command("/referrals", stats_session)


def test_telegram_transaction_controls_persist_pause_and_resume(stats_session):
    assert commands._transactions_are_paused(stats_session) is False
    paused_message = commands._set_transaction_pause(stats_session, True)
    assert "PAUSED" in paused_message
    assert commands._transactions_are_paused(stats_session) is True

    setting = stats_session.query(commands.MarketingSetting).filter_by(
        key="global_transactions_paused"
    ).one()
    assert setting.value == "true"

    resumed_message = commands._set_transaction_pause(stats_session, False)
    assert "RESUMED" in resumed_message
    assert commands._transactions_are_paused(stats_session) is False
    assert setting.value == "false"

    audit_actions = [
        row.action for row in stats_session.query(commands.AdminAuditLog)
        .order_by(commands.AdminAuditLog.id.asc()).all()
    ]
    assert audit_actions == [
        "global_transactions_paused",
        "global_transactions_resumed",
    ]
    assert "wallet deposits" in paused_message.lower()
    assert "automatic refunds" in resumed_message.lower()


def test_telegram_transaction_controls_require_confirmation_and_are_in_keyboard():
    pause_prompt, pause_markup = commands._transaction_control_prompt("pause")
    resume_prompt, resume_markup = commands._transaction_control_prompt("resume")

    assert "PAUSE all new VTU purchases" in pause_prompt
    assert "RESUME all VTU purchases" in resume_prompt
    assert pause_markup["inline_keyboard"][0][0]["callback_data"] == "transactions:pause:confirm"
    assert resume_markup["inline_keyboard"][0][0]["callback_data"] == "transactions:resume:confirm"
    assert pause_markup["inline_keyboard"][0][1]["callback_data"] == "transactions:cancel"

    keyboard_text = {
        button["text"]
        for row in commands.OWNER_REPLY_KEYBOARD["keyboard"]
        for button in row
    }
    assert {"⏸ Pause All Transactions", "▶️ Resume Transactions"} <= keyboard_text
    assert commands.MENU_COMMANDS["⏸ pause all transactions"] == "/pause_transactions"
    assert commands.MENU_COMMANDS["▶️ resume transactions"] == "/resume_transactions"


def test_telegram_transaction_status_command_reports_current_state(stats_session):
    assert "ACTIVE" in commands.handle_owner_command("/transaction_status", stats_session)
    commands._set_transaction_pause(stats_session, True)
    report = commands.handle_owner_command("/transaction_status", stats_session)
    assert "PAUSED" in report
    assert "Wallet deposits" in report

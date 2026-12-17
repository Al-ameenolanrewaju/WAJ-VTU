"""Unit tests for private owner Telegram notifications.

These tests exercise the SQLAlchemy lifecycle callbacks without making network
requests or requiring a live database/Telegram bot.
"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from services import owner_telegram as notifications


class User:
    def __init__(self, name="A Customer", phone="2348000000000"):
        self.name = name
        self.phone = phone


class Transaction:
    def __init__(
        self,
        reference="WAJ_TEST_001",
        tx_type="DATA",
        amount="500.00",
        status="PENDING",
        provider_name="swiftbills",
        description="MTN data",
    ):
        self.reference = reference
        self.type = tx_type
        self.amount = amount
        self.status = status
        self.provider_name = provider_name
        self.description = description


@pytest.fixture(autouse=True)
def telegram_enabled(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    monkeypatch.setattr(notifications, "_deliver_async", Mock())


def make_session(new=None, dirty=None):
    return SimpleNamespace(
        info={},
        new=list(new or []),
        dirty=list(dirty or []),
    )


def test_new_customer_notification_is_queued_until_commit():
    customer = User()
    session = make_session(new=[customer])

    notifications._after_flush(session, None)

    notifications._deliver_async.assert_not_called()
    assert len(session.info["waj_owner_telegram_events"]) == 1

    notifications._after_commit(session)

    notifications._deliver_async.assert_called_once_with(
        "WAJ VTU — 👤 NEW CUSTOMER\n"
        "Name: A Customer\nPhone: 2348000000000"
    )
    assert "waj_owner_telegram_events" not in session.info


def test_new_transaction_notification_contains_reference_amount_and_status():
    tx = Transaction()
    session = make_session(new=[tx])

    notifications._after_flush(session, None)
    notifications._after_commit(session)

    message = notifications._deliver_async.call_args.args[0]
    assert "NEW TRANSACTION" in message
    assert "WAJ_TEST_001" in message
    assert "₦500.00" in message
    assert "Status: PENDING" in message
    assert "Provider: swiftbills" in message


def test_transaction_status_change_is_reported_after_commit():
    tx = Transaction(status="SUCCESS")
    tx._sa_instance_state = SimpleNamespace(
        attrs=SimpleNamespace(
            status=SimpleNamespace(
                history=SimpleNamespace(has_changes=lambda: True)
            )
        )
    )
    session = make_session(dirty=[tx])

    notifications._after_flush(session, None)
    notifications._after_commit(session)

    message = notifications._deliver_async.call_args.args[0]
    assert "TRANSACTION STATUS UPDATE" in message
    assert "Status: SUCCESS" in message


def test_rollback_discards_queued_notifications():
    session = make_session(new=[User()])
    notifications._after_flush(session, None)

    notifications._after_rollback(session)
    notifications._after_commit(session)

    notifications._deliver_async.assert_not_called()
    assert "waj_owner_telegram_events" not in session.info


def test_notifications_are_disabled_without_both_credentials(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    session = make_session(new=[User()])

    notifications._after_flush(session, None)
    notifications._after_commit(session)

    notifications._deliver_async.assert_not_called()
    assert "waj_owner_telegram_events" not in session.info


def test_telegram_http_failure_does_not_log_bot_token(monkeypatch, caplog):
    token = "test-token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    response = Mock(status_code=400)
    response.json.return_value = {
        "ok": False,
        "description": "Bad Request: chat not found",
    }
    post = Mock(return_value=response)
    monkeypatch.setattr(notifications.requests, "post", post)

    notifications._send("test notification")

    post.assert_called_once()
    assert post.call_args.kwargs["timeout"] == 8
    assert "HTTP 400" in caplog.text
    assert "chat not found" in caplog.text
    assert token not in caplog.text
    assert "api.telegram.org/bot" not in caplog.text


def test_request_exception_does_not_log_request_url_or_bot_token(monkeypatch, caplog):
    token = "test-token"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    post = Mock(side_effect=requests.ConnectionError(
        f"connection failed for https://api.telegram.org/bot{token}/sendMessage"
    ))
    monkeypatch.setattr(notifications.requests, "post", post)

    notifications._send("test notification")

    assert "ConnectionError" in caplog.text
    assert token not in caplog.text
    assert "api.telegram.org/bot" not in caplog.text



def test_successful_authentication_notification_is_sent(monkeypatch):
    notifications.notify_auth_activity("LOGIN", user_id=42, success=True)
    notifications._deliver_async.assert_called_once_with(
        "WAJ VTU — 🔐 AUTHENTICATION SUCCESS\nAction: LOGIN\nCustomer ID: 42"
    )


def test_failed_authentication_notification_is_sanitized(monkeypatch):
    notifications.notify_auth_activity("LOGIN", email="customer@example.com", success=False)
    message = notifications._deliver_async.call_args.args[0]
    assert "AUTHENTICATION FAILED" in message
    assert "customer@example.com" in message
    assert "password" not in message.lower()


def test_page_visits_are_not_notified():
    from models import VisitorLog

    session = make_session(new=[VisitorLog(visitor_id="visitor", path="/dashboard", source="Direct")])
    notifications._after_flush(session, None)
    notifications._after_commit(session)
    notifications._deliver_async.assert_not_called()


def test_failed_transaction_notification_includes_provider_rejection_details():
    tx = Transaction(status="FAILED")
    tx.meta_data = {
        "provider_reason": "Invalid plan for this network",
        "http_status": 422,
        "provider_response": {
            "status": "failed",
            "message": "Invalid plan for this network",
            "error_code": "PLAN_NOT_ALLOWED",
        },
    }
    session = make_session(new=[tx])

    notifications._after_flush(session, None)
    notifications._after_commit(session)

    message = notifications._deliver_async.call_args.args[0]
    assert "Reason: Invalid plan for this network" in message
    assert "HTTP status: 422" in message
    assert '"error_code":"PLAN_NOT_ALLOWED"' in message
    assert "API response:" in message


def test_provider_diagnostic_redacts_sensitive_response_fields():
    tx = Transaction(status="FAILED")
    tx.meta_data = {
        "provider_reason": "Rejected",
        "provider_response": {
            "message": "Rejected",
            "token": "private-token-value",
            "api_key": "private-api-key",
        },
    }

    lines = notifications._provider_diagnostic_lines(tx)
    message = "\\n".join(lines)

    assert "Rejected" in message
    assert "[REDACTED]" in message
    assert "private-token-value" not in message
    assert "private-api-key" not in message

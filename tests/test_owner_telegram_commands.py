import pytest
from flask import Flask

from services import owner_telegram_commands as commands


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(commands.owner_telegram_commands_bp)
    app.config["TESTING"] = True
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "webhook-test-secret")
    monkeypatch.setenv("TELEGRAM_OWNER_CHAT_ID", "123456")
    return app.test_client()


def test_help_command_does_not_need_database():
    reply = commands.handle_owner_command("/help", None)
    assert "/today" in reply
    assert "/week" in reply
    assert "/month" in reply
    assert "/alltime" in reply


def test_unknown_command_returns_help_hint():
    assert "/help" in commands.handle_owner_command("/unknown", None)


def test_webhook_rejects_missing_or_invalid_secret(client, monkeypatch):
    send = monkeypatch.setattr(commands, "_send_reply", lambda *args: pytest.fail("must not reply"))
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

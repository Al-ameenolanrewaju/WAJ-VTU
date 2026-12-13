"""Regression coverage for admin-managed login announcements."""
import os
import uuid
from decimal import Decimal

import pytest

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "meta-token")
os.environ.setdefault("ALLOW_DB_MUTATIONS", "true")
os.environ.setdefault("IS_TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import app, db
from models import User, UserNotification
from services.marketing_settings import set_marketing_setting


@pytest.fixture
def client():
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        with app.app_context():
            db.create_all()
        yield test_client
        with app.app_context():
            db.session.rollback()
            UserNotification.query.delete()
            User.query.filter(User.email.like("announcement-test-%")).delete(synchronize_session=False)
            db.session.commit()


def _create_user():
    suffix = uuid.uuid4().hex[:12]
    user = User(
        whatsapp_id=f"234800000{suffix}@c.us",
        phone=f"234800000{suffix}",
        name="Announcement Test",
        email=f"announcement-test-{suffix}@example.com",
        wallet_balance=Decimal("0.00"),
        referral_code=f"WAJ{suffix[:8].upper()}",
    )
    db.session.add(user)
    db.session.commit()
    return user.id


def _set_announcement(title, message, enabled=True):
    set_marketing_setting("LOGIN_ANNOUNCEMENT_TITLE", title)
    set_marketing_setting("LOGIN_ANNOUNCEMENT_MESSAGE", message)
    set_marketing_setting("LOGIN_ANNOUNCEMENT_ENABLED", "true" if enabled else "false")


def test_login_announcement_is_shown_until_customer_dismisses_it(client):
    with app.app_context():
        user_id = _create_user()
        _set_announcement("Service update", "Wallet funding is available.")

    with client.session_transaction() as session:
        session["user_id"] = user_id

    pending_url = "/admin/marketing/api/announcement/pending"
    first = client.get(pending_url)
    assert first.status_code == 200
    announcement = first.get_json()["announcement"]
    assert announcement["title"] == "Service update"
    assert announcement["message"] == "Wallet funding is available."

    dismissed = client.post(
        f"/admin/marketing/api/announcement/{announcement['id']}/dismiss"
    )
    assert dismissed.status_code == 200
    assert dismissed.get_json()["status"] == "success"
    assert client.get(pending_url).get_json()["announcement"] is None

    with app.app_context():
        saved = db.session.get(UserNotification, announcement["id"])
        assert saved.is_read is True


def test_updated_announcement_is_shown_again_to_customer(client):
    with app.app_context():
        user_id = _create_user()
        _set_announcement("First notice", "First message.")

    with client.session_transaction() as session:
        session["user_id"] = user_id

    pending_url = "/admin/marketing/api/announcement/pending"
    first = client.get(pending_url).get_json()["announcement"]
    client.post(f"/admin/marketing/api/announcement/{first['id']}/dismiss")

    with app.app_context():
        _set_announcement("Second notice", "Updated message.")

    second = client.get(pending_url).get_json()["announcement"]
    assert second["title"] == "Second notice"
    assert second["message"] == "Updated message."
    assert second["id"] != first["id"]


def test_admin_can_save_announcement_without_server_error(client, monkeypatch):
    import app as app_module

    with app.app_context():
        user_id = _create_user()
        user = db.session.get(User, user_id)
        admin_email = user.email
        monkeypatch.setattr(app_module, "ADMIN_EMAIL", admin_email)

    csrf_token = "announcement-admin-csrf-token"
    with client.session_transaction() as session:
        session["user_id"] = user_id
        session["admin_csrf_token"] = csrf_token

    response = client.post(
        "/admin/marketing/announcements",
        data={
            "csrf_token": csrf_token,
            "title": "Service update",
            "message": "Wallet funding is available.",
            "enabled": "on",
        },
    )

    assert response.status_code == 302
    assert response.headers["Location"].endswith("/admin/marketing/announcements")
    with app.app_context():
        assert db.session.get(User, user_id) is not None
        from services.marketing_settings import get_marketing_setting
        assert get_marketing_setting("LOGIN_ANNOUNCEMENT_ENABLED") == "true"
        assert get_marketing_setting("LOGIN_ANNOUNCEMENT_MESSAGE") == "Wallet funding is available."

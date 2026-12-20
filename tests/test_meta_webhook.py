import os
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import requests

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "meta-token")
os.environ.setdefault("ALLOW_DB_MUTATIONS", "true")
os.environ.setdefault("IS_TESTING", "true")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app import app


@pytest.fixture
def client():
    app.config.update(TESTING=True)
    with app.test_client() as client:
        yield client


def test_pwa_manifest_and_service_worker_are_available(client):
    manifest_response = client.get("/static/manifest.webmanifest")
    assert manifest_response.status_code == 200
    manifest = manifest_response.get_json()
    assert manifest["name"] == "WAJ VTU"
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"

    worker_response = client.get("/static/service-worker.js")
    assert worker_response.status_code == 200
    assert "self.addEventListener('install'" in worker_response.get_data(as_text=True)


def test_meta_verification_route(client):
    response = client.get(
        "/webhook?hub.mode=subscribe&hub.challenge=abc123&hub.verify_token=meta-token"
    )

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "abc123"


def test_malicious_payloads_are_rejected(client):
    response = client.get(
        "/admin/users?q=<script>alert(1)</script>",
        headers={"Authorization": "Basic YWRtaW46c2VjcmV0"},
    )

    assert response.status_code == 400
    assert response.get_json()["status"] == "rejected"


def test_blank_phone_does_not_create_default_user(client):
    import app as app_module

    with app_module.app.app_context():
        app_module.db.session.query(app_module.Transaction).delete()
        app_module.db.session.query(app_module.User).delete()
        app_module.db.session.commit()

        assert app_module.get_or_create_user("") is None
        assert app_module.get_or_create_user(None) is None
        assert app_module.User.query.count() == 0


def test_settle_transaction_records_provider_metadata(client):
    import app as app_module

    with app_module.app.app_context():
        app_module.db.session.query(app_module.UserNotification).delete()
        app_module.db.session.query(app_module.Transaction).delete()
        app_module.db.session.query(app_module.User).delete()
        user = app_module.User(
            whatsapp_id="provider-trace-user",
            phone="2348000000002",
            name="Provider Trace",
            wallet_balance=Decimal("1000.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id

        result = {
            "status": "SUCCESS",
            "reference": "REF_PROVIDER_TRACE",
            "provider": "swiftbills",
            "provider_reference": "SB-REQ-1001",
            "data": {"status": "success"},
        }

        assert app_module.settle_transaction(user, result, Decimal("250.00"), "DATA", "2348000000002", "Data purchase") is True

        tx = app_module.Transaction.query.filter_by(reference="REF_PROVIDER_TRACE").one()
        assert tx.provider_name == "swiftbills"
        assert tx.provider_reference == "SB-REQ-1001"

        notification = app_module.UserNotification.query.filter_by(
            user_id=user_id,
            notification_type="TRANSACTION",
        ).one()
        assert notification.title == "Transaction completed successfully"
        assert "Data purchase completed successfully." in notification.message
        assert "Amount: ₦250.00" in notification.message
        assert "Recipient: 2348000000002" in notification.message
        assert "Reference: REF_PROVIDER_TRACE" in notification.message

    with client.session_transaction() as session:
        session["user_id"] = user_id
    bell_notifications = client.get("/api/notifications").get_json()["notifications"]
    assert any(item["type"] == "TRANSACTION" for item in bell_notifications)


def test_admin_login_and_wallet_adjustment_are_audited(client):
    import app as app_module

    app_module.ADMIN_USERNAME = "admin"
    app_module.ADMIN_PASSWORD = "secret"

    with app_module.app.app_context():
        app_module.db.session.query(app_module.AdminAuditLog).delete()
        app_module.db.session.query(app_module.Transaction).delete()
        app_module.db.session.query(app_module.User).delete()
        
        app_module.ADMIN_EMAIL = "admin@example.com"

        user = app_module.User(
            whatsapp_id="2348000000001",
            phone="2348000000001",
            name="Audit User",
            wallet_balance=Decimal("10.00"),
            email="admin@example.com"
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id

    login_response = client.get(
        "/admin/dashboard",
    )
    assert login_response.status_code == 200

    bad_adjustment = client.post(
        f"/admin/user/{user_id}/fund",
        data={"amount": "999", "action_type": "DEBIT", "csrf_token": "invalid"},
    )
    assert bad_adjustment.status_code == 403

    with app_module.app.app_context():
        entries = app_module.AdminAuditLog.query.order_by(app_module.AdminAuditLog.created_at.desc()).all()
        assert any(entry.action == "login" and entry.success for entry in entries)
        assert any(entry.action == "wallet_adjustment" and not entry.success for entry in entries)


def test_admin_email_login_does_not_require_password(client):
    import app as app_module

    test_key = uuid.uuid4().hex
    admin_email = f"admin-{test_key}@example.com"
    app_module.app.config["ADMIN_EMAIL"] = admin_email
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"web_admin_{test_key}",
            phone=f"234{test_key[:10]}",
            name="Admin",
            email=admin_email,
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

    response = client.post("/login", data={"email": admin_email})

    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session["is_admin"] is True


def test_saved_service_belongs_to_logged_in_user(client):
    import app as app_module

    test_key = uuid.uuid4().hex
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"web_saved_{test_key}",
            phone=f"235{test_key[:10]}",
            name="Saved Service User",
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id

    response = client.post(
        "/saved-services",
        data={
            "service_type": "electricity",
            "provider": "IKEDC",
            "identifier": "MTR-12345",
            "label": "Home meter",
        },
    )

    assert response.status_code == 302
    with app_module.app.app_context():
        saved = app_module.SavedService.query.filter_by(user_id=user_id).one()
        saved_id = saved.id
        assert saved.identifier == "MTR-12345"

    response = client.post(f"/saved-services/{saved_id}/delete")
    assert response.status_code == 302
    with app_module.app.app_context():
        assert app_module.db.session.get(app_module.SavedService, saved_id) is None


def test_meta_message_payload_is_accepted(client):
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": "2348012345678",
                                    "id": "wamid.123",
                                    "timestamp": "1710000000",
                                    "type": "text",
                                    "text": {"body": "MENU"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }

    response = client.post("/webhook", json=payload)
    assert response.status_code == 200


@pytest.mark.parametrize("message_type", ["image", "audio", "video", "document", "interactive"])
def test_webhook_rejects_non_text_messages(client, monkeypatch, message_type):
    import app as app_module

    sent_messages = []

    class ImmediateThread:
        def __init__(self, target, args=()):
            self.target = target
            self.args = args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(app_module.threading, "Thread", ImmediateThread)
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda recipient, text: sent_messages.append((recipient, text)),
    )
    monkeypatch.setattr(
        app_module,
        "get_or_create_user",
        lambda _sender: pytest.fail("non-text messages must not create or look up users"),
    )
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": "2348012345678",
                                    "id": "wamid.non-text",
                                    "type": message_type,
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }

    response = client.post("/webhook", json=payload)

    assert response.status_code == 200
    assert response.get_json() == {"status": "ignored", "reason": "text_only"}
    assert sent_messages == [
        ("2348012345678", "I can only process text messages. Please type your request.")
    ]


def test_webhook_ignores_new_user_when_db_mutations_disabled(client):
    import app as app_module

    app_module.ALLOW_DB_MUTATIONS = False
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "from": "2348099999999",
                                    "id": "wamid.456",
                                    "timestamp": "1710000001",
                                    "type": "text",
                                    "text": {"body": "MENU"},
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }

    response = client.post("/webhook", json=payload)
    assert response.status_code == 200
    assert response.get_json()["status"] == "ignored"


def test_webhook_ignores_non_message_events(client, monkeypatch):
    sent_messages = []
    monkeypatch.setattr(
        "app.send_whatsapp_message",
        lambda recipient, text: sent_messages.append((recipient, text)),
    )
    payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "statuses": [
                                {"id": "msg_1", "status": "read", "recipient_id": "2348012345678"}
                            ]
                        }
                    }
                ]
            }
        ]
    }

    response = client.post("/webhook", json=payload)
    assert response.status_code == 200
    assert response.get_json()["status"] == "ignored"
    assert sent_messages == []


def test_data_purchase_applies_margin_from_selected_plan(monkeypatch, client):
    import app as app_module
    import chat_agent
    import provider
    import services.pricing_service as pricing_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(
            provider,
            "fetch_data_variations",
            lambda network: [{
                "name": "5GB plan",
                "variation_code": "5GB",
                "variation_amount": "478.92",
            }],
        )
        captured = {}

        def fake_purchase(phone, network, plan_code, amount, **kwargs):
            captured["amount"] = amount
            return {"status": "SUCCESS", "reference": "DATA-TEST"}

        monkeypatch.setattr(provider, "process_data_purchase", fake_purchase)
        test_markup = lambda service_type, base_amount: base_amount * Decimal("0.10")
        monkeypatch.setattr(app_module, "get_markup", test_markup)
        monkeypatch.setattr(pricing_service, "get_markup", test_markup)

        result = chat_agent.execute_tool(
            app_module.app,
            app_module.db,
            user,
            user.phone,
            "buy_data",
            {
                "network": "MTN",
                "plan_code": "5GB",
                "amount": "526.81",
                "phone": user.phone,
                "confirm": True,
            },
        )

        assert result["status"] == "success"
        assert captured["amount"] == 478.92
        assert user.wallet_balance == Decimal("473.19")
        transaction = app_module.Transaction.query.filter_by(reference="DATA-TEST").one()
        assert transaction.amount == Decimal("526.81")


def test_data_purchase_accepts_normalized_plan_aliases(monkeypatch):
    import app as app_module
    import chat_agent
    import provider
    import services.pricing_service as pricing_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(
            provider,
            "fetch_data_variations",
            lambda network: [{
                "name": "MTN 1GB Weekly (SME)",
                "variation_code": "swiftbills:1:101",
                "variation_amount": "450.00",
            }],
        )

        def fake_purchase(phone, network, plan_code, amount, **kwargs):
            assert plan_code == "swiftbills:1:101"
            return {"status": "SUCCESS", "reference": "DATA-ALIAS-TEST"}

        monkeypatch.setattr(provider, "process_data_purchase", fake_purchase)
        test_markup = lambda service_type, base_amount: Decimal("0.00")
        monkeypatch.setattr(app_module, "get_markup", test_markup)
        monkeypatch.setattr(pricing_service, "get_markup", test_markup)

        result = chat_agent.execute_tool(
            app_module.app,
            app_module.db,
            user,
            user.phone,
            "buy_data",
            {
                "network": "MTN",
                "plan_code": "MTN_1GB_WEEKLY_SME",
                "amount": "450.00",
                "phone": user.phone,
                "confirm": True,
            },
        )

        assert result["status"] == "success"
        assert result["reference"] == "DATA-ALIAS-TEST"


def test_data_purchase_requires_explicit_confirmation(monkeypatch):
    import app as app_module
    import chat_agent
    import provider
    import services.pricing_service as pricing_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(
            provider,
            "fetch_data_variations",
            lambda network: [{
                "name": "MTN 1GB Weekly",
                "variation_code": "swiftbills:1:101",
                "variation_amount": "450.00",
            }],
        )

        called = {"count": 0}
        def fake_purchase(phone, network, plan_code, amount, **kwargs):
            called["count"] += 1
            return {"status": "SUCCESS", "reference": "DATA-PENDING-CONFIRM"}

        monkeypatch.setattr(provider, "process_data_purchase", fake_purchase)
        test_markup = lambda service_type, base_amount: Decimal("0.00")
        monkeypatch.setattr(app_module, "get_markup", test_markup)
        monkeypatch.setattr(pricing_service, "get_markup", test_markup)

        result = chat_agent.execute_tool(
            app_module.app,
            app_module.db,
            user,
            user.phone,
            "buy_data",
            {
                "network": "MTN",
                "plan_code": "swiftbills:1:101",
                "amount": "450.00",
                "phone": user.phone,
            },
        )

        assert result["status"] == "pending_confirmation"
        assert called["count"] == 0
        assert user.wallet_balance == Decimal("1000.00")


def test_yes_reply_confirms_pending_data_purchase(monkeypatch):
    import app as app_module
    import chat_agent
    import provider
    import services.pricing_service as pricing_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
            state_data={
                "pending_confirmation": {
                    "tool_name": "buy_data",
                    "kwargs": {
                        "network": "MTN",
                        "plan_code": "swiftbills:1:101",
                        "amount": "450.00",
                        "phone": "2348000000001",
                    },
                }
            },
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(provider, "fetch_data_variations", lambda network: [{
            "name": "MTN 1GB Weekly",
            "variation_code": "swiftbills:1:101",
            "variation_amount": "450.00",
        }])

        def fake_purchase(phone, network, plan_code, amount, **kwargs):
            return {"status": "SUCCESS", "reference": "CONFIRMED-DATA"}

        monkeypatch.setattr(provider, "process_data_purchase", fake_purchase)
        test_markup = lambda service_type, base_amount: Decimal("0.00")
        monkeypatch.setattr(app_module, "get_markup", test_markup)
        monkeypatch.setattr(pricing_service, "get_markup", test_markup)
        monkeypatch.setattr(chat_agent, "get_groq_client", lambda: None)

        sent = []
        monkeypatch.setattr(app_module, "send_whatsapp_message", lambda recipient, text: sent.append((recipient, text)) or True)

        chat_agent.handle_chat_message(app_module.app, app_module.db, user, "YES", "123456", user.phone)

        assert sent and "Successfully purchased data" in sent[-1][1]
        assert user.state_data.get("pending_confirmation") is None


def test_handle_chat_message_auto_buys_data_when_plan_and_phone_are_sent_together(monkeypatch):
    import app as app_module
    import chat_agent
    import provider
    import services.pricing_service as pricing_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
            state_data={
                "last_data_plans": {
                    "network": "MTN",
                    "plans": [{
                        "name": "MTN 1GB DATA SHARE (7 DAYS)",
                        "variation_code": "swiftbills:1:101",
                        "variation_amount": "450.00",
                    }],
                }
            },
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        def fake_purchase(phone, network, plan_code, amount, **kwargs):
            assert phone == "2348000000001"
            assert network == "MTN"
            assert plan_code == "swiftbills:1:101"
            assert amount == 450.0
            return {"status": "SUCCESS", "reference": "AUTO-DATA"}

        monkeypatch.setattr(provider, "fetch_data_variations", lambda network: [{
            "name": "MTN 1GB DATA SHARE (7 DAYS)",
            "variation_code": "swiftbills:1:101",
            "variation_amount": "450.00",
        }])
        monkeypatch.setattr(provider, "process_data_purchase", fake_purchase)
        test_markup = lambda service_type, base_amount: Decimal("0.00")
        monkeypatch.setattr(app_module, "get_markup", test_markup)
        monkeypatch.setattr(pricing_service, "get_markup", test_markup)
        monkeypatch.setattr(chat_agent, "get_groq_client", lambda: None)

        sent = []
        monkeypatch.setattr(app_module, "send_whatsapp_message", lambda recipient, text: sent.append((recipient, text)) or True)

        chat_agent.handle_chat_message(app_module.app, app_module.db, user, "MTN 1GB DATA SHARE (7 DAYS) 08000000001", "123456", user.phone)

        assert sent and "Successfully purchased data" in sent[-1][1]


def test_whatsapp_link_token_merges_conflicting_whatsapp_account():
    import app as app_module

    with app_module.app.app_context():
        app_module.db.session.query(app_module.User).delete()

        website_user = app_module.User(
            whatsapp_id="web_123",
            phone="2348000000001",
            email="user@example.com",
            name="Website User",
            wallet_balance=Decimal("250.00"),
        )
        bot_user = app_module.User(
            whatsapp_id="2348000000002",
            phone="2348000000002",
            name="Bot User",
            wallet_balance=Decimal("75.00"),
        )
        app_module.db.session.add_all([website_user, bot_user])
        app_module.db.session.commit()

        token = app_module.generate_whatsapp_link_token(website_user)
        assert token
        assert app_module.claim_whatsapp_link_token("2348000000002", token) is True

        remaining_users = app_module.User.query.filter_by(whatsapp_id="2348000000002").all()
        assert len(remaining_users) == 1
        merged_user = remaining_users[0]
        assert merged_user.wallet_balance >= Decimal("325.00")
        assert merged_user.phone == "2348000000001" or merged_user.phone == "2348000000002"


def test_whatsapp_link_token_links_different_number_to_website_account():
    import app as app_module

    with app_module.app.app_context():
        app_module.db.session.query(app_module.User).delete()

        website_user = app_module.User(
            whatsapp_id="web_123",
            phone="2348000000001",
            email="user@example.com",
            name="Website User",
            wallet_balance=Decimal("250.00"),
        )
        app_module.db.session.add(website_user)
        app_module.db.session.commit()

        token = app_module.generate_whatsapp_link_token(website_user)
        assert token
        assert app_module.claim_whatsapp_link_token("2348000000002", token) is True

        refreshed = app_module.db.session.get(app_module.User, website_user.id)
        assert refreshed.whatsapp_id == "2348000000002"
        assert refreshed.phone == "2348000000001"


def test_send_whatsapp_message_uses_meta_api(monkeypatch):
    import app

    captured = {}

    class FakeResponse:
        ok = True
        status_code = 200
        text = '{"success": true}'

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setenv("META_API_TOKEN", "meta-token")
    monkeypatch.setenv("META_PHONE_NUMBER_ID", "1234567890")
    monkeypatch.setattr(app.requests, "post", fake_post)

    result = app.send_whatsapp_message("08012345678", "Hello from Meta")

    assert result is True
    assert captured["url"].endswith("/1234567890/messages")
    assert captured["headers"]["Authorization"] == "Bearer meta-token"
    assert captured["json"]["to"] == "+2348012345678"
    assert captured["json"]["type"] == "text"
    assert captured["json"]["text"]["body"] == "Hello from Meta"


def test_send_whatsapp_interactive_url_preserves_e164_recipient(monkeypatch):
    import app

    captured = {}

    class FakeResponse:
        ok = True
        status_code = 200
        text = "{}"

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["json"] = json
        return FakeResponse()

    monkeypatch.setenv("META_API_TOKEN", "meta-token")
    monkeypatch.setenv("META_PHONE_NUMBER_ID", "1234567890")
    monkeypatch.setattr(app.requests, "post", fake_post)

    result = app.send_whatsapp_interactive_url(
        "2348012345678@s.whatsapp.net",
        "Open the support form.",
        "Open Support Form",
        "https://wajvtu.com.ng/support/form",
    )

    assert result is True
    assert captured["json"]["to"] == "+2348012345678"


def test_admin_dashboard_shows_timestamps(client):
    import app as app_module

    app_module.ADMIN_USERNAME = "admin"
    app_module.ADMIN_PASSWORD = "secret"

    created_at = datetime(2025, 1, 15, 12, 30, 0, tzinfo=timezone.utc)
    with app_module.app.app_context():
        app_module.db.session.query(app_module.Transaction).delete()
        app_module.db.session.query(app_module.User).delete()

        app_module.ADMIN_EMAIL = "admin@example.com"
        user = app_module.User(
            whatsapp_id="user-100",
            phone="2348000000000",
            name="Demo User",
            wallet_balance=Decimal("200.00"),
            current_state="IDLE",
            created_at=created_at,
            updated_at=created_at,
            email="admin@example.com"
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()

        tx = app_module.Transaction(
            user_id=user.id,
            reference="TX-1001",
            amount=Decimal("50.00"),
            type="AIRTIME",
            recipient="2348000000000",
            status="SUCCESS",
            description="Recharge",
            created_at=created_at,
        )
        app_module.db.session.add(tx)
        app_module.db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id

    dashboard_response = client.get(
        "/admin/dashboard",
    )
    users_response = client.get(
        "/admin/users",
    )

    assert dashboard_response.status_code == 200
    assert b"Timestamp" in dashboard_response.data
    assert b"2025-01-15" in dashboard_response.data

    assert users_response.status_code == 200
    assert b"Joined" in users_response.data


def test_flutterwave_checkout_creates_pending_wallet_deposit(client, monkeypatch):
    import app as app_module
    import wallet_service

    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_SECRET_KEY", "flw-test-secret")
    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_CALLBACK_URL", "https://wajvtu.test/payments/flutterwave/callback")
    captured = {}
    class FakeResponse:
        status_code = 200
        def json(self):
            return {"status": "success", "data": {"link": "https://checkout.flutterwave.com/test-link"}}
    def fake_post(url, json, headers, timeout):
        captured.update({"url": url, "payload": json, "headers": headers, "timeout": timeout})
        return FakeResponse()
    monkeypatch.setattr(wallet_service.requests, "post", fake_post)

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000101", phone="2348000000101",
            email="checkout@example.com", name="Checkout Test",
            wallet_balance=Decimal("50.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        result = wallet_service.generate_payment_link(
            user.email, Decimal("200.00"), user.phone,
            pass_fee_to_user=True, payment_source="website",
        )
        assert result["status"] == "SUCCESS"
        assert result["payment_url"] == "https://checkout.flutterwave.com/test-link"
        tx = app_module.Transaction.query.filter_by(reference=result["reference"]).one()
        assert tx.status == "PENDING"
        assert tx.amount == Decimal("200.00")
        assert tx.meta_data["payment_provider"] == "flutterwave"
        assert captured["url"] == "https://api.flutterwave.com/v3/payments"
        assert captured["payload"]["currency"] == "NGN"
        assert captured["payload"]["redirect_url"].endswith("/payments/flutterwave/callback")
        assert captured["payload"]["tx_ref"] == result["reference"]
        assert captured["headers"]["Authorization"] == "Bearer flw-test-secret"


def test_flutterwave_webhook_rejects_amount_mismatch_without_credit(client, monkeypatch):
    import app as app_module

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123459, "tx_ref": reference, "status": "successful",
            "currency": "NGN", "amount": 999.00,
        },
    )
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000102", phone="2348000000102",
            wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        app_module.db.session.add(app_module.Transaction(
            user_id=user.id, reference="WAJ_FLW_MISMATCH_1001",
            amount=Decimal("200.00"), type="DEPOSIT", recipient=user.phone,
            status="PENDING", description="Flutterwave wallet funding",
            meta_data={"payment_provider": "flutterwave", "flutterwave": {
                "payment_source": "whatsapp", "gross_amount": "205.13",
                "net_credit_amount": "200.00", "fee_amount": "5.13", "currency": "NGN"
            }},
        ))
        app_module.db.session.commit()
        user_id = user.id

    response = client.post(
        "/payments/flutterwave/webhook",
        json={"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_MISMATCH_1001"}},
        headers={"verif-hash": "test-webhook-hash"},
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "rejected"
    assert "amount does not match" in response.get_json()["reason"]
    with app_module.app.app_context():
        user = app_module.db.session.get(app_module.User, user_id)
        tx = app_module.Transaction.query.filter_by(reference="WAJ_FLW_MISMATCH_1001").one()
        assert user.wallet_balance == Decimal("0.00")
        assert tx.status == "PENDING"



def test_flutterwave_webhook_does_not_revive_failed_deposit(client, monkeypatch):
    import app as app_module

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123461, "tx_ref": reference, "status": "successful",
            "currency": "NGN", "amount": 205.13,
        },
    )
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000199", phone="2348000000199",
            wallet_balance=Decimal("10.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        user_id = user.id
        app_module.db.session.add(app_module.Transaction(
            user_id=user.id, reference="WAJ_FLW_FAILED_1001",
            amount=Decimal("200.00"), type="DEPOSIT", recipient=user.phone,
            status="FAILED", description="Flutterwave checkout initialization failed",
            meta_data={"payment_provider": "flutterwave", "flutterwave": {
                "payment_source": "website", "gross_amount": "205.13",
                "net_credit_amount": "200.00", "fee_amount": "5.13", "currency": "NGN"
            }},
        ))
        app_module.db.session.commit()

    response = client.post(
        "/payments/flutterwave/webhook",
        json={"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_FAILED_1001"}},
        headers={"verif-hash": "test-webhook-hash"},
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "rejected"
    assert "eligible pending deposit" in response.get_json()["reason"]
    with app_module.app.app_context():
        user = app_module.db.session.get(app_module.User, user_id)
        tx = app_module.Transaction.query.filter_by(reference="WAJ_FLW_FAILED_1001").one()
        assert user.wallet_balance == Decimal("10.00")
        assert tx.status == "FAILED"
        assert tx.meta_data.get("credited") is not True

def test_flutterwave_webhook_verifies_and_credits_wallet_once(client, monkeypatch):
    import app as app_module
    import json

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123456,
            "tx_ref": reference,
            "status": "successful",
            "currency": "NGN",
            "amount": 205.13,
        },
    )
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000000",
            phone="2348000000000",
            name="Demo Wallet User",
            wallet_balance=Decimal("0.00"),
            email="demo@example.com",
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        tx = app_module.Transaction(
            user_id=user.id,
            reference="WAJ_FLW_TEST_1001",
            amount=Decimal("200.00"),
            type="DEPOSIT",
            recipient=user.phone,
            status="PENDING",
            description="Flutterwave wallet funding",
            meta_data={
                "payment_provider": "flutterwave",
                "flutterwave": {
                    "payment_source": "whatsapp",
                    "gross_amount": "205.13",
                    "net_credit_amount": "200.00",
                    "fee_amount": "5.13",
                    "currency": "NGN",
                },
            },
        )
        app_module.db.session.add(tx)
        app_module.db.session.commit()
        user_id = user.id

    body = json.dumps({"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_TEST_1001"}})
    headers = {"Content-Type": "application/json", "verif-hash": "test-webhook-hash"}
    first = client.post("/payments/flutterwave/webhook", data=body, headers=headers)
    second = client.post("/payments/flutterwave/webhook", data=body, headers=headers)

    assert first.status_code == 200
    assert first.get_json()["credited_amount"] == "200.00"
    assert second.status_code == 200
    assert second.get_json()["duplicate"] is True
    with app_module.app.app_context():
        refreshed = app_module.db.session.get(app_module.User, user_id)
        assert refreshed.wallet_balance == Decimal("200.00")
        tx = app_module.Transaction.query.filter_by(reference="WAJ_FLW_TEST_1001").first()
        assert tx.status == "SUCCESS"
        assert tx.meta_data["credited"] is True


def test_flutterwave_credit_survives_notification_failure(client, monkeypatch):
    import app as app_module
    import json
    import services.user_notification_service as notification_service

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123460,
            "tx_ref": reference,
            "status": "successful",
            "currency": "NGN",
            "amount": 102.04,
        },
    )
    monkeypatch.setattr(
        notification_service,
        "create_user_notification",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("notification store unavailable")),
    )
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000098",
            phone="2348000000098",
            name="Notification Failure User",
            wallet_balance=Decimal("0.00"),
            email="notify-failure@example.com",
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        user_id = user.id
        tx = app_module.Transaction(
            user_id=user.id,
            reference="WAJ_FLW_NOTIFY_FAIL_1001",
            amount=Decimal("100.00"),
            type="DEPOSIT",
            recipient=user.phone,
            status="PENDING",
            description="Flutterwave wallet funding",
            meta_data={
                "payment_provider": "flutterwave",
                "flutterwave": {
                    "payment_source": "whatsapp",
                    "gross_amount": "102.04",
                    "net_credit_amount": "100.00",
                    "fee_amount": "2.04",
                    "currency": "NGN",
                },
            },
        )
        app_module.db.session.add(tx)
        app_module.db.session.commit()

    response = client.post(
        "/payments/flutterwave/webhook",
        data=json.dumps({"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_NOTIFY_FAIL_1001"}}),
        headers={"Content-Type": "application/json", "verif-hash": "test-webhook-hash"},
    )

    assert response.status_code == 200
    assert response.get_json()["credited_amount"] == "100.00"
    with app_module.app.app_context():
        refreshed = app_module.db.session.get(app_module.User, user_id)
        tx = app_module.Transaction.query.filter_by(reference="WAJ_FLW_NOTIFY_FAIL_1001").one()
        assert refreshed.wallet_balance == Decimal("100.00")
        assert tx.status == "SUCCESS"
        assert tx.meta_data["credited"] is True


def test_flutterwave_webhook_acknowledges_unknown_verified_reference(client, monkeypatch):
    import app as app_module

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123462, "tx_ref": reference, "status": "successful",
            "currency": "NGN", "amount": 205.13,
        },
    )
    response = client.post(
        "/payments/flutterwave/webhook",
        json={"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_UNKNOWN_1001"}},
        headers={"verif-hash": "test-webhook-hash"},
    )
    assert response.status_code == 200
    assert response.get_json()["status"] == "rejected"
    assert response.get_json()["reason"] == "Unknown payment reference"


def test_flutterwave_webhook_returns_retryable_status_when_provider_verification_fails(client, monkeypatch):
    import app as app_module

    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "test-webhook-hash")
    monkeypatch.setattr(app_module, "verify_flutterwave_transaction", lambda reference: None)
    response = client.post(
        "/payments/flutterwave/webhook",
        json={"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_RETRY_1001"}},
        headers={"verif-hash": "test-webhook-hash"},
    )
    assert response.status_code == 503
    assert response.get_json()["status"] == "pending"


def test_flutterwave_webhook_rejects_invalid_signature(client, monkeypatch):
    import app as app_module
    monkeypatch.setenv("FLW_WEBHOOK_SECRET_HASH", "expected-hash")
    response = client.post(
        "/payments/flutterwave/webhook",
        json={"event": "charge.completed", "data": {"tx_ref": "WAJ_FLW_INVALID"}},
        headers={"verif-hash": "wrong-hash"},
    )
    assert response.status_code == 401


def test_flutterwave_success_callback_redirects_to_whatsapp(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123457, "tx_ref": reference, "status": "successful",
            "currency": "NGN", "amount": 205.13,
        },
    )
    monkeypatch.setattr(app_module, "send_whatsapp_message", lambda *args: True)
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000001",
            phone="2348000000001",
            name="Demo Wallet User",
            wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        app_module.db.session.add(app_module.Transaction(
            user_id=user.id, reference="WAJ_FLW_REDIRECT_1001",
            amount=Decimal("200.00"), type="DEPOSIT", recipient=user.phone,
            status="PENDING", description="Flutterwave wallet funding",
            meta_data={"payment_provider": "flutterwave", "flutterwave": {
                "payment_source": "whatsapp", "gross_amount": "205.13",
                "net_credit_amount": "200.00", "fee_amount": "5.13", "currency": "NGN"
            }},
        ))
        app_module.db.session.commit()
    response = client.get("/payments/flutterwave/callback?tx_ref=WAJ_FLW_REDIRECT_1001")
    assert response.status_code == 302
    assert "wa.me" in response.headers["Location"]


def test_flutterwave_success_callback_redirects_website_payment_to_dashboard(client, monkeypatch):
    import app as app_module
    monkeypatch.setattr(
        app_module,
        "verify_flutterwave_transaction",
        lambda reference: {
            "id": 123458, "tx_ref": reference, "status": "successful",
            "currency": "NGN", "amount": 205.13,
        },
    )
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="2348000000002", phone="2348000000002",
            name="Website Wallet User", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.flush()
        app_module.db.session.add(app_module.Transaction(
            user_id=user.id, reference="WAJ_FLW_WEBSITE_1001",
            amount=Decimal("200.00"), type="DEPOSIT", recipient=user.phone,
            status="PENDING", description="Flutterwave wallet funding",
            meta_data={"payment_provider": "flutterwave", "flutterwave": {
                "payment_source": "website", "gross_amount": "205.13",
                "net_credit_amount": "200.00", "fee_amount": "5.13", "currency": "NGN"
            }},
        ))
        app_module.db.session.commit()
        user_id = user.id
    with client.session_transaction() as session:
        session["user_id"] = user_id
    response = client.get("/payments/flutterwave/callback?tx_ref=WAJ_FLW_WEBSITE_1001")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/dashboard")


def test_dynamic_flutterwave_fee_tiers_are_admin_editable(client):
    import app as app_module
    from wallet_service import calculate_payment_gross

    app_module.ADMIN_USERNAME = "admin"
    app_module.ADMIN_PASSWORD = "secret"
    with app_module.app.app_context():
        app_module.ADMIN_EMAIL = f"admin-{uuid.uuid4().hex[:10]}@example.com"
        user = app_module.User(
            whatsapp_id=f"admin-{uuid.uuid4().hex[:10]}", phone="2348000000002",
            name="Admin User", email=app_module.ADMIN_EMAIL
        )
        app_module.db.session.add(user)
        app_module.db.session.query(app_module.PaymentFeeTier).delete()
        app_module.db.session.add_all([
            app_module.PaymentFeeTier(label="BELOW_1000", min_amount=Decimal("0.00"), max_amount=Decimal("999.99"), fee_percentage=Decimal("2.50")),
            app_module.PaymentFeeTier(label="1000_TO_20000", min_amount=Decimal("1000.00"), max_amount=Decimal("19999.99"), fee_percentage=Decimal("1.50")),
            app_module.PaymentFeeTier(label="ABOVE_20000", min_amount=Decimal("20000.00"), max_amount=None, fee_percentage=Decimal("1.00")),
        ])
        app_module.db.session.commit()
        user_id = user.id

    assert calculate_payment_gross(Decimal("500.00")) == Decimal("512.82")
    assert calculate_payment_gross(Decimal("5000.00")) == Decimal("5076.14")
    assert calculate_payment_gross(Decimal("25000.00")) == Decimal("25252.53")
    with client.session_transaction() as session:
        session["user_id"] = user_id
    response = client.get("/admin/settings")
    assert response.status_code == 200
    assert b"Flutterwave Fee Tiers" in response.data
    assert b"Below 1000" in response.data
    assert b"More than 20,000" in response.data


def test_education_packages_include_neco_when_swiftbills_has_it(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "CLUBKONNECT_USERID", "test-user")
    monkeypatch.setattr(provider, "CLUBKONNECT_APIKEY", "test-key")
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: [
            {"id": "1", "name": "WAEC", "price": "3500"},
            {"id": "2", "name": "NECO", "price": "2250"},
            {"id": "3", "name": "NABTEB", "price": "1000"},
        ],
    )

    packages = provider.fetch_education_packages()

    assert [package["name"] for package in packages] == ["WAEC", "NECO", "NABTEB"]


def test_airtime_prefers_clubkonnect_then_swiftbills_fallback(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "CLUBKONNECT_USERID", "club-user")
    monkeypatch.setattr(provider, "CLUBKONNECT_APIKEY", "club-key")
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    calls = []

    def fake_provider_request(endpoint, params):
        calls.append("clubkonnect")
        return {"status": "FAILED", "msg": "Airtime order failed"}

    def fake_swift_request(endpoint, method="GET", payload=None):
        calls.append("swiftbills")
        if method == "GET":
            if endpoint.startswith("get-networks"):
                return [{"id": 1, "network": "MTN"}]
            return []
        return {"status": "success", "message": "Airtime successful"}

    monkeypatch.setattr(provider, "_provider_request", fake_provider_request)
    monkeypatch.setattr(provider, "_swiftbills_request", fake_swift_request)

    result = provider.process_airtime_purchase("08012345678", "MTN", 1000)

    assert result["status"] == "SUCCESS"
    assert result["provider"] == "swiftbills"
    assert calls == ["clubkonnect", "swiftbills", "swiftbills"]


def test_non_recharge_card_services_ignore_clubkonnect(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "CLUBKONNECT_USERID", "club-user")
    monkeypatch.setattr(provider, "CLUBKONNECT_APIKEY", "club-key")
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    calls = []

    def fake_provider_request(endpoint, params):
        calls.append("clubkonnect")
        return {"status": "SUCCESS", "requestid": "CK-123", "msg": "OK"}

    def fake_swift_request(endpoint, method="GET", payload=None):
        calls.append("swiftbills")
        if method == "GET":
            if endpoint.startswith("get-networks"):
                return [{"id": 1, "network": "MTN"}]
            return [{"plan_id": 101, "day": "30", "type": "SME", "network": "MTN", "datasize": "1GB", "price": 450}]
        return {"status": "success", "message": "Data Purchase Successful."}

    monkeypatch.setattr(provider, "_provider_request", fake_provider_request)
    monkeypatch.setattr(provider, "_swiftbills_request", fake_swift_request)

    plans = provider.fetch_data_variations("MTN")
    assert len(plans) == 1
    assert plans[0]["variation_code"] == "swiftbills:1:101"

    result = provider.process_data_purchase("08012345678", "MTN", plans[0]["variation_code"], 450)

    assert result["status"] == "SUCCESS"
    assert result["provider"] == "swiftbills"
    assert "clubkonnect" not in calls
    assert calls.count("swiftbills") == 3


def test_data_comparison_keeps_lowest_swiftbills_plan_and_purchases_with_swiftbills(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "CLUBKONNECT_USERID", "club-user")
    monkeypatch.setattr(provider, "CLUBKONNECT_APIKEY", "club-key")
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    monkeypatch.setattr(
        provider,
        "_fetch_clubkonnect_data_variations",
        lambda network: [{
            "name": "MTN 1GB SME (30 Days)",
            "variation_code": "club-plan-1",
            "variation_amount": 500,
        }],
    )
    captured = {}

    def fake_swift_request(endpoint, method="GET", payload=None):
        captured["endpoint"] = endpoint
        captured["method"] = method
        captured["payload"] = payload
        if method == "GET":
            if endpoint.startswith("get-networks"):
                return [{"id": 1, "network": "MTN"}]
            return [{"plan_id": 101, "day": "30", "type": "SME", "network": "MTN", "datasize": "1GB", "price": 450}]
        return {"status": "success", "message": "Data Purchase Successful."}

    monkeypatch.setattr(provider, "_swiftbills_request", fake_swift_request)

    plans = provider.fetch_data_variations("MTN")
    assert len(plans) == 1
    assert plans[0]["variation_code"] == "swiftbills:1:101"
    assert plans[0]["variation_amount"] == 450

    result = provider.process_data_purchase("08012345678", "MTN", plans[0]["variation_code"], 450)

    assert result["status"] == "SUCCESS"
    assert captured["endpoint"] == "data"
    assert captured["method"] == "POST"
    assert captured["payload"] == {
        "phone": "08012345678",
        "plan": 101,
        "request-id": result["reference"],
        "bypass": False,
    }


def test_swiftbills_ported_data_purchase_sends_ported_number_without_bypass(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    monkeypatch.setattr(provider, "generate_ref", lambda prefix: "expected-ref")
    captured = {}

    def fake_swift_request(endpoint, method="GET", payload=None):
        captured["payload"] = payload
        return {"status": "success", "message": "Data Purchase Successful."}

    monkeypatch.setattr(provider, "_swiftbills_request", fake_swift_request)

    result = provider.process_data_purchase(
        "08012345678", "MTN", "swiftbills:1:101", 450,
        ported_number="08087654321",
    )

    assert result["status"] == "SUCCESS"
    assert captured["payload"] == {
        "phone": "08012345678",
        "plan": 101,
        "request-id": "expected-ref",
        "Ported_number": "08087654321",
    }


def test_swiftbills_data_purchase_http_400_does_not_retry(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    payloads = []

    def fake_swift_request(endpoint, method="GET", payload=None):
        payloads.append(payload)
        response = requests.Response()
        response.status_code = 400
        response._content = b'{"message":"The bypass field is required."}'
        raise requests.HTTPError("400 Client Error", response=response)

    monkeypatch.setattr(provider, "_swiftbills_request", fake_swift_request)

    result = provider.process_data_purchase("08012345678", "MTN", "swiftbills:1:101", 450)

    assert result["status"] == "FAILED"
    assert result["reason"] == "The bypass field is required."
    assert len(payloads) == 1
    assert payloads[0]["bypass"] is False


def test_swiftbills_exam_catalog_includes_neco_and_other_exam_pins(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "CLUBKONNECT_USERID", "")
    monkeypatch.setattr(provider, "CLUBKONNECT_APIKEY", "")
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "swift-key")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: [
            {"id": "1", "name": "WAEC", "price": "3500"},
            {"id": "2", "name": "NECO", "price": "2250"},
            {"id": "3", "name": "NABTEB", "price": "1000"},
        ],
    )

    packages = provider.fetch_education_packages()

    assert [package["name"] for package in packages] == ["WAEC", "NECO", "NABTEB"]


def test_submit_support_ticket_tool_escalates_and_alerts_admin(monkeypatch):
    import app as app_module
    import chat_agent

    sent_alerts = []
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda phone, message: sent_alerts.append((phone, message)),
    )
    monkeypatch.setenv("ADMIN_PHONE", "2348100000099")

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            name="Test Customer",
            wallet_balance=Decimal("500.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        result = chat_agent.execute_tool(
            app_module.app,
            app_module.db,
            user,
            user.phone,
            "submit_support_ticket",
            {
                "reference": "REF_DATA_12345",
                "service": "MTN 1GB",
                "recipient": "08012345678",
                "issue": "Debited but data bundle was not credited after 15 minutes",
            },
        )

        assert result["status"] == "success"
        assert "submitted successfully" in result["message"]
        assert user.is_escalated is True
        assert len(sent_alerts) == 1
        assert sent_alerts[0][0] == "2348100000099"
        assert "REF_DATA_12345" in sent_alerts[0][1]
        assert "MTN 1GB" in sent_alerts[0][1]


def test_support_page_contains_no_direct_call_and_links_to_support_form():
    import app as app_module

    client = app_module.app.test_client()
    response = client.get("/support")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    # Ensure no direct call option anywhere
    assert "tel:" not in html
    assert "Call Customer Care" not in html
    assert "Telephone Desk" not in html

    # Ensure Email Support card is removed
    assert "Email Support" not in html
    assert "Official Inbox" not in html
    assert "mailto:" not in html
    assert "Open Support Form" in html
    assert 'href="/support/form' in html


def test_support_form_popup_page_renders_and_submits(monkeypatch):
    import app as app_module

    sent_alerts = []
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda phone, message: sent_alerts.append((phone, message)),
    )
    monkeypatch.setenv("ADMIN_PHONE", "2348100000099")

    client = app_module.app.test_client()

    # GET /support/form
    res_get = client.get("/support/form?phone=08012345678&ref=REF_DATA_777")
    assert res_get.status_code == 200
    html_get = res_get.get_data(as_text=True)
    assert "Official Support &amp; Dispute Form" in html_get or "Official Support & Dispute Form" in html_get
    assert "08012345678" in html_get
    assert "REF_DATA_777" in html_get

    # POST /support/form (AJAX JSON)
    payload = {
        "phone": "08012345678",
        "ref": "REF_DATA_777",
        "service_type": "DATA",
        "recipient": "08012345678",
        "category": "Debited but value not delivered",
        "description": "Paid ₦410 for 1GB, bank debited but data not received",
    }
    res_post = client.post("/support/form", json=payload)
    assert res_post.status_code == 200
    data = res_post.get_json()
    assert data["status"] == "success"
    assert "ticket_code" in data
    assert len(sent_alerts) == 2  # Admin alert + User confirmation
    assert any("2348100000099" in alert[0] for alert in sent_alerts)
    assert any("08012345678" in alert[0] for alert in sent_alerts)


def test_chat_support_form_request_opens_web_form(monkeypatch, client):
    import app as app_module
    import chat_agent

    sent_forms = []
    monkeypatch.setenv("APP_BASE_URL", "https://wajvtu.test")
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_interactive_url",
        lambda recipient, body_text, button_title, url, header_text="WAJ VTU Support": sent_forms.append((recipient, body_text, button_title, url, header_text)),
    )

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("100.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        chat_agent.handle_chat_message(
            app_module.app,
            app_module.db,
            user,
            "I want to fill the support form",
            user.phone,
            user.phone,
        )

        assert len(sent_forms) == 1
        recipient, body_text, button_title, url, header_text = sent_forms[0]
        assert user.phone in recipient
        assert "Open the official support form" in body_text
        assert button_title == "Open Support Form"
        assert url == f"https://wajvtu.test/support/form?phone={user.phone}"
        assert header_text == "WAJ VTU Support Desk"


def test_mobile_bottom_navigation_and_more_sheet_structure(client):
    import app as app_module

    test_key = uuid.uuid4().hex
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"nav_{test_key}",
            phone="2349038014978",
            name="Olanrewaju Al-ameen",
            wallet_balance=Decimal("27.63"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id

    with client.session_transaction() as session:
        session["user_id"] = user_id

    response = client.get("/dashboard")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    # 1. No hamburger drawer or toggle icon
    assert "site-mobile-drawer" not in html
    assert "hamburger-bar" not in html

    # 2. Bottom nav has the 5 items: Dashboard, Services, Fund, Activity, More
    assert "mobile-bottom-nav" in html
    assert "Dashboard" in html
    assert "Services" in html
    assert "Fund" in html
    assert "Activity" in html
    assert "More" in html

    # 3. More bottom sheet exists with user profile header & sections
    assert "site-more-sheet" in html
    assert "Olanrewaju Al-ameen" in html
    assert "2349038014978" in html
    assert "₦27.63" in html
    assert "ACCOUNT" in html
    assert "SERVICES" in html
    assert "ENGAGEMENT" in html
    assert "SUPPORT" in html
    assert "Airtime Recharge" in html
    assert "Data Bundles" in html
    assert "Cable TV" in html
    assert "Electricity" in html
    assert "Exam PINs" in html
    assert "Refer &amp; Earn" in html
    assert "Support Desk" in html
    assert "Log out" in html


def test_admin_support_desk_ticket_management_reply_and_resolve(monkeypatch, client):
    import app as app_module
    from models import SupportTicket

    sent_messages = []
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda phone, message: sent_messages.append((phone, message)),
    )

    test_uid = uuid.uuid4().hex[:8]
    cust_phone = f"23481{test_uid}"

    with app_module.app.app_context():
        # Create admin user
        admin_email = app_module.ADMIN_EMAIL or "admin@wajvtu.com"
        app_module.ADMIN_EMAIL = admin_email
        admin_user = app_module.User.query.filter_by(email=admin_email).first()
        if not admin_user:
            admin_user = app_module.User(
                whatsapp_id=f"adm_{test_uid}",
                phone=f"234800000{test_uid[:4]}",
                email=admin_email,
                name="Head Admin",
                wallet_balance=Decimal("5000.00"),
            )
            app_module.db.session.add(admin_user)
            app_module.db.session.commit()

        # Create customer user
        customer_user = app_module.User(
            whatsapp_id=f"cust_{test_uid}",
            phone=cust_phone,
            name="Test Customer",
            wallet_balance=Decimal("250.00"),
            is_escalated=True,
        )
        app_module.db.session.add(customer_user)
        app_module.db.session.commit()

        # Create SupportTicket
        tkt = SupportTicket(
            ticket_code=f"TKT-DATA-{test_uid[:4]}",
            user_id=customer_user.id,
            customer_phone=cust_phone,
            reference=f"REF_AIRTIME_{test_uid}",
            service_type="DATA",
            recipient=cust_phone,
            category="Debited but value not delivered",
            description="Paid for 1GB SME data, money deducted but value not received.",
            status="OPEN",
        )
        app_module.db.session.add(tkt)
        app_module.db.session.commit()
        ticket_code = tkt.ticket_code
        admin_id = admin_user.id
        cust_id = customer_user.id

    csrf_token = "valid_test_admin_csrf_token"
    with client.session_transaction() as sess:
        sess["user_id"] = admin_id
        sess["admin_csrf_token"] = csrf_token
        sess["username"] = "Admin"

    # Step 1: Admin visits /admin/support
    res = client.get("/admin/support")
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert ticket_code in html
    assert cust_phone in html
    assert "Official WhatsApp Support Desk Relay" in html
    assert "Paid for 1GB SME data" in html
    assert f"/admin/support/reply/{ticket_code}" in html
    assert f"/admin/support/resolve/{ticket_code}" in html

    # Step 2: Admin replies via POST /admin/support/reply/<ticket_code>
    sent_messages.clear()
    reply_payload = {
        "csrf_token": csrf_token,
        "reply_text": "We have checked with MTN and your bundle was re-delivered. Please confirm receipt.",
    }
    res_reply = client.post(f"/admin/support/reply/{ticket_code}", data=reply_payload, follow_redirects=True)
    assert res_reply.status_code == 200

    # WhatsApp message sent to customer
    assert len(sent_messages) == 1
    recip, msg_body = sent_messages[0]
    assert cust_phone in recip
    assert "We have checked with MTN" in msg_body
    assert "WAJ VTU staff will NEVER ask for your Transaction PIN" in msg_body

    # SupportTicket updated in DB
    with app_module.app.app_context():
        tkt_updated = SupportTicket.query.filter_by(ticket_code=ticket_code).first()
        assert tkt_updated.status == "IN_PROGRESS"
        assert "We have checked with MTN" in tkt_updated.admin_notes

    # Step 3: Admin resolves ticket via POST /admin/support/resolve/<ticket_code>
    sent_messages.clear()
    resolve_payload = {
        "csrf_token": csrf_token,
    }
    res_resolve = client.post(f"/admin/support/resolve/{ticket_code}", data=resolve_payload, follow_redirects=True)
    assert res_resolve.status_code == 200

    # WhatsApp message sent confirming resolution
    assert len(sent_messages) == 1
    recip, msg_body = sent_messages[0]
    assert cust_phone in recip
    assert "Issue Resolved" in msg_body
    assert "automated WhatsApp assistant is now fully active" in msg_body

    # Database records updated: ticket is RESOLVED, customer un-escalated
    with app_module.app.app_context():
        tkt_resolved = SupportTicket.query.filter_by(ticket_code=ticket_code).first()
        assert tkt_resolved.status == "RESOLVED"
        assert tkt_resolved.resolved_at is not None

        cust_updated = app_module.db.session.get(app_module.User, cust_id)
        assert cust_updated.is_escalated is False


def test_chat_agent_admin_whatsapp_reply_and_resolve_commands(monkeypatch):
    import app as app_module
    import chat_agent
    from models import SupportTicket

    sent_messages = []
    monkeypatch.setattr(
        app_module,
        "send_whatsapp_message",
        lambda phone, message: sent_messages.append((phone, message)),
    )
    admin_phone = "2348009998877"
    monkeypatch.setenv("ADMIN_PHONE", admin_phone)

    test_uid = uuid.uuid4().hex[:8]
    cust_phone = f"2348123{test_uid[:5]}"

    with app_module.app.app_context():
        customer_user = app_module.User(
            whatsapp_id=f"cust_wa_{test_uid}",
            phone=cust_phone,
            name="Dispute Customer",
            wallet_balance=Decimal("500.00"),
            is_escalated=True,
        )
        app_module.db.session.add(customer_user)
        app_module.db.session.commit()

        tkt = SupportTicket(
            ticket_code=f"TKT-SYNC-{test_uid[:4]}",
            user_id=customer_user.id,
            customer_phone=cust_phone,
            reference=f"REF_SYNC_{test_uid}",
            service_type="AIRTIME",
            recipient=cust_phone,
            category="Failed recharge",
            description="Airtime did not deliver.",
            status="OPEN",
        )
        app_module.db.session.add(tkt)
        app_module.db.session.commit()

        # Admin sends /reply <phone> <message> from admin WhatsApp
        sent_messages.clear()
        chat_agent.handle_chat_message(
            app_module.app,
            app_module.db,
            customer_user,
            f"/reply {cust_phone} Your airtime has been re-credited to your phone.",
            admin_phone,
            admin_phone,
        )

        assert any(cust_phone in m[0] and "Your airtime has been re-credited" in m[1] for m in sent_messages)
        assert any("WAJ VTU staff will NEVER ask for your Transaction PIN" in m[1] for m in sent_messages)

        # Check DB ticket updated to IN_PROGRESS
        tkt_check = SupportTicket.query.filter_by(ticket_code=tkt.ticket_code).first()
        assert tkt_check.status == "IN_PROGRESS"
        assert "Your airtime has been re-credited" in tkt_check.admin_notes

        # Admin sends /resolve <phone> from admin WhatsApp
        sent_messages.clear()
        chat_agent.handle_chat_message(
            app_module.app,
            app_module.db,
            customer_user,
            f"/resolve {cust_phone}",
            admin_phone,
            admin_phone,
        )

        assert any(cust_phone in m[0] and "has been resolved. AI support has resumed" in m[1] for m in sent_messages)
        app_module.db.session.refresh(customer_user)
        assert customer_user.is_escalated is False

        tkt_check_resolved = SupportTicket.query.filter_by(ticket_code=tkt.ticket_code).first()
        assert tkt_check_resolved.status == "RESOLVED"
        assert tkt_check_resolved.resolved_at is not None


def test_direct_electricity_payment_sends_token_to_whatsapp(monkeypatch):
    import app as app_module
    import chat_agent
    import provider

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(
            provider,
            "process_electricity_payment",
            lambda *args: {
                "status": "SUCCESS",
                "reference": "ELEC-DIRECT-TOKEN",
                "token": "1234-5678-9012",
            },
        )
        monkeypatch.setattr(app_module, "get_markup", lambda *args: Decimal("0.00"))

        tool_call = SimpleNamespace(
            id="electricity-call",
            function=SimpleNamespace(
                name="pay_electricity",
                arguments=json.dumps({
                    "disco": "IBEDC",
                    "meter_number": "12345678901",
                    "meter_type": "PREPAID",
                    "amount": 500,
                    "confirm": True,
                }),
            ),
        )
        message = SimpleNamespace(
            tool_calls=[tool_call],
            model_dump=lambda **kwargs: {"role": "assistant", "tool_calls": []},
        )
        groq_client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=lambda **kwargs: SimpleNamespace(
                        choices=[SimpleNamespace(message=message)]
                    )
                )
            )
        )
        monkeypatch.setattr(chat_agent, "get_groq_client", lambda: groq_client)

        sent = []
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda recipient, text: sent.append((recipient, text)) or True,
        )

        chat_agent.handle_chat_message(
            app_module.app, app_module.db, user, "Pay electricity", "123456", user.phone
        )

        assert any("Token: 1234-5678-9012" in text for _, text in sent)


def test_pending_electricity_confirmation_sends_token_to_whatsapp(monkeypatch):
    import app as app_module
    import chat_agent
    import provider

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=f"234{uuid.uuid4().hex[:10]}",
            phone=f"234{uuid.uuid4().hex[:10]}",
            wallet_balance=Decimal("1000.00"),
            state_data={
                "pending_confirmation": {
                    "tool_name": "pay_electricity",
                    "kwargs": {
                        "disco": "IBEDC",
                        "meter_number": "12345678901",
                        "meter_type": "PREPAID",
                        "amount": "500.00",
                    },
                }
            },
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()

        monkeypatch.setattr(
            provider,
            "process_electricity_payment",
            lambda *args: {
                "status": "SUCCESS",
                "reference": "ELEC-PENDING-TOKEN",
                "token": "9876-5432-1098",
            },
        )
        monkeypatch.setattr(app_module, "get_markup", lambda *args: Decimal("0.00"))
        monkeypatch.setattr(chat_agent, "get_groq_client", lambda: None)

        sent = []
        monkeypatch.setattr(
            app_module,
            "send_whatsapp_message",
            lambda recipient, text: sent.append((recipient, text)) or True,
        )

        chat_agent.handle_chat_message(
            app_module.app, app_module.db, user, "YES", "123456", user.phone
        )

        assert any("Token: 9876-5432-1098" in text for _, text in sent)
        assert user.state_data.get("pending_confirmation") is None





def test_flutterwave_initialization_requires_valid_hosted_checkout_url(client, monkeypatch):
    import app as app_module
    import wallet_service

    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_SECRET_KEY", "flw-test-secret")
    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_CALLBACK_URL", "https://wajvtu.test/payments/flutterwave/callback")

    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "application/json"}

        def json(self):
            return {"status": "success", "data": {"link": "https://evil.example/checkout"}}

    monkeypatch.setattr(wallet_service.requests, "post", lambda *args, **kwargs: FakeResponse())
    phone = "234" + uuid.uuid4().hex[:10]
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Invalid Checkout", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        result = wallet_service.generate_payment_link(user.email, Decimal("500.00"), phone, payment_source="website")
        assert result["status"] == "FAILED"
        tx = app_module.Transaction.query.filter_by(reference=result["reference"]).one()
        assert tx is not None
        assert tx.status == "PENDING"
        assert tx.meta_data["flutterwave"]["initialization_diagnostic"]["validation"] == "missing_or_invalid_checkout_url"


@pytest.mark.parametrize("checkout_url", [
    "https://checkout.flutterwave.com/session/token",
    "https://subdomain.flutterwave.com/pay",
    "https://checkout-v2.dev-flutterwave.com/session/token",
])
def test_wallet_funding_returns_303_to_flutterwave_checkout(client, monkeypatch, checkout_url):    import app as app_module
    import web as web_module

    phone = "234" + uuid.uuid4().hex[:10]
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Checkout Redirect", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id
    with client.session_transaction() as session:
        session["user_id"] = user_id
    monkeypatch.setattr(web_module, "generate_payment_link", lambda *args, **kwargs: {
        "status": "SUCCESS", "payment_url": checkout_url, "reference": "WAJ_FLW_REDIRECT_TEST",
    })

    response = client.post("/wallet/fund", data={"amount": "500"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["Location"] == checkout_url


def test_wallet_funding_refuses_invalid_checkout_redirect(client, monkeypatch):
    import app as app_module
    import web as web_module

    phone = "234" + uuid.uuid4().hex[:10]
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Invalid Redirect", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id
    with client.session_transaction() as session:
        session["user_id"] = user_id
    monkeypatch.setattr(web_module, "generate_payment_link", lambda *args, **kwargs: {
        "status": "SUCCESS", "payment_url": "", "reference": "WAJ_FLW_EMPTY_REDIRECT_TEST",
    })

    response = client.post("/wallet/fund", data={"amount": "500"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["Location"].endswith("/wallet/fund")
    assert "checkout.flutterwave.com" not in response.headers["Location"]


def test_funding_form_posts_natively_and_service_worker_does_not_intercept_post(client):
    import app as app_module
    from pathlib import Path

    phone = "234" + uuid.uuid4().hex[:10]
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Form Test", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id
    with client.session_transaction() as session:
        session["user_id"] = user_id

    page = client.get("/wallet/fund")
    html = page.get_data(as_text=True)
    assert 'id="fund-wallet-form"' in html
    assert 'method="POST"' in html
    assert "Continue to Flutterwave" in html

    base_template = Path("templates/web/base.html").read_text(encoding="utf-8")
    submit_handler = base_template[base_template.index("document.addEventListener('submit'"):base_template.index("// Client-side GET navigation")]
    assert "form.method.toUpperCase() === 'GET'" in submit_handler
    assert "e.preventDefault()" in submit_handler
    assert "form.method.toUpperCase() === 'POST'" not in submit_handler

    service_worker = Path("static/service-worker.js").read_text(encoding="utf-8")
    assert "if (event.request.method !== 'GET') return;" in service_worker


@pytest.mark.parametrize(
    "failure_mode,expected_transaction_status",
    [
        ("http_error", "FAILED"),
        ("malformed_json", "PENDING"),
        ("timeout", "PENDING"),
    ],
)
def test_flutterwave_initialization_failures_do_not_credit_or_hide_ambiguous_outcomes(
    client, monkeypatch, failure_mode, expected_transaction_status
):
    import app as app_module
    import wallet_service

    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_SECRET_KEY", "flw-test-secret")
    phone = "234" + uuid.uuid4().hex[:10]
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Initialization Failure", wallet_balance=Decimal("25.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        user_id = user.id

        if failure_mode == "timeout":
            def fake_post(*args, **kwargs):
                raise requests.Timeout("simulated timeout")
        else:
            class FakeResponse:
                status_code = 503 if failure_mode == "http_error" else 200
                headers = {"Content-Type": "application/json"}
                def json(self):
                    if failure_mode == "malformed_json":
                        raise ValueError("invalid json")
                    return {"status": "error", "data": {}}
            def fake_post(*args, **kwargs):
                return FakeResponse()

        monkeypatch.setattr(wallet_service.requests, "post", fake_post)
        result = wallet_service.generate_payment_link(
            user.email, Decimal("500.00"), phone, payment_source="website"
        )

        assert result["status"] == "FAILED"
        transaction = app_module.Transaction.query.filter_by(user_id=user_id).one()
        user = app_module.db.session.get(app_module.User, user_id)
        assert transaction.status == expected_transaction_status
        assert user.wallet_balance == Decimal("25.00")


def test_invalid_flutterwave_checkout_logs_only_safe_destination_diagnostics(client, monkeypatch, caplog):
    import app as app_module
    import wallet_service

    monkeypatch.setattr(wallet_service, "FLUTTERWAVE_SECRET_KEY", "flw-test-secret")
    phone = "234" + uuid.uuid4().hex[:10]
    checkout_url = "https://evil.example/private-checkout?access_token=do-not-log"

    class FakeResponse:
        status_code = 200
        headers = {"Content-Type": "application/json"}
        def json(self):
            return {"status": "success", "data": {"link": checkout_url}}

    monkeypatch.setattr(wallet_service.requests, "post", lambda *args, **kwargs: FakeResponse())
    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id=phone, phone=phone, email=f"{phone}@example.com",
            name="Safe Diagnostics", wallet_balance=Decimal("0.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.commit()
        result = wallet_service.generate_payment_link(user.email, Decimal("500.00"), phone)
        assert result["status"] == "FAILED"

    diagnostics = "\n".join(record.getMessage() for record in caplog.records if record.name == "wallet_service")
    assert "scheme=https" in diagnostics
    assert "host=evil.example" in diagnostics
    assert "flutterwave_host=False" in diagnostics
    assert "valid=False" in diagnostics
    assert "private-checkout" not in diagnostics
    assert "access_token" not in diagnostics
    assert "do-not-log" not in diagnostics


def test_flutterwave_dev_checkout_host_is_accepted_only_as_exact_trusted_host():
    import wallet_service

    assert wallet_service.is_valid_flutterwave_checkout_url(
        "https://checkout-v2.dev-flutterwave.com/v3/hosted/pay/session"
    )
    assert not wallet_service.is_valid_flutterwave_checkout_url(
        "https://checkout-v2.dev-flutterwave.com.attacker.example/pay"
    )
    assert not wallet_service.is_valid_flutterwave_checkout_url(
        "http://checkout-v2.dev-flutterwave.com/pay"
    )


def test_content_security_policy_allows_flutterwave_sandbox_checkout_redirect(client):
    response = client.get("/")
    assert response.status_code == 200
    policy = response.headers["Content-Security-Policy"]
    assert (
        "form-action 'self' https://wajvtu.com.ng https://checkout.flutterwave.com "
        "https://checkout-v2.dev-flutterwave.com https://checkout.paystack.com;"
    ) in policy



def test_global_transaction_pause_blocks_purchases_but_not_wallet_deposits(client, monkeypatch):
    import app as app_module
    import chat_agent
    import wallet_service

    with app_module.app.app_context():
        user = app_module.User(
            whatsapp_id="pause-control-user",
            phone="2348000000099",
            name="Pause Control",
            email="pause-control@example.com",
            wallet_balance=Decimal("500.00"),
        )
        app_module.db.session.add(user)
        app_module.db.session.add(
            app_module.MarketingSetting(key="global_transactions_paused", value="true")
        )
        app_module.db.session.commit()

        blocked = chat_agent.execute_tool(
            app_module.app, app_module.db, user, user.phone,
            "buy_airtime", {"network": "MTN", "phone": user.phone, "amount": 100}
        )
        assert blocked["status"] == "error"
        assert blocked["code"] == "TRANSACTIONS_PAUSED"
        assert user.wallet_balance == Decimal("500.00")

        monkeypatch.setattr(
            wallet_service,
            "generate_payment_link",
            lambda *args, **kwargs: {
                "status": "SUCCESS",
                "payment_url": "https://payments.example.test/fund",
            },
        )
        deposit = chat_agent.execute_tool(
            app_module.app, app_module.db, user, user.phone,
            "get_funding_account", {"amount": "100"}
        )
        assert deposit["status"] == "success"
        assert deposit["payment_url"].endswith("/fund")


def test_transaction_control_page_is_available_to_admin(client):
    import app as app_module

    app_module.ADMIN_EMAIL = "transaction-control-admin@example.com"
    with app_module.app.app_context():
        # This test checks page access, not the current pause state. Reset the
        # shared setting so earlier tests cannot make the expected button vary.
        setting = app_module.MarketingSetting.query.filter_by(
            key="global_transactions_paused"
        ).first()
        if setting is None:
            setting = app_module.MarketingSetting(
                key="global_transactions_paused", value="false"
            )
            app_module.db.session.add(setting)
        else:
            setting.value = "false"

        admin = app_module.User(
            whatsapp_id="transaction-control-admin",
            phone="2348000000088",
            name="Transaction Control Admin",
            email=app_module.ADMIN_EMAIL,
        )
        app_module.db.session.add(admin)
        app_module.db.session.commit()
        admin_id = admin.id

    with client.session_transaction() as session:
        session["user_id"] = admin_id

    response = client.get("/admin/transaction-control")
    assert response.status_code == 200
    page = response.get_data(as_text=True)
    assert "Global Transaction Control" in page
    assert "Pause All Transactions" in page
    assert "Wallet deposits" in page
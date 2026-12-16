from decimal import Decimal
import hashlib
import hmac
import json
import uuid

import pytest

from app import app, db, User, Transaction
import app as app_module
import wallet_service


@pytest.fixture
def payment_context():
    app.config.update(TESTING=True)
    with app.app_context():
        db.create_all()
        yield
        db.session.rollback()


def test_provider_selector_defaults_to_flutterwave_and_rejects_unknown(monkeypatch):
    import services.marketing_settings as marketing_settings

    monkeypatch.setattr(marketing_settings, "get_marketing_setting", lambda key, default=None: None)
    assert wallet_service.get_active_payment_provider() == "flutterwave"

    monkeypatch.setattr(marketing_settings, "get_marketing_setting", lambda key, default=None: "not-a-gateway")
    assert wallet_service.get_active_payment_provider() == "flutterwave"

    monkeypatch.setattr(marketing_settings, "get_marketing_setting", lambda key, default=None: "paystack")
    assert wallet_service.get_active_payment_provider() == "paystack"


@pytest.mark.parametrize(
    ("provider", "expected"),
    [("paystack", "paystack"), ("flutterwave", "flutterwave")],
)
def test_checkout_dispatches_to_selected_provider(monkeypatch, provider, expected):
    monkeypatch.setattr(wallet_service, "get_active_payment_provider", lambda: provider)
    monkeypatch.setattr(
        wallet_service,
        "_generate_paystack_payment_link",
        lambda *args, **kwargs: {"status": "SUCCESS", "provider": "paystack"},
    )
    monkeypatch.setattr(
        wallet_service,
        "_generate_flutterwave_payment_link",
        lambda *args, **kwargs: {"status": "SUCCESS", "provider": "flutterwave"},
    )
    result = wallet_service.generate_payment_link("customer@example.com", "100", "2348000000000")
    assert result["provider"] == expected


def test_paystack_signature_verification(monkeypatch):
    secret = "test-paystack-secret"
    monkeypatch.setattr(app_module, "PAYSTACK_SECRET_KEY", secret)
    body = b'{"event":"charge.success"}'
    signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    assert app_module.verify_paystack_signature(body, signature)
    assert not app_module.verify_paystack_signature(body, "invalid")


def test_paystack_deposit_is_credited_once(payment_context):
    unique_phone = "234" + uuid.uuid4().hex[:10]
    user = User(
        whatsapp_id=unique_phone,
        phone=unique_phone,
        name="Payment Test",
        wallet_balance=Decimal("25.00"),
    )
    db.session.add(user)
    db.session.flush()
    tx = Transaction(
        user_id=user.id,
        reference="WAJ_PS_TEST_ONCE",
        type="DEPOSIT",
        amount=Decimal("100.00"),
        recipient=user.phone,
        status="PENDING",
        provider_name="paystack",
        description="Paystack wallet funding",
        meta_data={
            "payment_provider": "paystack",
            "paystack": {
                "gross_amount": "102.00",
                "net_credit_amount": "100.00",
                "currency": "NGN",
                "payment_source": "website",
            },
        },
    )
    db.session.add(tx)
    db.session.commit()

    verified = {
        "reference": "WAJ_PS_TEST_ONCE",
        "status": "success",
        "currency": "NGN",
        "amount": 10200,
    }
    with app.test_request_context("/payments/paystack/callback"):
        response, status = app_module._handle_paystack_payment(verified)
        assert status == 200
        assert response.get_json()["credited_amount"] == "100.00"
        db.session.refresh(user)
        assert user.wallet_balance == Decimal("125.00")

        response, status = app_module._handle_paystack_payment(verified)
        assert status == 200
        assert response.get_json()["duplicate"] is True
        db.session.refresh(user)
        assert user.wallet_balance == Decimal("125.00")


def test_paystack_payment_accepts_provider_fee_on_top_of_requested_amount(payment_context):
    unique_phone = "234" + uuid.uuid4().hex[:10]
    user = User(
        whatsapp_id=unique_phone,
        phone=unique_phone,
        name="Fee-inclusive Test",
        wallet_balance=Decimal("28.00"),
    )
    db.session.add(user)
    db.session.flush()
    db.session.add(Transaction(
        user_id=user.id,
        reference="WAJ_PS_TEST_PROVIDER_FEE",
        type="DEPOSIT",
        amount=Decimal("875.00"),
        recipient=user.phone,
        status="PENDING",
        provider_name="paystack",
        description="Paystack wallet funding",
        meta_data={
            "payment_provider": "paystack",
            "paystack": {
                "gross_amount": "875.00",
                "net_credit_amount": "875.00",
                "fee_amount": "0.00",
                "currency": "NGN",
                "payment_source": "website",
            },
        },
    ))
    db.session.commit()

    # Paystack reports the original requested amount separately from the
    # total charged to the customer, with its fee explicitly itemized.
    verified = {
        "reference": "WAJ_PS_TEST_PROVIDER_FEE",
        "status": "success",
        "currency": "NGN",
        "requested_amount": 87500,
        "amount": 88833,
        "fees": 1333,
    }
    with app.test_request_context("/payments/paystack/callback"):
        response, status = app_module._handle_paystack_payment(verified)
        assert status == 200
        assert response.get_json()["credited_amount"] == "875.00"
        db.session.refresh(user)
        assert user.wallet_balance == Decimal("903.00")
        tx = Transaction.query.filter_by(reference="WAJ_PS_TEST_PROVIDER_FEE").first()
        assert tx.status == "SUCCESS"
        assert tx.meta_data["credited"] is True


def test_paystack_payment_rejects_amount_mismatch(payment_context):
    unique_phone = "234" + uuid.uuid4().hex[:10]
    user = User(
        whatsapp_id=unique_phone,
        phone=unique_phone,
        name="Mismatch Test",
        wallet_balance=Decimal("0.00"),
    )
    db.session.add(user)
    db.session.flush()
    db.session.add(Transaction(
        user_id=user.id,
        reference="WAJ_PS_TEST_MISMATCH",
        type="DEPOSIT",
        amount=Decimal("100.00"),
        recipient=user.phone,
        status="PENDING",
        provider_name="paystack",
        description="Paystack wallet funding",
        meta_data={
            "payment_provider": "paystack",
            "paystack": {"gross_amount": "102.00", "net_credit_amount": "100.00"},
        },
    ))
    db.session.commit()

    verified = {
        "reference": "WAJ_PS_TEST_MISMATCH",
        "status": "success",
        "currency": "NGN",
        "amount": 10100,
    }
    with app.test_request_context("/payments/paystack/callback"):
        response, status = app_module._handle_paystack_payment(verified)
        assert status == 400
        db.session.refresh(user)
        assert user.wallet_balance == Decimal("0.00")

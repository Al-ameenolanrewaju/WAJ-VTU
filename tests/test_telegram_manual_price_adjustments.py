import json
from decimal import Decimal

import pytest
from flask import Flask

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog
from services import telegram_manual_price_adjustments as manual


@pytest.fixture
def app_context():
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI="sqlite://",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=True,
    )
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def fake_catalogue(monkeypatch, plans=None):
    catalogue = plans or [
        {
            "name": "MTN 1GB DATA SHARE (7 days)",
            "variation_code": "swiftbills:1:124",
            "variation_amount": "430",
            "plan_id": "124",
        },
        {
            "name": "MTN 2GB DATA SHARE (30 days)",
            "variation_code": "swiftbills:1:125",
            "variation_amount": "850",
            "plan_id": "125",
        },
        {
            "name": "MTN 500MB DATA SHARE (7 days)",
            "variation_code": "swiftbills:1:250",
            "variation_amount": "230",
            "plan_id": "250",
        },
    ]
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: catalogue if network == "MTN" else [],
    )


@pytest.mark.parametrize(
    "message,expected",
    [
        ("increase MTN 1GB weekly by ₦10", "440.00"),
        ("add ₦5 to MTN 2GB monthly", "855.00"),
        ("reduce MTN 500MB weekly by 5", "225.00"),
        ("decrease MTN 1GB weekly by ₦10", "420.00"),
    ],
)
def test_manual_adjustment_previews_exact_plan_without_writing(app_context, monkeypatch, message, expected):
    fake_catalogue(monkeypatch)
    reply, has_preview, handled = manual.process_manual_price_adjustment(message)

    assert handled is True
    assert has_preview is True
    assert expected in reply
    assert "No database changes have been made yet" in reply
    assert MarketingSetting.query.filter_by(key=manual.PENDING_KEY).count() == 1
    assert PlanPriceOverride.query.count() == 0


def test_manual_adjustment_requires_unique_plan_match(app_context, monkeypatch):
    fake_catalogue(monkeypatch, [
        {
            "name": "MTN 1GB DATA SHARE (7 days)",
            "variation_code": "swiftbills:1:124",
            "variation_amount": "430",
        },
        {
            "name": "MTN 1GB BONUS DATA SHARE (7 days)",
            "variation_code": "swiftbills:1:224",
            "variation_amount": "430",
        },
    ])
    reply, has_preview, handled = manual.process_manual_price_adjustment(
        "increase MTN 1GB weekly by 10"
    )
    assert handled is True
    assert has_preview is False
    assert "More than one" in reply
    assert MarketingSetting.query.filter_by(key=manual.PENDING_KEY).count() == 0


def test_approval_updates_cost_and_creates_audit_record(app_context, monkeypatch):
    fake_catalogue(monkeypatch)
    reply, has_preview, handled = manual.process_manual_price_adjustment(
        "increase MTN 1GB weekly by 10"
    )
    assert has_preview and handled

    monkeypatch.setattr("services.deal_service.sync_daily_deal_price", lambda: None)
    result = manual.apply_pending_manual_adjustment()

    plan = PlanPriceOverride.query.filter_by(
        service_type="DATA_MTN", plan_code="swiftbills:1:124"
    ).one()
    assert plan.custom_cost == Decimal("440.00")
    assert plan.custom_price is None
    assert MarketingSetting.query.filter_by(key=manual.PENDING_KEY).count() == 0
    audit = AdminAuditLog.query.filter_by(action="telegram_manual_price_adjustment").one()
    assert audit.success is True
    assert "₦440.00" in result


def test_cancel_does_not_change_cost(app_context, monkeypatch):
    fake_catalogue(monkeypatch)
    manual.process_manual_price_adjustment("add ₦5 to MTN 2GB monthly")
    result = manual.cancel_pending_manual_adjustment()
    assert "No prices were changed" in result
    assert MarketingSetting.query.filter_by(key=manual.PENDING_KEY).count() == 0
    assert PlanPriceOverride.query.count() == 0


def test_existing_pending_screenshot_blocks_manual_adjustment(app_context):
    db.session.add(MarketingSetting(
        key="TELEGRAM_PENDING_SCREENSHOT_PRICE_UPDATE",
        value=json.dumps({"items": []}),
        description="Pending screenshot",
    ))
    db.session.commit()
    reply, has_preview, handled = manual.process_manual_price_adjustment(
        "increase MTN 1GB weekly by 10"
    )
    assert handled is True
    assert has_preview is False
    assert "already awaiting approval" in reply



def test_size_matching_treats_one_gb_and_one_point_zero_gb_as_same(app_context, monkeypatch):
    fake_catalogue(monkeypatch, [{
        "name": "MTN 1.0GB DATA SHARE (30 days)",
        "variation_code": "swiftbills:1:251",
        "variation_amount": "500",
        "plan_id": "251",
    }])
    reply, has_preview, handled = manual.process_manual_price_adjustment(
        "add ₦5 to MTN 1GB monthly"
    )
    assert handled is True
    assert has_preview is True
    assert "Proposed cost: ₦505.00" in reply

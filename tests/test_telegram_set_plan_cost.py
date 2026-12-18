import json
from decimal import Decimal

import pytest
from flask import Flask

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog
from services import telegram_set_plan_cost as setter


@pytest.fixture
def app_context():
    app = Flask(__name__)
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite://", SQLALCHEMY_TRACK_MODIFICATIONS=False, TESTING=True)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def fake_catalogue(monkeypatch, plans=None):
    catalogue = plans or [{
        "name": "MTN 5GB DATA SHARE (30 days)",
        "variation_code": "swiftbills:1:550",
        "variation_amount": "1700",
    }]
    monkeypatch.setattr("provider._fetch_swiftbills_data_variations", lambda network: catalogue if network == "MTN" else [])


def test_set_cost_previews_provider_cost_before_markup(app_context, monkeypatch):
    fake_catalogue(monkeypatch)
    reply, preview, handled = setter.process_set_plan_cost("Enable MTN 5GB monthly at ₦1,850")
    assert handled and preview
    assert "Current provider cost: ₦1,700.00" in reply
    assert "New provider cost: ₦1,850.00" in reply
    assert "BEFORE markup" in reply
    assert PlanPriceOverride.query.count() == 0
    assert MarketingSetting.query.filter_by(key=setter.PENDING_KEY).count() == 1


def test_approval_sets_custom_cost_and_clears_custom_price(app_context, monkeypatch):
    fake_catalogue(monkeypatch)
    plan = PlanPriceOverride(service_type="DATA_MTN", plan_code="swiftbills:1:550",
                             plan_name="MTN 5GB DATA SHARE (30 days)",
                             custom_cost=Decimal("1700"), custom_price=Decimal("2100"), is_active=True)
    db.session.add(plan)
    db.session.commit()
    setter.process_set_plan_cost("set MTN 5GB monthly cost to 1850")
    monkeypatch.setattr("services.deal_service.sync_daily_deal_price", lambda: None)
    result = setter.apply_pending_set_plan_cost()
    db.session.refresh(plan)
    assert plan.custom_cost == Decimal("1850.00")
    assert plan.custom_price is None
    assert "₦1,850.00" in result
    assert AdminAuditLog.query.filter_by(action="telegram_set_plan_provider_cost", success=True).count() == 1
    assert MarketingSetting.query.filter_by(key=setter.PENDING_KEY).count() == 0


def test_cancel_leaves_prices_unchanged(app_context, monkeypatch):
    fake_catalogue(monkeypatch)
    setter.process_set_plan_cost("enable MTN 5GB monthly at 1850")
    assert "cancelled" in setter.cancel_pending_set_plan_cost().lower()
    assert PlanPriceOverride.query.count() == 0


def test_ambiguous_catalogue_is_rejected(app_context, monkeypatch):
    fake_catalogue(monkeypatch, [
        {"name": "MTN 5GB DATA SHARE (30 days)", "variation_code": "a", "variation_amount": "1700"},
        {"name": "MTN 5GB BONUS DATA (30 days)", "variation_code": "b", "variation_amount": "1700"},
    ])
    reply, preview, handled = setter.process_set_plan_cost("set MTN 5GB monthly at 1850")
    assert handled and not preview
    assert "More than one" in reply
    assert MarketingSetting.query.filter_by(key=setter.PENDING_KEY).count() == 0


def test_incomplete_set_command_explains_required_details(app_context):
    reply, preview, handled = setter.process_set_plan_cost("Enable 5GB at 1850")
    assert handled and not preview
    assert "network, plan size, validity" in reply
    assert MarketingSetting.query.count() == 0


def test_unrelated_text_is_not_handled(app_context):
    assert setter.process_set_plan_cost("hello") == (None, False, False)

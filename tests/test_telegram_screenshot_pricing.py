import json
from decimal import Decimal

import pytest
from flask import Flask

from models import db, MarketingSetting, PlanPriceOverride, AdminAuditLog
from services import telegram_screenshot_pricing as pricing


@pytest.fixture
def pricing_app(monkeypatch):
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


def test_preview_matches_live_plan_and_does_not_write_price(pricing_app, monkeypatch):
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: [{
            "name": "MTN 1GB - 30 Days",
            "variation_code": "mtn-1gb-30",
            "variation_amount": "250.00",
        }] if network == "MTN" else [],
    )
    with pricing_app.app_context():
        preview, skipped = pricing._build_preview([{
            "network": "MTN",
            "plan_name": "MTN 1GB - 30 Days",
            "price": "275",
        }])
        assert len(preview) == 1
        assert preview[0]["plan_code"] == "mtn-1gb-30"
        assert preview[0]["old_cost"] == "250.00"
        assert preview[0]["new_cost"] == "275.00"
        assert skipped == []
        assert PlanPriceOverride.query.count() == 0


def test_ambiguous_or_unmatched_plan_is_skipped(pricing_app, monkeypatch):
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: [
            {"name": "MTN 1GB", "variation_code": "mtn-a", "variation_amount": "250"},
            {"name": "MTN 1GB", "variation_code": "mtn-b", "variation_amount": "255"},
        ] if network == "MTN" else [],
    )
    with pricing_app.app_context():
        preview, skipped = pricing._build_preview([{
            "network": "MTN", "plan_name": "MTN 1GB", "price": "280",
        }])
        assert preview == []
        assert len(skipped) == 1
        assert "no unique exact live plan match" in skipped[0]


def test_approval_updates_existing_cost_and_audits(pricing_app, monkeypatch):
    monkeypatch.setattr(
        "services.deal_service.sync_daily_deal_price",
        lambda: None,
    )
    with pricing_app.app_context():
        plan = PlanPriceOverride(
            service_type="DATA_MTN",
            plan_code="mtn-1gb-30",
            plan_name="MTN 1GB - 30 Days",
            custom_cost=Decimal("250.00"),
            custom_price=None,
            is_active=True,
        )
        pending = MarketingSetting(
            key=pricing.PENDING_KEY,
            value=json.dumps({"items": [{
                "service_type": "DATA_MTN",
                "plan_code": "mtn-1gb-30",
                "plan_name": "MTN 1GB - 30 Days",
                "new_cost": "275.00",
            }]}),
            description="Pending test update",
        )
        db.session.add_all([plan, pending])
        db.session.commit()

        reply = pricing.apply_pending_price_update()

        db.session.refresh(plan)
        assert plan.custom_cost == Decimal("275.00")
        assert plan.custom_price is None
        assert MarketingSetting.query.filter_by(key=pricing.PENDING_KEY).first() is None
        audit = AdminAuditLog.query.filter_by(action="telegram_screenshot_price_update").one()
        assert audit.success is True
        assert "updated 1" in reply.lower()


def test_cancel_pending_update_does_not_change_prices(pricing_app):
    with pricing_app.app_context():
        plan = PlanPriceOverride(
            service_type="DATA_MTN",
            plan_code="mtn-1gb-30",
            plan_name="MTN 1GB",
            custom_cost=Decimal("250.00"),
            is_active=True,
        )
        pending = MarketingSetting(
            key=pricing.PENDING_KEY,
            value=json.dumps({"items": [{
                "service_type": "DATA_MTN",
                "plan_code": "mtn-1gb-30",
                "plan_name": "MTN 1GB",
                "new_cost": "275.00",
            }]}),
            description="Pending test update",
        )
        db.session.add_all([plan, pending])
        db.session.commit()

        reply = pricing.cancel_pending_price_update()

        db.session.refresh(plan)
        assert plan.custom_cost == Decimal("250.00")
        assert MarketingSetting.query.filter_by(key=pricing.PENDING_KEY).first() is None
        assert "cancelled" in reply.lower()



def test_duplicate_screenshot_rows_are_skipped(pricing_app, monkeypatch):
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: [{
            "name": "MTN 1GB",
            "variation_code": "mtn-1gb",
            "variation_amount": "250",
        }] if network == "MTN" else [],
    )
    with pricing_app.app_context():
        preview, skipped = pricing._build_preview([
            {"network": "MTN", "plan_name": "MTN 1GB", "price": "275"},
            {"network": "MTN", "plan_name": "MTN 1GB", "price": "280"},
        ])
        assert preview == []
        assert any("duplicate plan row" in item for item in skipped)



def test_screenshot_plan_id_matches_swiftbills_variation_code(pricing_app, monkeypatch):
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: [{
            "name": "MTN 500MB DATA SHARE (7 days)",
            "variation_code": "swiftbills:1:250",
            "variation_amount": "220",
            "plan_id": "250",
        }] if network == "MTN" else [],
    )
    with pricing_app.app_context():
        preview, skipped = pricing._build_preview([{
            "network": "MTN",
            "plan_name": "500MB",
            "plan_id": "250",
            "data_size": "500MB",
            "validity": "Weekly",
            "price": "195",
        }])
        assert len(preview) == 1
        assert preview[0]["plan_code"] == "swiftbills:1:250"
        assert preview[0]["new_cost"] == "195.00"
        assert skipped == []


def test_supplier_screenshot_eight_available_mtn_plans_match_by_id(pricing_app, monkeypatch):
    supplier_rows = [
        ("500MB", "250", "195"),
        ("1GB", "124", "390"),
        ("2GB", "266", "740"),
        ("3GB", "269", "1120"),
        ("1GB", "251", "500"),
        ("2GB", "125", "820"),
        ("3GB", "126", "1200"),
        ("5GB", "127", "1800"),
    ]
    live = [
        {
            "name": f"MTN {size} DATA SHARE ({'7' if i < 4 else '30'} days)",
            "variation_code": f"swiftbills:1:{plan_id}",
            "variation_amount": "999",
            "plan_id": plan_id,
        }
        for i, (size, plan_id, _price) in enumerate(supplier_rows)
    ]
    monkeypatch.setattr(
        "provider._fetch_swiftbills_data_variations",
        lambda network: live if network == "MTN" else [],
    )
    with pricing_app.app_context():
        preview, skipped = pricing._build_preview([
            {
                "network": "MTN",
                "plan_name": f"MTN {size}",
                "plan_id": plan_id,
                "data_size": size,
                "validity": "Weekly" if i < 4 else "Monthly",
                "price": price,
            }
            for i, (size, plan_id, price) in enumerate(supplier_rows)
        ])
        assert len(preview) == 8
        assert {item["plan_code"] for item in preview} == {
            f"swiftbills:1:{plan_id}" for _, plan_id, _ in supplier_rows
        }
        assert {item["new_cost"] for item in preview} == {
            f"{int(price)}.00" for _, _, price in supplier_rows
        }
        assert skipped == []



def test_extract_rows_uses_current_groq_vision_model(monkeypatch):
    class FakeResponse:
        status_code = 200
        text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": '{"rows":[{"network":"MTN","plan_name":"500MB","plan_id":"250","price":"195"}]}'}}]}

    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["payload"] = kwargs["json"]
        return FakeResponse()

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("GROQ_VISION_MODEL", raising=False)
    monkeypatch.setattr(pricing.requests, "post", fake_post)

    rows = pricing._extract_rows(b"test-image")

    assert captured["url"] == "https://api.groq.com/openai/v1/chat/completions"
    assert captured["payload"]["model"] == "qwen/qwen3.8-27b"
    assert rows[0]["plan_id"] == "250"

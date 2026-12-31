from decimal import Decimal
from types import SimpleNamespace

from services.pricing_service import get_markup, resolve_plan_price


def data_markup(**overrides):
    values = {
        "markup_amount": Decimal("5.00"),
        "tier_1_pct": Decimal("5.00"),
        "tier_2_pct": Decimal("3.00"),
        "tier_3_pct": Decimal("2.00"),
        "tier_4_pct": Decimal("1.00"),
        "max_markup": Decimal("1000.00"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_data_markup_uses_cost_tiers():
    config = data_markup()
    markups = {"DATA_MTN": config}

    assert get_markup("DATA_MTN", Decimal("4000"), markups) == Decimal("200.00")
    assert get_markup("DATA_MTN", Decimal("5000"), markups) == Decimal("150.00")
    assert get_markup("DATA_MTN", Decimal("20000"), markups) == Decimal("400.00")
    assert get_markup("DATA_MTN", Decimal("50000"), markups) == Decimal("500.00")


def test_data_markup_never_exceeds_configured_cap():
    markups = {"DATA_MTN": data_markup(max_markup=Decimal("750.00"))}
    assert get_markup("DATA_MTN", Decimal("200000"), markups) == Decimal("750.00")


def test_network_markup_rules_are_independent():
    markups = {
        "DATA_MTN": data_markup(tier_1_pct=Decimal("5.00")),
        "DATA_AIRTEL": data_markup(tier_1_pct=Decimal("2.00")),
    }
    assert get_markup("DATA_MTN", Decimal("4000"), markups) == Decimal("200.00")
    assert get_markup("DATA_AIRTEL", Decimal("4000"), markups) == Decimal("80.00")


def test_non_data_services_keep_existing_percentage_markup():
    markups = {"AIRTIME": data_markup(markup_amount=Decimal("2.00"))}
    assert get_markup("AIRTIME", Decimal("10000"), markups) == Decimal("200.00")


def test_custom_plan_cost_remains_the_markup_basis():
    override = SimpleNamespace(custom_cost=Decimal("200000.00"), is_active=True)
    markups = {"DATA_MTN": data_markup(max_markup=Decimal("750.00"))}

    selling, cost, active, custom = resolve_plan_price(
        "DATA_MTN",
        "plan-1",
        Decimal("180000.00"),
        overrides_map={("DATA_MTN", "plan-1"): override},
        markups_map=markups,
    )

    assert selling == Decimal("200750.00")
    assert cost == Decimal("200000.00")
    assert active is True
    assert custom is True

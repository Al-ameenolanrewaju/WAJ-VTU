"""
Centralized Pricing & Markup Resolution Service for WAJ VTU.

Data networks use independently configurable cost tiers and a per-plan markup cap.
Other services retain their existing percentage markup behaviour.
"""
from decimal import Decimal, ROUND_HALF_UP
from models import ServiceMarkup, PlanPriceOverride

DATA_NETWORKS = {"DATA_MTN", "DATA_AIRTEL", "DATA_GLO", "DATA_9MOBILE"}
DATA_TIER_LIMITS = (
    (Decimal("5000.00"), "tier_1_pct"),
    (Decimal("20000.00"), "tier_2_pct"),
    (Decimal("50000.00"), "tier_3_pct"),
    (None, "tier_4_pct"),
)


def get_markups_map() -> dict:
    """Returns a dict mapping service_type.upper() -> ServiceMarkup."""
    try:
        return {row.service_type.upper(): row for row in ServiceMarkup.query.all()}
    except Exception:
        return {}


def get_markup(service_type: str, base_amount: Decimal = Decimal("0.00"), markups_map: dict = None) -> Decimal:
    """Return the rounded markup in naira, applying data tiers and their cap."""
    st = (service_type or "").upper()
    if markups_map is not None:
        markup = markups_map.get(st)
    else:
        try:
            markup = ServiceMarkup.query.filter_by(service_type=st).first()
        except Exception:
            markup = None

    if not markup:
        return Decimal("0.00")

    base_amount = Decimal(str(base_amount or "0.00"))
    if st in DATA_NETWORKS:
        percentage_field = "tier_4_pct"
        for upper_bound, field in DATA_TIER_LIMITS:
            if upper_bound is None or base_amount < upper_bound:
                percentage_field = field
                break
        percentage = Decimal(str(getattr(markup, percentage_field, 0) or 0))
        raw_markup = base_amount * percentage / Decimal("100")
        cap = Decimal(str(getattr(markup, "max_markup", 1000) or 0))
        raw_markup = min(raw_markup, cap)
    else:
        percentage = Decimal(str(markup.markup_amount or 0))
        raw_markup = base_amount * percentage / Decimal("100")

    rounded_total = (base_amount + raw_markup).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return (rounded_total - base_amount).quantize(Decimal("0.01"))


def get_plan_overrides_map(service_type: str = None) -> dict:
    """Returns a dict mapping (service_type, plan_code) -> PlanPriceOverride."""
    try:
        query = PlanPriceOverride.query
        if service_type:
            query = query.filter_by(service_type=service_type)
        return {(row.service_type, str(row.plan_code)): row for row in query.all()}
    except Exception:
        return {}


def resolve_plan_price(
    service_type: str,
    plan_code: str,
    base_api_amount: Decimal,
    overrides_map: dict = None,
    markups_map: dict = None,
):
    """
    Returns (selling_price, cost_price, is_active, is_custom).
    Custom provider-cost overrides remain the cost basis; markup is applied once.
    """
    plan_code_str = str(plan_code)
    if overrides_map is not None:
        override = overrides_map.get((service_type, plan_code_str))
    else:
        try:
            override = PlanPriceOverride.query.filter_by(
                service_type=service_type, plan_code=plan_code_str
            ).first()
        except Exception:
            override = None

    if override:
        effective_cost = (
            Decimal(str(override.custom_cost)).quantize(Decimal("0.01"))
            if (override.custom_cost is not None and override.custom_cost > 0)
            else base_api_amount
        )
        if not override.is_active:
            return None, effective_cost, False, False
        default_markup = (get_markup(service_type, effective_cost) if markups_map is None else get_markup(service_type, effective_cost, markups_map=markups_map))
        selling_price = (effective_cost + default_markup).quantize(Decimal("0.01"))
        return (
            selling_price,
            effective_cost,
            True,
            (override.custom_cost is not None and override.custom_cost > 0),
        )

    default_markup = (get_markup(service_type, base_api_amount) if markups_map is None else get_markup(service_type, base_api_amount, markups_map=markups_map))
    selling_price = (base_api_amount + default_markup).quantize(Decimal("0.01"))
    return selling_price, base_api_amount, True, False

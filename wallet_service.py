import os
import uuid
import logging
import requests
from decimal import Decimal, ROUND_HALF_UP
from dotenv import load_dotenv
from flask import has_app_context

from models import PaymentFeeTier, User, Transaction, db
from urllib.parse import urlsplit

load_dotenv()

logger = logging.getLogger("wallet_service")

FLUTTERWAVE_SECRET_KEY = os.getenv("FLW_SECRET_KEY", "").strip()
FLUTTERWAVE_INITIALIZE_URL = "https://api.flutterwave.com/v3/payments"
FLUTTERWAVE_CALLBACK_URL = (
    os.getenv("FLUTTERWAVE_CALLBACK_URL")
    or os.getenv("APP_BASE_URL", "http://localhost:5000").rstrip("/") + "/payments/flutterwave/callback"
)
DEFAULT_PAYMENT_TIERS = [
    {"label": "BELOW_1000", "min_amount": Decimal("0.00"), "max_amount": Decimal("999.99"), "fee_percentage": Decimal("2.50")},
    {"label": "1000_TO_20000", "min_amount": Decimal("1000.00"), "max_amount": Decimal("19999.99"), "fee_percentage": Decimal("1.50")},
    {"label": "ABOVE_20000", "min_amount": Decimal("20000.00"), "max_amount": None, "fee_percentage": Decimal("1.00")},
]




def describe_flutterwave_checkout_url(value):
    """Return safe checkout URL diagnostics without exposing its path or query."""
    diagnostics = {
        "scheme": "missing",
        "host": "missing",
        "port": None,
        "https": False,
        "flutterwave_host": False,
        "valid": False,
    }
    if not isinstance(value, str) or not value.strip():
        return diagnostics
    try:
        parsed = urlsplit(value.strip())
        scheme = (parsed.scheme or "").lower()
        hostname = (parsed.hostname or "").lower()
        diagnostics.update({
            "scheme": scheme or "missing",
            "host": hostname or "missing",
            "https": scheme == "https",
            "flutterwave_host": (
                hostname == "checkout-v2.dev-flutterwave.com"
                or hostname == "checkout.flutterwave.com"
                or hostname.endswith(".flutterwave.com")
            ),
        })
        try:
            port = parsed.port
            diagnostics["port"] = port
            port_valid = port in (None, 443)
        except ValueError:
            port_valid = False
        diagnostics["valid"] = bool(
            diagnostics["https"]
            and parsed.username is None
            and parsed.password is None
            and diagnostics["flutterwave_host"]
            and port_valid
        )
    except (TypeError, ValueError):
        return diagnostics
    return diagnostics


def is_valid_flutterwave_checkout_url(value):
    """Accept only HTTPS hosted checkout URLs on Flutterwave-owned hostnames."""
    return describe_flutterwave_checkout_url(value)["valid"]


def get_payment_fee_tiers():
    if not has_app_context():
        return [PaymentFeeTier(**tier) for tier in DEFAULT_PAYMENT_TIERS]
    db_tiers = PaymentFeeTier.query.order_by(PaymentFeeTier.min_amount.asc()).all()
    return db_tiers or [PaymentFeeTier(**tier) for tier in DEFAULT_PAYMENT_TIERS]


def get_payment_fee_percentage(net_amount):
    amount = Decimal(str(net_amount))
    for tier in get_payment_fee_tiers():
        min_amount = Decimal(str(tier.min_amount))
        max_amount = Decimal(str(tier.max_amount)) if tier.max_amount is not None else None
        if amount >= min_amount and (max_amount is None or amount <= max_amount):
            return Decimal(str(tier.fee_percentage))
    return Decimal("1.00")


def calculate_payment_gross(net_amount):
    """Calculate the checkout amount while preserving the configured customer fee policy."""
    net = Decimal(str(net_amount)).quantize(Decimal("0.01"))
    fee_rate = get_payment_fee_percentage(net) / Decimal("100")
    if fee_rate < 0 or fee_rate >= 1:
        raise ValueError("Payment fee percentage must be between 0 and 100.")
    gross = net / (Decimal("1.00") - fee_rate)
    return gross.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _generate_flutterwave_payment_link(email, amount_naira, phone, pass_fee_to_user=True, payment_source="whatsapp"):
    """Create a Flutterwave hosted checkout and a pending wallet-deposit record."""
    if not FLUTTERWAVE_SECRET_KEY:
        logger.error("Flutterwave secret key is not configured.")
        return {"status": "FAILED", "reason": "Payment service is not configured. Please contact support."}

    try:
        net_target = Decimal(str(amount_naira)).quantize(Decimal("0.01"))
    except Exception:
        return {"status": "FAILED", "reason": "Invalid funding amount."}
    if not net_target.is_finite() or net_target <= 0:
        return {"status": "FAILED", "reason": "Enter a valid funding amount."}

    gross_naira = calculate_payment_gross(net_target) if pass_fee_to_user else net_target
    fee_amount = (gross_naira - net_target).quantize(Decimal("0.01"))
    user = User.query.filter_by(phone=str(phone).strip()).first()
    if user is None:
        user = User.query.filter_by(whatsapp_id=str(phone).strip()).first()
    if user is None:
        return {"status": "FAILED", "reason": "We could not match this payment to a WAJ VTU wallet."}

    reference = f"WAJ_FLW_{uuid.uuid4().hex[:16].upper()}"
    stage = "create_pending_record"
    pending = Transaction(
        user_id=user.id,
        reference=reference,
        type="DEPOSIT",
        amount=net_target,
        recipient=user.phone,
        status="PENDING",
        provider_name="flutterwave",
        description="Flutterwave wallet funding",
        meta_data={
            "payment_provider": "flutterwave",
            "flutterwave": {
                "payment_source": payment_source,
                "gross_amount": str(gross_naira),
                "net_credit_amount": str(net_target),
                "fee_amount": str(fee_amount),
                "currency": "NGN",
                "email": str(email).strip().lower(),
            },
        },
    )
    db.session.add(pending)
    try:
        # Persist the reference before contacting the gateway so callbacks and
        # webhooks can always reconcile against a committed pending deposit.
        db.session.commit()
        stage = "build_checkout_payload"
        payload = {
            "tx_ref": reference,
            "amount": f"{gross_naira:.2f}",
            "currency": "NGN",
            "redirect_url": FLUTTERWAVE_CALLBACK_URL,
            "customer": {
                "email": str(email).strip().lower(),
                "phone_number": str(phone).strip(),
                "name": (user.name or "WAJ VTU Customer").strip(),
            },
            "customizations": {
                "title": "WAJ VTU Wallet Funding",
                "description": f"Wallet funding of NGN {net_target:,.2f}",
            },
            "meta": {
                "user_id": user.id,
                "payment_source": payment_source,
                "net_credit_amount": str(net_target),
                "fee_amount": str(fee_amount),
            },
        }
        stage = "send_checkout_request"
        logger.info("Flutterwave checkout request starting (reference=%s, amount=%s, currency=NGN).", reference, gross_naira)
        response = requests.post(
            FLUTTERWAVE_INITIALIZE_URL,
            json=payload,
            headers={
                "Authorization": f"Bearer {FLUTTERWAVE_SECRET_KEY}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            timeout=20,
        )
        stage = "parse_provider_response"
        response_headers = getattr(response, "headers", {}) or {}
        logger.info(
            "Flutterwave checkout response received "
            "(reference=%s, http_status=%s, content_type=%s).",
            reference, response.status_code,
            response_headers.get("Content-Type", "unknown"),
        )
        try:
            response_data = response.json()
        except ValueError:
            pending.description = "Flutterwave returned an unparseable initialization response; awaiting reconciliation"
            db.session.commit()
            logger.error("Flutterwave returned non-JSON response (reference=%s, http_status=%s); keeping deposit pending.", reference, response.status_code)
            return {"status": "FAILED", "reason": "Flutterwave returned an unexpected response. No wallet credit was added. Please contact support before retrying."}

        stage = "validate_provider_response"
        if not isinstance(response_data, dict):
            raise TypeError(f"Unexpected Flutterwave response type: {type(response_data).__name__}")
        provider_data = response_data.get("data")
        checkout_url = provider_data.get("link") if isinstance(provider_data, dict) else None
        provider_succeeded = response.status_code in (200, 201) and response_data.get("status") == "success"
        if not provider_succeeded:
            pending.status = "FAILED"
            pending.description = "Flutterwave rejected checkout initialization"
            db.session.commit()
            logger.warning(
                "Flutterwave initialization rejected (reference=%s, http_status=%s, provider_status=%s).",
                reference, response.status_code, response_data.get("status"),
            )
            return {"status": "FAILED", "reason": "Flutterwave could not start checkout. Please check the payment configuration or try again later."}
        if not is_valid_flutterwave_checkout_url(checkout_url):
            pending.description = "Flutterwave checkout URL was missing or invalid; awaiting reconciliation"
            metadata = dict(pending.meta_data or {})
            flutterwave_meta = dict(metadata.get("flutterwave") or {})
            flutterwave_meta["initialization_diagnostic"] = {
                "stage": "validate_checkout_url", "outcome": "unknown",
                "validation": "missing_or_invalid_checkout_url",
            }
            metadata["flutterwave"] = flutterwave_meta
            pending.meta_data = metadata
            db.session.commit()
            diagnostics = describe_flutterwave_checkout_url(checkout_url)
            logger.error(
                "Flutterwave returned an invalid checkout destination "
                "(reference=%s, http_status=%s, scheme=%s, host=%s, port=%s, "
                "https=%s, flutterwave_host=%s, valid=%s); keeping deposit pending.",
                reference, response.status_code, diagnostics["scheme"],
                diagnostics["host"], diagnostics["port"], diagnostics["https"],
                diagnostics["flutterwave_host"], diagnostics["valid"],
            )
            return {
                "status": "FAILED",
                "reason": "Flutterwave started an uncertain checkout response. No wallet credit was added. Please contact support before retrying.",
                "reference": reference,
            }
        return {
            "status": "SUCCESS",
            "payment_url": checkout_url,
            "reference": reference,
            "gross_amount": float(gross_naira),
            "net_amount": float(net_target),
            "fee_amount": float(fee_amount),
        }
    except requests.RequestException as exc:
        stage = "request_exception"
        # A timeout can occur after Flutterwave accepted the request. Keep the
        # pending reference so a late webhook can still be verified safely.
        logger.error(
            "Flutterwave checkout request failed (reference=%s, error_type=%s).",
            reference,
            type(exc).__name__,
        )
        try:
            pending.description = "Flutterwave checkout request outcome is unknown; awaiting reconciliation"
            metadata = dict(pending.meta_data or {})
            flutterwave_meta = dict(metadata.get("flutterwave") or {})
            flutterwave_meta["initialization_diagnostic"] = {
                "stage": stage,
                "error_type": type(exc).__name__,
                "outcome": "unknown",
            }
            metadata["flutterwave"] = flutterwave_meta
            pending.meta_data = metadata
            db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception("Could not persist Flutterwave initialization outcome (reference=%s).", reference)
        return {"status": "FAILED", "reason": "We could not confirm that Flutterwave started checkout. No wallet credit was added. Please contact support before retrying."}
    except Exception as exc:
        logger.exception(
            "Unexpected Flutterwave checkout initialization error "
            "(reference=%s, stage=%s, error_type=%s).",
            reference, stage, type(exc).__name__,
        )
        # Preserve PENDING: if an exception happened after Flutterwave accepted
        # the request, changing it to FAILED could permit a duplicate payment.
        # Store only safe diagnostic metadata, never provider/customer secrets.
        try:
            db.session.rollback()
            diagnostic_record = Transaction.query.filter_by(reference=reference).first()
            if diagnostic_record is not None:
                diagnostic_record.description = (
                    f"Flutterwave initialization error at {stage} "
                    f"({type(exc).__name__}); awaiting reconciliation"
                )
                metadata = dict(diagnostic_record.meta_data or {})
                flutterwave_meta = dict(metadata.get("flutterwave") or {})
                flutterwave_meta["initialization_diagnostic"] = {
                    "stage": stage,
                    "error_type": type(exc).__name__,
                    "outcome": "unknown",
                }
                metadata["flutterwave"] = flutterwave_meta
                diagnostic_record.meta_data = metadata
                db.session.commit()
        except Exception:
            db.session.rollback()
            logger.exception(
                "Could not persist Flutterwave exception diagnostics (reference=%s).",
                reference,
            )
        return {"status": "FAILED", "reason": "Unable to initialize payment. Please contact support before retrying."}


# Paystack remains a fully supported alternative to Flutterwave. Each checkout
# gets a committed pending transaction before contacting the gateway.
PAYSTACK_SECRET_KEY = os.getenv("PAYSTACK_SECRET_KEY", "").strip()
PAYSTACK_INITIALIZE_URL = "https://api.paystack.co/transaction/initialize"
PAYSTACK_CALLBACK_URL = (
    os.getenv("PAYSTACK_CALLBACK_URL")
    or os.getenv("APP_BASE_URL", "http://localhost:5000").rstrip("/") + "/payments/paystack/callback"
)


def _generate_paystack_payment_link(email, amount_naira, phone, pass_fee_to_user=True, payment_source="whatsapp"):
    if not PAYSTACK_SECRET_KEY:
        logger.error("Paystack secret key is not configured.")
        return {"status": "FAILED", "reason": "Paystack is not configured. Please contact support."}
    try:
        net_target = Decimal(str(amount_naira)).quantize(Decimal("0.01"))
    except Exception:
        return {"status": "FAILED", "reason": "Invalid funding amount."}
    if not net_target.is_finite() or net_target <= 0:
        return {"status": "FAILED", "reason": "Enter a valid funding amount."}

    gross_naira = calculate_payment_gross(net_target) if pass_fee_to_user else net_target
    fee_amount = (gross_naira - net_target).quantize(Decimal("0.01"))
    user = User.query.filter_by(phone=str(phone).strip()).first()
    if user is None:
        user = User.query.filter_by(whatsapp_id=str(phone).strip()).first()
    if user is None:
        return {"status": "FAILED", "reason": "We could not match this payment to a WAJ VTU wallet."}

    reference = f"WAJ_PS_{uuid.uuid4().hex[:16].upper()}"
    pending = Transaction(
        user_id=user.id,
        reference=reference,
        type="DEPOSIT",
        amount=net_target,
        recipient=user.phone,
        status="PENDING",
        provider_name="paystack",
        description="Paystack wallet funding",
        meta_data={
            "payment_provider": "paystack",
            "paystack": {
                "payment_source": payment_source,
                "gross_amount": str(gross_naira),
                "net_credit_amount": str(net_target),
                "fee_amount": str(fee_amount),
                "currency": "NGN",
                "email": str(email).strip().lower(),
            },
        },
    )
    db.session.add(pending)
    try:
        db.session.commit()
        payload = {
            "email": str(email).strip().lower(),
            "amount": int((gross_naira * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
            "reference": reference,
            "callback_url": PAYSTACK_CALLBACK_URL,
            "metadata": {
                "phone_number": user.phone,
                "payment_source": payment_source,
                "net_credit_amount": str(net_target),
                "fee_amount": str(fee_amount),
                "user_id": user.id,
            },
        }
        response = requests.post(
            PAYSTACK_INITIALIZE_URL,
            json=payload,
            headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}", "Content-Type": "application/json"},
            timeout=20,
        )
        data = response.json()
        checkout = (data.get("data") or {}).get("authorization_url")
        if response.status_code == 200 and data.get("status") is True and checkout:
            return {
                "status": "SUCCESS",
                "payment_url": checkout,
                "reference": reference,
                "gross_amount": float(gross_naira),
                "net_amount": float(net_target),
                "fee_amount": float(fee_amount),
                "provider": "paystack",
            }
        logger.warning("Paystack initialization failed for %s: %s", reference, data.get("message"))
        pending.description = "Paystack wallet funding initialization failed"
        db.session.commit()
        return {"status": "FAILED", "reason": data.get("message") or "Unable to initialize Paystack payment."}
    except (requests.RequestException, ValueError) as exc:
        db.session.rollback()
        logger.error("Paystack initialization error for %s: %s", reference, type(exc).__name__)
        return {"status": "FAILED", "reason": "Unable to initialize Paystack payment. Please try again."}


def get_active_payment_provider():
    """Return the admin-selected provider; default to Flutterwave for existing deployments."""
    try:
        from services.marketing_settings import get_marketing_setting
        provider = str(get_marketing_setting("PAYMENT_PROVIDER", "flutterwave") or "flutterwave").strip().lower()
    except Exception:
        provider = "flutterwave"
    return provider if provider in {"paystack", "flutterwave"} else "flutterwave"


def generate_payment_link(email, amount_naira, phone, pass_fee_to_user=True, payment_source="whatsapp"):
    provider = get_active_payment_provider()
    if provider == "paystack":
        return _generate_paystack_payment_link(email, amount_naira, phone, pass_fee_to_user, payment_source)
    return _generate_flutterwave_payment_link(email, amount_naira, phone, pass_fee_to_user, payment_source)

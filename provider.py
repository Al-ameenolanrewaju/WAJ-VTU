import logging
import os
import time
import uuid
import hashlib
import re
import json
import threading
import requests
from urllib.parse import urlencode
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("vtu_provider")

# Environment Credentials (Optional - fallback to mock if empty)
CLUBKONNECT_USERID = os.getenv("CLUBKONNECT_USERID", "").strip()
CLUBKONNECT_APIKEY = os.getenv("CLUBKONNECT_APIKEY", "").strip()
CLUBKONNECT_BASE_URL = os.getenv(
    "CLUBKONNECT_BASE_URL", "https://www.nellobytesystems.com"
)
CANONICAL_CLUBKONNECT_BASE_URL = "https://www.nellobytesystems.com"
SWIFTBILLS_API_KEY = os.getenv("SWIFTBILLS_API_KEY", "").strip()
SWIFTBILLS_BASE_URL = os.getenv("SWIFTBILLS_BASE_URL", "https://swiftbills.com.ng/api").rstrip("/")
MOCK_MODE = os.getenv("MOCK_MODE", "False").lower() == "true"

NETWORK_CODES = {"MTN": "01", "GLO": "02", "9MOBILE": "03", "AIRTEL": "04"}
NETWORK_NAMES = {"01": "MTN", "02": "Glo", "03": "m_9mobile", "04": "Airtel"}


def generate_ref(prefix: str) -> str:
    """Generates a unique reference identifier."""
    return f"{prefix}_{uuid.uuid4().hex[:10].upper()}"


def _provider_request(endpoint: str, params: dict):
    """Make an authenticated ClubKonnect request and normalize its response."""
    request_params = {
        "UserID": CLUBKONNECT_USERID,
        "APIKey": CLUBKONNECT_APIKEY,
        **params,
    }
    path = f"/{endpoint.lstrip('/')}?{urlencode(request_params)}"
    base_urls = [CLUBKONNECT_BASE_URL.rstrip("/")]
    if base_urls[0].lower() != CANONICAL_CLUBKONNECT_BASE_URL.lower():
        base_urls.append(CANONICAL_CLUBKONNECT_BASE_URL)

    url = f"{base_urls[0]}{path}"
    response = requests.get(url, timeout=15)
    if response.status_code == 404 and len(base_urls) > 1:
        logger.warning("ClubKonnect URL returned 404; retrying canonical endpoint")
        url = f"{base_urls[1]}{path}"
        response = requests.get(url, timeout=15)
    if not response.ok:
        logger.error(
            "ClubKonnect request failed: endpoint=%s status=%s base_url=%s",
            endpoint,
            response.status_code,
            url.split("?")[0],
        )
        raise requests.HTTPError(
            f"ClubKonnect request failed with status {response.status_code}",
            response=response,
        )
    return response.json()


_SWIFTBILLS_GET_CACHE = {}
_SWIFTBILLS_BACKGROUND_REFRESHING = set()
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "instance", "catalog_cache.json"
)

FRESH_CATALOG_TTL = 3600 * 2  # 2 hours fresh for non-data catalogues
DATA_PLANS_FRESH_TTL = 300  # Recheck availability every 5 minutes
STALE_CATALOG_TTL = 86400 * 30  # 30 days stale for non-data catalogues


def _load_catalog_cache():
    global _SWIFTBILLS_GET_CACHE
    try:
        if os.path.exists(_CATALOG_CACHE_FILE):
            with open(_CATALOG_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    _SWIFTBILLS_GET_CACHE.update(data)
    except Exception as e:
        logger.warning("Could not load catalog cache file: %s", e)


def _save_catalog_cache():
    try:
        os.makedirs(os.path.dirname(_CATALOG_CACHE_FILE), exist_ok=True)
        with open(_CATALOG_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(_SWIFTBILLS_GET_CACHE, f)
    except Exception as e:
        logger.warning("Could not persist catalog cache file: %s", e)


_load_catalog_cache()


def _swiftbills_request(endpoint: str, method: str = "GET", payload: dict | None = None):
    """Make an authenticated SwiftBills request, with persistent stale-while-revalidate caching for catalog endpoints."""
    clean_endpoint = endpoint.lstrip('/')
    is_cacheable_get = (method.upper() == "GET" and any(
        clean_endpoint.startswith(p) for p in ("data_plans", "get-networks", "get-cable-plan", "get-bill", "get-exam")
    ))

    if is_cacheable_get:
        cached = _SWIFTBILLS_GET_CACHE.get(clean_endpoint)
        if cached and isinstance(cached, dict) and "data" in cached:
            timestamp = cached.get("timestamp", 0)
            now = time.time()
            fresh_ttl = DATA_PLANS_FRESH_TTL if clean_endpoint == "data_plans" else FRESH_CATALOG_TTL
            if now - timestamp < fresh_ttl:
                return cached["data"]
            elif clean_endpoint != "data_plans" and now - timestamp < STALE_CATALOG_TTL:
                # Return stale data immediately so caller doesn't wait; refresh in background
                if clean_endpoint not in _SWIFTBILLS_BACKGROUND_REFRESHING:
                    def _async_refresh(ep=clean_endpoint):
                        with _CATALOG_CACHE_LOCK:
                            if ep in _SWIFTBILLS_BACKGROUND_REFRESHING:
                                return
                            _SWIFTBILLS_BACKGROUND_REFRESHING.add(ep)
                        try:
                            headers = {
                                "Authorization": f"Token {SWIFTBILLS_API_KEY}",
                                "Content-Type": "application/json",
                            }
                            url = f"{SWIFTBILLS_BASE_URL}/{ep}"
                            res = requests.get(url, headers=headers, timeout=15)
                            if res.ok:
                                res_data = res.json()
                                _SWIFTBILLS_GET_CACHE[ep] = {
                                    "data": res_data,
                                    "timestamp": time.time(),
                                    "expires": time.time() + FRESH_CATALOG_TTL,
                                }
                                _save_catalog_cache()
                        except Exception as exc:
                            logger.warning("Background catalog refresh failed for %s: %s", ep, exc)
                        finally:
                            with _CATALOG_CACHE_LOCK:
                                _SWIFTBILLS_BACKGROUND_REFRESHING.discard(ep)

                    threading.Thread(target=_async_refresh, daemon=True).start()
                return cached["data"]

    headers = {
        "Authorization": f"Token {SWIFTBILLS_API_KEY}",
        "Content-Type": "application/json",
    }
    url = f"{SWIFTBILLS_BASE_URL}/{clean_endpoint}"
    if method.upper() == "POST":
        response = requests.post(url, json=payload or {}, headers=headers, timeout=45)
    else:
        response = requests.get(url, headers=headers, timeout=15)
    response.raise_for_status()
    data = response.json()

    if is_cacheable_get and data:
        previous = _SWIFTBILLS_GET_CACHE.get(clean_endpoint, {})
        previous_data = previous.get("data") if isinstance(previous, dict) else None
        if clean_endpoint == "data_plans" and isinstance(previous_data, list) and isinstance(data, list):
            def _catalogue_ids(rows):
                return {
                    str(row.get("plan_id"))
                    for row in rows
                    if isinstance(row, dict) and row.get("plan_id") not in (None, "")
                }
            removed_ids = sorted(_catalogue_ids(previous_data) - _catalogue_ids(data))
            added_ids = sorted(_catalogue_ids(data) - _catalogue_ids(previous_data))
            if removed_ids:
                logger.warning("SwiftBills catalogue removed plan IDs: %s", ", ".join(removed_ids))
            if added_ids:
                logger.info("SwiftBills catalogue added plan IDs: %s", ", ".join(added_ids))
        _SWIFTBILLS_GET_CACHE[clean_endpoint] = {
            "data": data,
            "timestamp": time.time(),
            "expires": time.time() + FRESH_CATALOG_TTL,
        }
        _save_catalog_cache()
    return data


def _swiftbills_network_id(network: str, service: str = "data"):
    networks = _swiftbills_request(f"get-networks?service={service}")
    if not isinstance(networks, list):
        return None
    for item in networks:
        if isinstance(item, dict) and str(item.get("network", "")).strip().upper() == network.upper():
            return item.get("id")
    return None


def _status_value(response: dict) -> str:
    return str(response.get("status", response.get("statuscode", ""))).upper()


def _is_success(response: dict) -> bool:
    return _status_value(response) in {
        "00", "200", "SUCCESS", "ORDER_RECEIVED", "ORDER_COMPLETED"
    }


def _safe_provider_payload(value, depth=0):
    """Keep useful provider diagnostics while redacting credentials and sensitive values."""
    if depth > 5:
        return "[TRUNCATED]"
    sensitive = ("token", "pin", "password", "secret", "api_key", "authorization", "access_code")
    if isinstance(value, dict):
        cleaned = {}
        for key, item in list(value.items())[:40]:
            key_text = str(key)
            if any(part in key_text.lower() for part in sensitive):
                cleaned[key_text] = "[REDACTED]"
            else:
                cleaned[key_text] = _safe_provider_payload(item, depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_safe_provider_payload(item, depth + 1) for item in value[:40]]
    if isinstance(value, str):
        return value[:1200]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:300]


def _failure(reference: str, message: str, provider: str | None = None,
             provider_response=None, http_status=None):
    """Return a failed result with a redacted, persistable provider diagnostic."""
    result = {"status": "FAILED", "reference": reference, "reason": str(message)[:500]}
    if provider:
        result["provider"] = provider
    diagnostic = {"provider_reason": str(message)[:500]}
    if http_status is not None:
        diagnostic["http_status"] = http_status
    if provider_response is not None:
        diagnostic["provider_response"] = _safe_provider_payload(provider_response)
    if diagnostic:
        result["data"] = diagnostic
    return result


def _http_error_diagnostic(exc):
    response = getattr(exc, "response", None)
    if response is None:
        return None, None
    try:
        payload = response.json()
    except ValueError:
        payload = getattr(response, "text", "") or None
    return payload, getattr(response, "status_code", None)


def _swiftbills_error_message(exc: Exception) -> str:
    """Return the API-provided error message when available."""
    response = getattr(exc, "response", None)
    text = None
    if response is not None:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                text = payload.get("message") or payload.get("error") or payload.get("detail") or payload.get("response")
            elif isinstance(payload, str):
                text = payload
        except ValueError:
            text = response.text
        if text:
            return str(text)
        if getattr(response, "text", None):
            return response.text
    return str(exc)


def fetch_account_balance():
    """Fetch the current ClubKonnect wallet balance for the admin dashboard."""
    if MOCK_MODE:
        return {"status": "SUCCESS", "balance": 100000.00}
    if not CLUBKONNECT_USERID or not CLUBKONNECT_APIKEY:
        return {"status": "FAILED", "reason": "ClubKonnect credentials are missing"}
    try:
        response = _provider_request("APIWalletBalance.asp", {})
        raw_balance = (
            response.get("balance")
            or response.get("Balance")
            or response.get("BALANCE")
            or response.get("wallet_balance")
        )
        if raw_balance is None:
            return {"status": "FAILED", "reason": response.get("msg", response.get("message", "Balance was not returned"))}
        return {"status": "SUCCESS", "balance": float(str(raw_balance).replace(",", "")), "data": response}
    except (TypeError, ValueError):
        return {"status": "FAILED", "reason": "ClubKonnect returned an invalid balance"}
    except Exception as exc:
        logger.exception("Failed to fetch ClubKonnect balance")
        return {"status": "FAILED", "reason": str(exc)}


def fetch_swiftbills_balance():
    """Fetch the current SwiftBills wallet balance for the admin dashboard."""
    if MOCK_MODE:
        return {"status": "SUCCESS", "balance": 8100.00}
    if not SWIFTBILLS_API_KEY:
        return {"status": "FAILED", "reason": "SwiftBills credentials are missing"}
    try:
        response = _swiftbills_request("user")
        if not isinstance(response, dict):
            return {"status": "FAILED", "reason": "SwiftBills user endpoint returned an unexpected payload", "data": response}
        raw_balance = (
            response.get("wallet balance")
            or response.get("wallet_balance")
            or response.get("balance")
            or response.get("wallet")
        )
        if raw_balance is None:
            return {"status": "FAILED", "reason": response.get("message", "SwiftBills balance was not returned"), "data": response}
        return {"status": "SUCCESS", "balance": float(str(raw_balance).replace(",", "")), "data": response}
    except (TypeError, ValueError):
        return {"status": "FAILED", "reason": "SwiftBills returned an invalid balance"}
    except Exception as exc:
        logger.exception("Failed to fetch SwiftBills balance")
        return {"status": "FAILED", "reason": str(exc)}


# --- DATA SERVICES ---


def _fetch_clubkonnect_data_variations(network: str):
    """Fetch available data plans from ClubKonnect."""
    network_code = NETWORK_CODES.get(network.upper())

    if MOCK_MODE:
        return [
            {"name": f"{network} 1GB Daily (24 Hours)", "variation_code": "1gb_daily", "variation_amount": 300},
            {"name": f"{network} 2GB 2-Day Plan", "variation_code": "2gb_2day", "variation_amount": 600},
            {"name": f"{network} 3GB Weekly Plan (7 Days)", "variation_code": "3gb_weekly", "variation_amount": 1000},
            {"name": f"{network} 2GB Monthly", "variation_code": "2gb_monthly", "variation_amount": 650},
            {"name": f"{network} Night Awoof Promo", "variation_code": "2gb_awoof", "variation_amount": 200},
        ]

    if not network_code:
        logger.error("Cannot fetch data plans: unsupported network %s", network)
        return []

    if not CLUBKONNECT_USERID or not CLUBKONNECT_APIKEY:
        logger.error("Cannot fetch data plans: ClubKonnect credentials are missing")
        return []

    credential_fingerprint = hashlib.sha256(
        f"{CLUBKONNECT_USERID}:{CLUBKONNECT_APIKEY}".encode("utf-8")
    ).hexdigest()[:8]
    logger.info(
        "Using ClubKonnect credentials: userid=%s key_length=%d fingerprint=%s",
        CLUBKONNECT_USERID,
        len(CLUBKONNECT_APIKEY),
        credential_fingerprint,
    )

    try:
        data = _provider_request("APIDatabundlePlansV2.asp", {})
        mobile_networks = data.get("MOBILE_NETWORK", {})
        if not isinstance(mobile_networks, dict):
            logger.error(
                "ClubKonnect plans response has unexpected MOBILE_NETWORK type: %s",
                type(mobile_networks).__name__,
            )
            return []
        network_name = NETWORK_NAMES[network_code]
        raw_plans = mobile_networks.get(network_name, [])
        if not raw_plans:
            logger.error(
                "ClubKonnect returned no plans for %s; available network keys=%s top-level keys=%s status=%s message=%s",
                network_name,
                list(mobile_networks.keys()),
                list(data.keys()),
                data.get("status", data.get("statuscode", "")),
                data.get("msg", data.get("message", "")),
            )
        if raw_plans and isinstance(raw_plans[0], dict) and "PRODUCT" in raw_plans[0]:
            raw_plans = raw_plans[0]["PRODUCT"]

        plans = []
        for item in raw_plans:
            if not isinstance(item, dict):
                continue
            code = item.get("PRODUCT_ID") or item.get("PRODUCT_CODE")
            name = item.get("PRODUCT_NAME")
            if not code or not name:
                continue
            plans.append(
                {
                    "name": name,
                    "variation_code": code,
                    "variation_amount": float(item.get("PRODUCT_AMOUNT", 0)),
                }
            )
        logger.info("Fetched %d %s data plans from ClubKonnect", len(plans), network)
        return plans
    except Exception:
        logger.exception("Failed to fetch live data plans for %s", network)
        return []


def _data_plan_key(name: str, data_size: str = "", plan_type: str = "", days: str = ""):
    """Build a comparable key from the fields exposed by either provider."""
    text = f"{data_size} {name}".lower()
    size_match = re.search(r"\b\d+(?:\.\d+)?\s*(?:gb|mb)\b", text)
    size = re.sub(r"\s+", "", size_match.group(0)) if size_match else ""
    type_match = re.search(r"\b(sme|gifting|corporate|direct)\b", f"{plan_type} {name}".lower())
    normalized_type = type_match.group(1) if type_match else "unknown"
    day_match = re.search(r"\b\d+\s*(?:day|days|month|months)\b", f"{days} {name}".lower())
    duration = re.sub(r"\s+", "", day_match.group(0)) if day_match else "unknown"
    return size, normalized_type, duration


def _fetch_swiftbills_data_variations(network: str):
    """Fetch SwiftBills data plans and normalize them to the local plan shape."""
    if not SWIFTBILLS_API_KEY:
        return []
    try:
        network_id = _swiftbills_network_id(network, "data")
        if network_id is None:
            logger.error("SwiftBills did not return a network ID for %s", network)
            return []

        response = _swiftbills_request("data_plans")
        if not isinstance(response, list):
            logger.error("SwiftBills data plans response was not a list")
            return []

        plans = []
        for item in response:
            if not isinstance(item, dict):
                continue
            provider_network = re.sub(r"[^A-Z0-9]+", "", str(item.get("network") or "").upper())
            requested_network = re.sub(r"[^A-Z0-9]+", "", network.upper())
            # SwiftBills may label a carrier's catalogue as e.g. "MTN DATA SHARE".
            # Accept carrier-prefixed variants while preventing cross-network matches.
            if not (
                provider_network == requested_network
                or provider_network.startswith(requested_network)
            ):
                continue
            plan_id = item.get("plan_id")
            raw_price = item.get("price")
            if plan_id in (None, "") or raw_price in (None, ""):
                continue
            try:
                price = float(raw_price)
            except (TypeError, ValueError):
                continue
            data_size = str(item.get("datasize", "")).strip()
            plan_type = str(item.get("type", "")).strip()
            days = str(item.get("day", "")).strip()
            name = " ".join(part for part in (network.upper(), data_size, plan_type, f"({days} days)") if part)
            plans.append({
                "name": name,
                "variation_code": f"swiftbills:{network_id}:{plan_id}",
                "variation_amount": price,
                "plan_id": str(plan_id),
                "comparison_key": _data_plan_key(name, data_size, plan_type, days),
            })
        logger.info("Fetched %d %s data plans from SwiftBills", len(plans), network)
        return plans
    except Exception:
        logger.exception("Failed to fetch live SwiftBills data plans for %s", network)
        return []


def _parse_plan_size_mb(name: str) -> float:
    """Extract numeric megabytes from a plan name for intelligent sorting."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB)", name, re.IGNORECASE)
    if not match:
        return 999999.0
    val, unit = float(match.group(1)), match.group(2).upper()
    if unit == "TB":
        return val * 1024 * 1024
    if unit == "GB":
        return val * 1024
    return val


def _data_plan_sort_key(plan: dict):
    """Sort key prioritizing standard monthly mobile plans by size and price."""
    name = str(plan.get("name", "")).upper()
    size_mb = _parse_plan_size_mb(name)
    price = float(plan.get("variation_amount", 0) or 0)

    days_match = re.search(r"\((\d+)\s*days?\)", name, re.IGNORECASE)
    days = int(days_match.group(1)) if days_match else 30

    # Tier:
    # 0 = Standard 30-day mobile plans (SME, Data Share, Corporate)
    # 1 = Other 30-day mobile plans (Direct Gifting)
    # 2 = 7-day to 14-day weekly plans
    # 3 = 1-day to 3-day daily plans
    # 4 = Broadband, Router, 100GB+, or 365-day enterprise plans
    if "BROADBAND" in name or size_mb >= 100 * 1024 or days >= 90:
        tier = 4
    elif days == 30 and any(t in name for t in ["SME", "DATA SHARE", "CORPORATE"]):
        tier = 0
    elif days == 30:
        tier = 1
    elif 3 <= days <= 14:
        tier = 2
    else:
        tier = 3

    return (tier, size_mb, price)


def fetch_data_variations(network: str):
    """Fetch data plans from SwiftBills only; ClubKonnect is disabled for non-recharge services."""
    if MOCK_MODE:
        return sorted(_fetch_clubkonnect_data_variations(network), key=_data_plan_sort_key)

    provider_plans = _fetch_swiftbills_data_variations(network)
    if not provider_plans:
        return []

    # Preserve every valid SwiftBills plan and its original plan_id. Similar
    # size/type/duration labels can still represent distinct purchasable plans.
    # Deduplicating here silently removes valid provider catalogue entries.
    return sorted(provider_plans, key=_data_plan_sort_key)


def process_data_purchase(
    phone: str, network: str, plan_code: str, amount: float, bypass: str | None = None, ported_number: str | None = None
):
    """Processes a data top-up request using SwiftBills only; ClubKonnect is disabled for this service."""
    logger.info(f"Processing Data: {network} {plan_code} to {phone}")
    ref = generate_ref("REF_DATA")

    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "reason": "", "data": {"status": "MOCK_SUCCESS"}}

    if not SWIFTBILLS_API_KEY:
        return _failure(ref, "SwiftBills API credentials are missing", provider="swiftbills")

    try:
        _, _, swift_plan_id = str(plan_code).split(":", 2)
        payload = {
            "phone": phone,
            "plan": int(swift_plan_id),
            "request-id": ref,
        }
        if ported_number not in (None, ""):
            payload["Ported_number"] = ported_number
        else:
            payload["bypass"] = str(bypass).strip().lower() in {"true", "1", "yes"} if bypass not in (None, "") else False

        try:
            response = _swiftbills_request("data", method="POST", payload=payload)
        except requests.HTTPError as exc:
            error = _swiftbills_error_message(exc)
            raw_response, http_status = _http_error_diagnostic(exc)
            logger.error("SwiftBills data purchase failed (HTTP %s): %s", http_status, error)
            return _failure(ref, error, provider="swiftbills",
                            provider_response=raw_response, http_status=http_status)

        if _is_success(response):
            return {"status": "SUCCESS", "reference": ref, "provider": "swiftbills", "provider_reference": response.get("reference", response.get("request_id", ref)), "reason": "", "data": response}
        error = response.get("message", response.get("response", "SwiftBills data purchase failed"))
        logger.error("SwiftBills data purchase failed: %s", error)
        return _failure(ref, str(error), provider="swiftbills", provider_response=response)
    except Exception as exc:
        error = _swiftbills_error_message(exc)
        raw_response, http_status = _http_error_diagnostic(exc)
        logger.error("SwiftBills data purchase failed: %s", error)
        return _failure(ref, error, provider="swiftbills",
                        provider_response=raw_response, http_status=http_status)


# --- AIRTIME SERVICES ---


def process_airtime_purchase(phone: str, network: str, amount: float):
    """Processes an airtime top-up request."""
    logger.info(f"Processing Airtime: ₦{amount} {network} to {phone}")
    network_code = NETWORK_CODES.get(network.upper())
    ref = generate_ref("REF_AIRTIME")

    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "reason": "", "data": {"status": "MOCK_SUCCESS"}}

    if CLUBKONNECT_USERID and CLUBKONNECT_APIKEY and network_code:
        try:
            res_data = _provider_request("APIAirtimeV1.asp", {"MobileNetwork": network_code, "Amount": amount, "MobileNumber": phone, "RequestID": ref})
            if _is_success(res_data):
                return {"status": "SUCCESS", "reference": ref, "provider": "clubkonnect", "provider_reference": res_data.get("reference", res_data.get("requestid", ref)), "reason": "", "data": res_data}
            club_error = res_data.get("msg", res_data.get("message", "Airtime order failed"))
            if not SWIFTBILLS_API_KEY:
                return _failure(ref, club_error, provider="clubkonnect")
            logger.warning("ClubKonnect airtime failed, falling back to SwiftBills: %s", club_error)
        except Exception as e:
            logger.warning("ClubKonnect airtime failed, falling back to SwiftBills: %s", e)
            if not SWIFTBILLS_API_KEY:
                return _failure(ref, str(e), provider="clubkonnect")

    if SWIFTBILLS_API_KEY:
        try:
            network_id = _swiftbills_network_id(network, "airtime")
            if network_id is None:
                return _failure(ref, "SwiftBills network configuration is missing", provider="swiftbills")
            response = _swiftbills_request(
                "airtime",
                method="POST",
                payload={
                    "network": int(network_id),
                    "phone": phone,
                    "amount": str(amount),
                    "plan_type": "VTU",
                    "request-id": ref,
                },
            )
            if _is_success(response):
                return {"status": "SUCCESS", "reference": ref, "provider": "swiftbills", "provider_reference": response.get("reference", response.get("request_id", ref)), "reason": "", "data": response}
            return _failure(ref, response.get("message", "SwiftBills airtime purchase failed"), provider="swiftbills")
        except Exception as exc:
            logger.error("SwiftBills airtime purchase failed: %s", exc)
            return _failure(ref, str(exc), provider="swiftbills")

    if not CLUBKONNECT_USERID or not CLUBKONNECT_APIKEY or not network_code:
        return _failure(ref, "ClubKonnect credentials or network configuration is missing", provider="clubkonnect")

    return _failure(ref, "Invalid mobile network", provider="clubkonnect")


# --- CABLE TV SERVICES ---


def _fetch_clubkonnect_cable_plans(provider: str):
    """Fetch available cable TV packages from ClubKonnect."""
    mock_plans = {
        "DSTV": [
            {"name": "DStv Padi", "code": "dstv-padi", "amount": 4400},
            {"name": "DStv Yanga", "code": "dstv-yanga", "amount": 6000},
        ],
        "GOTV": [
            {"name": "GOtv Jinja", "code": "gotv-jinja", "amount": 3900},
            {"name": "GOtv Max", "code": "gotv-max", "amount": 8500},
        ],
        "STARTIMES": [
            {"name": "Nova (Dish)", "code": "nova", "amount": 2100},
            {"name": "Basic (Antenna)", "code": "basic", "amount": 4000},
        ],
    }
    provider_key = provider.upper()

    if MOCK_MODE:
        return mock_plans.get(provider_key, [])

    if not CLUBKONNECT_USERID or not CLUBKONNECT_APIKEY:
        logger.error("Cannot fetch cable plans: ClubKonnect credentials are missing")
        return []

    category_names = {
        "DSTV": "DStv",
        "GOTV": "GOtv",
        "STARTIMES": "Startimes",
        "SHOWMAX": "Showmax",
    }
    category_name = category_names.get(provider_key)
    if not category_name:
        logger.error("Cannot fetch cable plans: unsupported provider %s", provider)
        return []

    try:
        response = _provider_request("APICableTVPackagesV2.asp", {})
        tv_catalog = response.get("TV_ID", {})
        if not isinstance(tv_catalog, dict):
            logger.error("ClubKonnect cable plans response has unexpected TV_ID type: %s", type(tv_catalog).__name__)
            return []

        provider_entries = tv_catalog.get(category_name, [])
        if not isinstance(provider_entries, list):
            logger.error("ClubKonnect cable plans for %s have unexpected type: %s", provider, type(provider_entries).__name__)
            return []

        raw_plans = []
        for entry in provider_entries:
            if isinstance(entry, dict) and isinstance(entry.get("PRODUCT"), list):
                raw_plans.extend(entry["PRODUCT"])

        plans = []
        for item in raw_plans:
            if not isinstance(item, dict):
                continue
            code = item.get("PACKAGE_ID")
            name = item.get("PACKAGE_NAME")
            raw_amount = item.get("PACKAGE_AMOUNT")
            if not code or not name or raw_amount in (None, ""):
                continue
            try:
                amount = float(raw_amount)
            except (TypeError, ValueError):
                continue
            if amount < 0:
                continue
            raw_discount_amount = item.get("PRODUCT_DISCOUNT_AMOUNT")
            raw_discount = item.get("PRODUCT_DISCOUNT", 0)
            try:
                discount_amount = float(raw_discount_amount) if raw_discount_amount not in (None, "") else amount
                discount_percent = float(raw_discount or 0) * 100
            except (TypeError, ValueError):
                discount_amount = amount
                discount_percent = 0.0
            plans.append({
                "name": name,
                "code": code,
                "amount": discount_amount,
                "list_amount": amount,
                "discount_amount": max(amount - discount_amount, 0),
                "discount_percent": discount_percent,
            })

        if not plans:
            logger.error(
                "ClubKonnect returned no cable plans for %s; available categories=%s status=%s message=%s",
                provider,
                list(tv_catalog.keys()),
                response.get("status", response.get("statuscode", "")),
                response.get("msg", response.get("message", "")),
            )
        logger.info("Fetched %d %s cable plans from ClubKonnect", len(plans), provider)
        return plans
    except Exception:
        logger.exception("Failed to fetch cable plans for %s", provider)
        return []


def _fetch_swiftbills_cable_plans(provider: str):
    """Fetch and normalize cable plans from SwiftBills."""
    if not SWIFTBILLS_API_KEY:
        return []
    try:
        response = _swiftbills_request(f"get-cable-plan?cable={provider.upper()}")
        if not isinstance(response, list):
            return []
        plans = []
        for item in response:
            if not isinstance(item, dict) or item.get("id") in (None, ""):
                continue
            try:
                amount = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            name = str(item.get("name", "Cable plan")).strip()
            cable_id = item.get("cable_id")
            plans.append({
                "name": name,
                "code": f"swiftbills:{cable_id}:{item['id']}",
                "amount": amount,
                "discount_amount": 0,
                "plan_id": str(item.get("id")),
                "comparison_key": re.sub(r"[^a-z0-9]+", " ", name.lower()).strip(),
            })
        return plans
    except Exception:
        logger.exception("Failed to fetch SwiftBills cable plans for %s", provider)
        return []


def fetch_cable_plans(provider: str):
    """Fetch cable plans from SwiftBills only; ClubKonnect is disabled for this service."""
    if MOCK_MODE:
        return _fetch_clubkonnect_cable_plans(provider)
    plans = _fetch_swiftbills_cable_plans(provider)
    if not plans:
        return []
    lowest_by_key = {}
    unmatched = []
    for plan in plans:
        key = plan.pop("comparison_key", re.sub(r"[^a-z0-9]+", " ", str(plan.get("name", "")).lower()).strip())
        if not key:
            unmatched.append(plan)
            continue
        current = lowest_by_key.get(key)
        if current is None or float(plan.get("amount", 0)) < float(current.get("amount", 0)):
            lowest_by_key[key] = plan
    return list(lowest_by_key.values()) + unmatched


def verify_smartcard(provider: str, iuc: str):
    """Verifies cable TV decoder / IUC number using SwiftBills only."""
    if MOCK_MODE:
        return {"valid": True, "customer_name": "Test Customer", "message": "Success"}
    if not SWIFTBILLS_API_KEY:
        return {"valid": False, "message": "SwiftBills credentials are missing"}
    try:
        swift_plans = _fetch_swiftbills_cable_plans(provider)
        cable_id = next(
            (str(plan["code"]).split(":")[1] for plan in swift_plans if str(plan.get("code", "")).startswith("swiftbills:")),
            None,
        )
        if cable_id is None:
            return {"valid": False, "message": "SwiftBills cable configuration is missing"}
        response = _swiftbills_request(f"cable/cable-validation?iuc={iuc}&cablenumber={cable_id}")
        return {
            "valid": _is_success(response) or bool(response.get("name")),
            "customer_name": response.get("name", ""),
            "message": response.get("message", "Cable account verification failed"),
            "data": response,
        }
    except Exception as exc:
        logger.error("SwiftBills cable verification failed: %s", exc)
        return {"valid": False, "message": str(exc)}


def process_cable_tv(
    provider: str, iuc: str, plan_code: str, amount: float, phone: str = ""
):
    """Executes TV package subscription using SwiftBills only."""
    ref = generate_ref("REF_CABLE")
    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "reason": "", "data": {"status": "MOCK_SUCCESS"}}
    if not SWIFTBILLS_API_KEY:
        return _failure(ref, "SwiftBills credentials are missing", provider="swiftbills")
    if not str(plan_code).startswith("swiftbills:"):
        return _failure(ref, "Invalid SwiftBills cable plan selected", provider="swiftbills")
    try:
        _, cable_id, plan_id = str(plan_code).split(":", 2)
        response = _swiftbills_request(
            "cable",
            method="POST",
            payload={
                "cable": int(cable_id),
                "iuc": iuc,
                "cable_plan": int(plan_id),
                "request-id": ref,
            },
        )
        if _is_success(response):
            return {"status": "SUCCESS", "reference": ref, "provider": "swiftbills", "provider_reference": response.get("reference", response.get("request_id", ref)), "reason": "", "data": response}
        return _failure(ref, response.get("message", "SwiftBills cable purchase failed"), provider="swiftbills")
    except Exception as exc:
        logger.error("SwiftBills cable purchase failed: %s", exc)
        return _failure(ref, str(exc), provider="swiftbills")


# --- ELECTRICITY SERVICES ---


# SwiftBills distributor abbreviations and compatibility aliases for older WAJ values.
_SWIFTBILLS_DISCO_ALIASES = {
    "IKEDC": "IE",
    "IKEJA ELECTRIC": "IE",
    "IE": "IE",
    "EKO ELECTRIC": "EKEDC",
    "EKEDC": "EKEDC",
    "KANO ELECTRIC": "KEDCO",
    "KEDCO": "KEDCO",
    "PORT HARCOURT ELECTRIC": "PHEDC",
    "PHEDC": "PHEDC",
    "JOS ELECTRIC": "JED",
    "JED": "JED",
    "IBADAN ELECTRIC": "IBEDC",
    "IBEDC": "IBEDC",
    "KADUNA ELECTRIC": "KEDC",
    "KEDC": "KEDC",
    "ABUJA ELECTRIC": "AEDC",
    "AEDC": "AEDC",
    "ENUGU ELECTRIC": "ENUGU",
    "EEDC": "ENUGU",
    "ENUGU": "ENUGU",
    "BENIN ELECTRIC": "BENIN",
    "BENIN": "BENIN",
    "YOLA ELECTRIC": "YOLA",
    "YOLA": "YOLA",
    "ABA ELECTRIC": "ABEDC",
    "ABEDC": "ABEDC",
}


def _swiftbills_disco_id(disco: str):
    """Resolve a WAJ distributor label/code against SwiftBills' live get-bill catalog."""
    bills = _swiftbills_request("get-bill")
    if not isinstance(bills, list):
        return None

    target = str(disco or "").strip().upper()
    target_abb = _SWIFTBILLS_DISCO_ALIASES.get(target, target)
    for item in bills:
        if not isinstance(item, dict):
            continue
        abb = str(item.get("abb", "")).strip().upper()
        name = str(item.get("name", "")).strip().upper()
        if target_abb == abb or target == name:
            return item.get("id")
    return None


def verify_meter(disco: str, meter_no: str, meter_type: str):
    """Verify a meter using SwiftBills' documented GET bill-validation contract."""
    if MOCK_MODE:
        return {"valid": True, "customer_name": "Test Meter User", "message": "Success"}
    if not SWIFTBILLS_API_KEY:
        return {"valid": False, "message": "SwiftBills credentials are missing"}

    try:
        disco_id = _swiftbills_disco_id(disco)
        if disco_id is None:
            return {"valid": False, "message": "SwiftBills electricity configuration is missing"}

        try:
            disco_value = int(disco_id)
        except (TypeError, ValueError):
            return {"valid": False, "message": "SwiftBills returned an invalid electricity provider ID"}

        clean_meter = str(meter_no or "").strip()
        clean_type = str(meter_type or "").strip().lower()
        if not clean_meter:
            return {"valid": False, "message": "Enter your meter number."}
        if clean_type not in {"prepaid", "postpaid"}:
            return {"valid": False, "message": "Meter type must be prepaid or postpaid."}

        # SwiftBills documents GET with these exact query parameter names.
        query = urlencode({
            "meter_number": clean_meter,
            "meter_type": clean_type,
            "disco": disco_value,
        })
        response = _swiftbills_request(f"bill/bill-validation?{query}")
        if not isinstance(response, dict):
            return {"valid": False, "message": "SwiftBills returned an unexpected meter verification response."}

        raw_name = response.get("name") or response.get("customer_name") or ""
        customer_name = str(raw_name).strip()
        invalid_names = {
            "", "unable to verify", "invalid_meterno", "invalid_meter",
            "invalid meter", "n/a", "na", "none", "null",
        }
        valid = _is_success(response) and customer_name.lower() not in invalid_names

        return {
            "valid": valid,
            "customer_name": customer_name if valid else "",
            "message": response.get("message") or ("Meter verified successfully." if valid else "Meter verification failed."),
            "data": response,
        }
    except Exception as exc:
        logger.error("SwiftBills meter verification failed: %s", exc)
        return {"valid": False, "message": _swiftbills_error_message(exc)}


def process_electricity_payment(
    disco: str, meter_no: str, meter_type: str, amount: float, phone: str = ""
):
    """Executes electricity bill payment and returns generated token using SwiftBills only."""
    ref = generate_ref("REF_ELEC")
    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "token": "MOCK-1234-5678-9012", "reason": "", "data": {"status": "MOCK_SUCCESS"}}
    if not SWIFTBILLS_API_KEY:
        return _failure(ref, "SwiftBills credentials are missing", provider="swiftbills")
    try:
        disco_id = _swiftbills_disco_id(disco)
        if disco_id is None:
            return _failure(ref, "SwiftBills electricity configuration is missing", provider="swiftbills")
        response = _swiftbills_request(
            "bill",
            method="POST",
            payload={
                "disco": int(disco_id),
                "meter_type": str(meter_type).strip().lower(),
                "meter_number": str(meter_no).strip(),
                "amount": str(amount),
                "phone": str(phone).strip(),
            },
        )
        if _is_success(response):
            return {
                "status": "SUCCESS",
                "reference": ref,
                "provider": "swiftbills",
                "provider_reference": (
                    response.get("request-id")
                    or response.get("request_id")
                    or response.get("reference")
                    or ref
                ),
                "token": (
                    None if str(response.get("token", "")).strip().lower() in {"", "none", "null", "n/a"}
                    else response.get("token")
                ),
                "reason": "",
                "data": response,
            }
        return _failure(ref, response.get("message", "SwiftBills electricity payment failed"), provider="swiftbills")
    except Exception as exc:
        error = _swiftbills_error_message(exc)
        logger.error("SwiftBills electricity payment failed: %s", error)
        return _failure(ref, error, provider="swiftbills")


# --- BETTING & EDUCATION SERVICES ---


def verify_betting_account(platform: str, user_id: str):
    """Verifies betting wallet user account ID. ClubKonnect is disabled for this service."""
    if MOCK_MODE:
        return {"valid": True, "account_name": "Verified Bettor", "message": "Success"}
    return {"valid": False, "message": "ClubKonnect has been disabled for betting; use supported SwiftBills services only."}


def process_betting_topup(platform: str, user_id: str, amount: float, phone: str = ""):
    """Top up a betting account wallet. ClubKonnect is disabled for this service."""
    ref = generate_ref("REF_BET")
    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "reason": "", "data": {"status": "MOCK_SUCCESS"}}
    return _failure(ref, "ClubKonnect has been disabled for betting; use supported SwiftBills services only.", provider="swiftbills")


def _fetch_clubkonnect_education_packages():
    """Fetch the WAEC and JAMB e-PIN packages exposed by ClubKonnect."""
    if MOCK_MODE:
        return [
            {"name": "WAEC Result Checker PIN", "code": "waecdirect", "amount": 5350},
            {"name": "JAMB UTME PIN", "code": "utme-no-mock", "amount": 5700},
        ]

    if not CLUBKONNECT_USERID or not CLUBKONNECT_APIKEY:
        logger.error("Cannot fetch education packages: ClubKonnect credentials are missing")
        return []

    try:
        package_endpoints = (
            "APIWAECPackagesV2.asp",
            "APIJAMBPackagesV2.asp",
        )
        packages = []
        seen_codes = set()

        for endpoint in package_endpoints:
            response = _provider_request(endpoint, {})
            exam_types = response.get("EXAM_TYPE", [])
            if not isinstance(exam_types, list):
                logger.error(
                    "ClubKonnect education response has unexpected EXAM_TYPE type: endpoint=%s type=%s",
                    endpoint,
                    type(exam_types).__name__,
                )
                continue

            for item in exam_types:
                if not isinstance(item, dict):
                    continue
                code = item.get("PRODUCT_CODE")
                name = item.get("PRODUCT_DESCRIPTION")
                raw_amount = item.get("PRODUCT_AMOUNT")
                if not code or not name or raw_amount in (None, "") or code in seen_codes:
                    continue
                if "neco" in f"{code} {name}".lower():
                    continue
                try:
                    amount = float(raw_amount)
                except (TypeError, ValueError):
                    continue
                if amount < 0:
                    continue
                packages.append({"name": name, "code": code, "amount": amount})
                seen_codes.add(code)

        if not packages:
            logger.error("ClubKonnect returned no education packages")
        logger.info("Fetched %d education packages from ClubKonnect", len(packages))
        return packages
    except Exception:
        logger.exception("Failed to fetch education packages")
        return []


def _fetch_swiftbills_education_packages():
    """Fetch supported WAEC and JAMB packages from SwiftBills."""
    if not SWIFTBILLS_API_KEY:
        return []
    try:
        response = _swiftbills_request("get-exam")
        if not isinstance(response, list):
            return []
        packages = []
        for item in response:
            if not isinstance(item, dict) or item.get("id") in (None, ""):
                continue
            name = str(item.get("name", "")).strip()
            if not name:
                continue
            try:
                amount = float(item.get("price"))
            except (TypeError, ValueError):
                continue
            packages.append({
                "name": name,
                "code": f"swiftbills:{item['id']}",
                "amount": amount,
                "plan_id": str(item.get("id")),
                "comparison_key": name.lower(),
            })
        return packages
    except Exception:
        logger.exception("Failed to fetch SwiftBills education packages")
        return []


def fetch_education_packages():
    """Fetch education packages from SwiftBills only; ClubKonnect is disabled for this service."""
    if MOCK_MODE:
        return _fetch_clubkonnect_education_packages()
    packages = _fetch_swiftbills_education_packages()
    if not packages:
        return []
    lowest_by_key = {}
    unmatched = []
    for package in packages:
        package_name = str(package.get("name", "")).lower()
        key = package.pop("comparison_key", "")
        if not key:
            key = next((exam for exam in ("waec", "jamb") if exam in package_name), package_name)
        if not key:
            unmatched.append(package)
            continue
        current = lowest_by_key.get(key)
        if current is None or float(package.get("amount", 0)) < float(current.get("amount", 0)):
            lowest_by_key[key] = package
    return list(lowest_by_key.values()) + unmatched


def process_education_pin(exam: str, quantity: int = 1, phone: str = ""):
    """Generates educational exam result checker PINs using SwiftBills only."""
    ref = generate_ref("REF_EDU")
    if MOCK_MODE:
        return {"status": "SUCCESS", "reference": ref, "provider": "mock", "pins": [f"PIN-{exam.upper()}-MOCK" for _ in range(quantity)], "reason": "", "data": {"status": "MOCK_SUCCESS"}}
    if not SWIFTBILLS_API_KEY:
        return _failure(ref, "SwiftBills credentials are missing", provider="swiftbills")
    if not str(exam).startswith("swiftbills:"):
        return _failure(ref, "Invalid SwiftBills exam package selected", provider="swiftbills")
    try:
        _, exam_id = str(exam).split(":", 1)
        response = _swiftbills_request(
            "exam",
            method="POST",
            payload={"exam": int(exam_id), "quantity": int(quantity), "request-id": ref},
        )
        if _is_success(response):
            pin = response.get("pin", response.get("serial_number", ""))
            return {"status": "SUCCESS", "reference": ref, "provider": "swiftbills", "provider_reference": response.get("reference", response.get("request_id", ref)), "pins": [pin] if pin else [], "reason": "", "data": response}
        return _failure(ref, response.get("message", "SwiftBills exam PIN purchase failed"), provider="swiftbills")
    except Exception as exc:
        logger.error("SwiftBills exam PIN purchase failed: %s", exc)
        return _failure(ref, str(exc), provider="swiftbills")
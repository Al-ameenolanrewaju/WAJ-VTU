import pytest
import requests


@pytest.mark.parametrize(
    ("meter_type", "expected_meter_type"),
    [("PREPAID", "prepaid"), ("POSTPAID", "postpaid")],
)
def test_verify_meter_uses_documented_swiftbills_get_contract(
    monkeypatch, meter_type, expected_meter_type
):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    calls = []

    def fake_swiftbills_request(endpoint, method="GET", payload=None):
        calls.append((endpoint, method, payload))
        if endpoint == "get-bill":
            return [{"id": "6", "name": "Ibadan Electric", "abb": "IBEDC"}]
        return {
            "status": "success",
            "name": "Test Customer",
            "customer_address": "Test address",
            "message": "verified",
        }

    monkeypatch.setattr(provider, "_swiftbills_request", fake_swiftbills_request)

    result = provider.verify_meter("IBEDC", " 12345678901 ", meter_type)

    assert result["valid"] is True
    assert result["customer_name"] == "Test Customer"
    assert calls == [
        ("get-bill", "GET", None),
        (
            f"bill/bill-validation?meter_number=12345678901&meter_type={expected_meter_type}&disco=6",
            "GET",
            None,
        ),
    ]


@pytest.mark.parametrize(
    ("waj_code", "swiftbills_abb", "expected_id"),
    [
        ("IKEDC", "IE", "1"),
        ("IE", "IE", "1"),
        ("EKEDC", "EKEDC", "2"),
        ("KEDCO", "KEDCO", "3"),
        ("PHEDC", "PHEDC", "4"),
        ("JED", "JED", "5"),
        ("IBEDC", "IBEDC", "6"),
        ("KEDC", "KEDC", "7"),
        ("AEDC", "AEDC", "8"),
        ("EEDC", "ENUGU", "9"),
        ("ENUGU", "ENUGU", "9"),
        ("BENIN", "BENIN", "10"),
        ("YOLA", "YOLA", "11"),
        ("ABEDC", "ABEDC", "12"),
    ],
)
def test_swiftbills_disco_id_resolves_documented_catalog_codes(
    monkeypatch, waj_code, swiftbills_abb, expected_id
):
    import provider

    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: [
            {"id": expected_id, "name": "Distributor", "abb": swiftbills_abb}
        ],
    )

    assert provider._swiftbills_disco_id(waj_code) == expected_id


def test_verify_meter_returns_invalid_meter_response(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    calls = []

    def fake_request(endpoint, method="GET", payload=None):
        calls.append((endpoint, method, payload))
        if endpoint == "get-bill":
            return [{"id": "6", "abb": "IBEDC"}]
        return {"status": "failed", "message": "Invalid meter number"}

    monkeypatch.setattr(provider, "_swiftbills_request", fake_request)

    result = provider.verify_meter("IBEDC", "12345678901", "PREPAID")

    assert result["valid"] is False
    assert result["message"] == "Invalid meter number"
    assert len(calls) == 2
    assert calls[1][1] == "GET"


def test_verify_meter_rejects_placeholder_customer_names(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: (
            [{"id": "6", "abb": "IBEDC"}]
            if endpoint == "get-bill"
            else {"status": "success", "name": "Unable to verify", "message": "Unable to verify"}
        ),
    )

    result = provider.verify_meter("IBEDC", "12345678901", "PREPAID")

    assert result["valid"] is False
    assert result["customer_name"] == ""
    assert result["message"] == "Unable to verify"


def test_verify_meter_requires_swiftbills_credentials(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda *args, **kwargs: pytest.fail("API should not be called without credentials"),
    )

    result = provider.verify_meter("IBEDC", "12345678901", "PREPAID")

    assert result == {
        "valid": False,
        "message": "SwiftBills credentials are missing",
    }


def test_verify_meter_reports_missing_distributor_configuration(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(provider, "_swiftbills_request", lambda *args, **kwargs: [])

    result = provider.verify_meter("IBEDC", "12345678901", "PREPAID")

    assert result == {
        "valid": False,
        "message": "SwiftBills electricity configuration is missing",
    }


def test_verify_meter_reports_provider_api_exception(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")

    def raise_api_error(endpoint, method="GET", payload=None):
        if endpoint == "get-bill":
            return [{"id": "6", "abb": "IBEDC"}]
        raise RuntimeError("SwiftBills unavailable")

    monkeypatch.setattr(provider, "_swiftbills_request", raise_api_error)

    result = provider.verify_meter("IBEDC", "12345678901", "PREPAID")

    assert result == {"valid": False, "message": "SwiftBills unavailable"}


def test_electricity_payment_sends_documented_payload_and_trims_meter(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    requests_made = []

    def fake_swiftbills_request(endpoint, method="GET", payload=None):
        requests_made.append((endpoint, method, payload))
        if endpoint == "get-bill":
            return [{"id": "6", "abb": "IBEDC"}]
        return {
            "status": "success",
            "request-id": "API_Bill_66bc6a8a0bfa5",
            "token": "1234-5678-9012",
        }

    monkeypatch.setattr(provider, "_swiftbills_request", fake_swiftbills_request)

    result = provider.process_electricity_payment(
        "IBEDC", " 12345678901 ", " PREPAID ", 500, " 2348000000001 "
    )

    assert result["status"] == "SUCCESS"
    assert result["token"] == "1234-5678-9012"
    assert result["provider_reference"] == "API_Bill_66bc6a8a0bfa5"
    assert requests_made == [
        ("get-bill", "GET", None),
        (
            "bill",
            "POST",
            {
                "disco": 6,
                "meter_type": "prepaid",
                "meter_number": "12345678901",
                "amount": "500",
                "phone": "2348000000001",
            },
        ),
    ]


def test_electricity_payment_normalizes_null_token(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: (
            [{"id": "6", "abb": "IBEDC"}]
            if endpoint == "get-bill"
            else {"status": "success", "request-id": "API_Bill_123", "token": "null"}
        ),
    )

    result = provider.process_electricity_payment(
        "IBEDC", "12345678901", "PREPAID", 500
    )

    assert result["status"] == "SUCCESS"
    assert result["provider_reference"] == "API_Bill_123"
    assert result["token"] is None


def test_electricity_payment_returns_swiftbills_error_body(monkeypatch):
    import provider

    class ErrorResponse:
        text = '{"message":"Invalid meter number"}'

        def json(self):
            return {"message": "Invalid meter number"}

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")

    def raise_api_error(endpoint, method="GET", payload=None):
        if endpoint == "get-bill":
            return [{"id": "6", "abb": "IBEDC"}]
        raise requests.HTTPError(
            "400 Client Error: Bad Request",
            response=ErrorResponse(),
        )

    monkeypatch.setattr(provider, "_swiftbills_request", raise_api_error)

    result = provider.process_electricity_payment(
        "IBEDC", "12345678901", "PREPAID", 500
    )

    assert result["status"] == "FAILED"
    assert result["reason"] == "Invalid meter number"


def test_data_purchase_failure_preserves_redacted_provider_response(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: {
            "status": "failed",
            "message": "Invalid plan for this network",
            "error_code": "PLAN_NOT_ALLOWED",
            "api_key": "must-not-be-retained",
        },
    )

    result = provider.process_data_purchase(
        "08000000000", "MTN", "swiftbills:1:123", 180
    )

    assert result["status"] == "FAILED"
    assert result["reason"] == "Invalid plan for this network"
    assert result["data"]["provider_reason"] == "Invalid plan for this network"
    assert result["data"]["provider_response"]["error_code"] == "PLAN_NOT_ALLOWED"
    assert result["data"]["provider_response"]["api_key"] == "[REDACTED]"


def test_data_purchase_http_error_preserves_body_and_status(monkeypatch):
    import provider

    class ErrorResponse:
        status_code = 422
        text = '{"message":"Plan is temporarily unavailable"}'

        def json(self):
            return {"message": "Plan is temporarily unavailable", "code": "PLAN_UNAVAILABLE"}

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")

    def raise_api_error(endpoint, method="GET", payload=None):
        assert endpoint == "data"
        assert method == "POST"
        raise requests.HTTPError("422 Unprocessable Entity", response=ErrorResponse())

    monkeypatch.setattr(provider, "_swiftbills_request", raise_api_error)

    result = provider.process_data_purchase(
        "08000000000", "MTN", "swiftbills:1:123", 180
    )

    assert result["status"] == "FAILED"
    assert result["reason"] == "Plan is temporarily unavailable"
    assert result["data"]["http_status"] == 422
    assert result["data"]["provider_response"]["code"] == "PLAN_UNAVAILABLE"



def test_fetch_swiftbills_data_variations_accepts_carrier_prefixed_catalogue_labels(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(provider, "_swiftbills_network_id", lambda network, service="data": "1")
    monkeypatch.setattr(
        provider,
        "_swiftbills_request",
        lambda endpoint, method="GET", payload=None: [
            {"network": "MTN DATA SHARE", "plan_id": 250, "price": "195",
             "datasize": "500MB", "type": "DATA SHARE", "day": "7"},
            {"network": "AIRTEL", "plan_id": 999, "price": "100",
             "datasize": "500MB", "type": "DATA SHARE", "day": "7"},
        ],
    )

    plans = provider._fetch_swiftbills_data_variations("MTN")

    assert len(plans) == 1
    assert plans[0]["plan_id"] == "250"
    assert plans[0]["variation_code"] == "swiftbills:1:250"


def test_fetch_data_variations_preserves_distinct_swiftbills_plan_ids_with_same_details(monkeypatch):
    import provider

    monkeypatch.setattr(provider, "MOCK_MODE", False)
    monkeypatch.setattr(
        provider,
        "_fetch_swiftbills_data_variations",
        lambda network: [
            {
                "name": "MTN 1GB SME (30 days)",
                "variation_code": "swiftbills:1:101",
                "variation_amount": 250,
                "plan_id": "101",
                "comparison_key": ("1gb", "sme", "30days"),
            },
            {
                "name": "MTN 1GB SME (30 days)",
                "variation_code": "swiftbills:1:102",
                "variation_amount": 270,
                "plan_id": "102",
                "comparison_key": ("1gb", "sme", "30days"),
            },
        ],
    )

    plans = provider.fetch_data_variations("MTN")

    assert len(plans) == 2
    assert {plan["plan_id"] for plan in plans} == {"101", "102"}
    assert {plan["variation_code"] for plan in plans} == {
        "swiftbills:1:101",
        "swiftbills:1:102",
    }


def test_swiftbills_data_plans_refreshes_expired_cache_synchronously(monkeypatch, tmp_path):
    import provider
    import time

    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(provider, "_CATALOG_CACHE_FILE", str(tmp_path / "catalog.json"))
    monkeypatch.setattr(provider, "_SWIFTBILLS_GET_CACHE", {
        "data_plans": {
            "data": [
                {"network": "MTN", "plan_id": 100, "price": 100},
                {"network": "MTN", "plan_id": 101, "price": 200},
            ],
            "timestamp": time.time() - provider.DATA_PLANS_FRESH_TTL - 1,
        }
    })
    calls = []

    class Response:
        ok = True
        def raise_for_status(self):
            return None
        def json(self):
            return [{"network": "MTN", "plan_id": 100, "price": 100}]

    def fake_get(url, headers, timeout):
        calls.append(url)
        return Response()

    monkeypatch.setattr(provider.requests, "get", fake_get)

    result = provider._swiftbills_request("data_plans")

    assert len(calls) == 1
    assert [row["plan_id"] for row in result] == [100]
    assert provider._SWIFTBILLS_GET_CACHE["data_plans"]["data"] == result


def test_swiftbills_data_plans_does_not_serve_stale_cache_when_refresh_fails(monkeypatch):
    import provider
    import time

    monkeypatch.setattr(provider, "SWIFTBILLS_API_KEY", "test-key")
    monkeypatch.setattr(provider, "_SWIFTBILLS_GET_CACHE", {
        "data_plans": {
            "data": [{"network": "MTN", "plan_id": 100, "price": 100}],
            "timestamp": time.time() - provider.DATA_PLANS_FRESH_TTL - 1,
        }
    })

    def failed_get(url, headers, timeout):
        raise requests.ConnectionError("provider unavailable")

    monkeypatch.setattr(provider.requests, "get", failed_get)

    with pytest.raises(requests.ConnectionError):
        provider._swiftbills_request("data_plans")

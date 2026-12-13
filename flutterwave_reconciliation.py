"""Temporary, read-only Flutterwave reference verification for the isolated sandbox.

This endpoint is deliberately allowlisted and disabled unless a separate,
high-entropy FLW_RECONCILIATION_TOKEN is configured. It never mutates wallet
or transaction state and returns only sanitized provider facts.
"""
import hmac
import logging
import os

import requests
from flask import jsonify, request

from app import app, db
from models import Transaction

logger = logging.getLogger("payments.flutterwave.reconciliation")

_ALLOWED_REFERENCES = {
    "WAJ_FLW_53B9523479DC4D9B",
    "WAJ_FLW_D74D9EE12EDC488E",
}


@app.route("/internal/flutterwave/verify-pending", methods=["POST"])
def verify_pending_flutterwave_references():
    expected_token = os.getenv("FLW_RECONCILIATION_TOKEN", "")
    supplied_token = request.headers.get("X-Reconciliation-Token", "")
    if not expected_token or not supplied_token or not hmac.compare_digest(
        supplied_token, expected_token
    ):
        return jsonify({"status": "error", "message": "Not found"}), 404

    # This maintenance endpoint is sandbox-only by explicit deployment guard.
    if os.getenv("FLW_RECONCILIATION_SANDBOX_ONLY", "").strip().lower() != "true":
        return jsonify({"status": "error", "message": "Not found"}), 404

    secret_key = os.getenv("FLW_SECRET_KEY", "").strip()
    if not secret_key:
        return jsonify({"status": "error", "message": "Provider configuration unavailable"}), 503

    rows = (
        Transaction.query.filter(
            Transaction.reference.in_(_ALLOWED_REFERENCES),
            Transaction.provider_name == "flutterwave",
        ).all()
    )
    by_reference = {row.reference: row for row in rows}
    results = []

    for reference in sorted(_ALLOWED_REFERENCES):
        tx = by_reference.get(reference)
        if tx is None:
            results.append({"reference": reference, "local_status": "NOT_FOUND"})
            continue

        try:
            response = requests.get(
                "https://api.flutterwave.com/v3/transactions/verify_by_reference",
                params={"tx_ref": reference},
                headers={"Authorization": f"Bearer {secret_key}", "Accept": "application/json"},
                timeout=(5, 20),
            )
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            data = payload.get("data") if isinstance(payload, dict) else {}
            data = data if isinstance(data, dict) else {}
            provider_status = str(data.get("status") or "").strip().lower()
            provider_tx_ref = str(data.get("tx_ref") or "").strip()
            provider_currency = str(data.get("currency") or "").strip().upper()
            provider_amount = data.get("amount")
            try:
                meta = tx.meta_data if isinstance(tx.meta_data, dict) else {}\n                flw_meta = meta.get("flutterwave") if isinstance(meta.get("flutterwave"), dict) else {}\n                expected_amount = flw_meta.get("gross_amount", tx.amount)\n                amount_matches = provider_amount is not None and round(float(provider_amount), 2) == round(float(expected_amount), 2)
            except (TypeError, ValueError, AttributeError):
                amount_matches = False

            if response.status_code == 404:
                outcome = "NOT_FOUND"
            elif response.status_code >= 500 or response.status_code in (408, 429):
                outcome = "PROVIDER_UNAVAILABLE"
            elif response.status_code >= 400:
                outcome = "VERIFICATION_REJECTED"
            elif provider_status == "successful":
                outcome = (
                    "SUCCESS_MATCHED"
                    if provider_tx_ref == reference and provider_currency == "NGN" and amount_matches
                    else "SUCCESS_DETAILS_MISMATCH"
                )
            elif provider_status in ("failed", "cancelled"):
                outcome = "FAILED"
            elif provider_status in ("pending", "processing", "queued"):
                outcome = "PENDING"
            else:
                outcome = "UNKNOWN"

            results.append({
                "reference": reference,
                "local_status": tx.status,
                "provider_outcome": outcome,
                "provider_http_status": response.status_code,
                "provider_status": provider_status or None,
                "reference_matches": provider_tx_ref == reference if provider_tx_ref else False,
                "currency_matches": provider_currency == "NGN" if provider_currency else False,
                "amount_matches": amount_matches,
            })
        except requests.RequestException as exc:
            logger.warning(
                "Flutterwave read-only verification request failed (reference=%s, error_type=%s)",
                reference, type(exc).__name__,
            )
            results.append({
                "reference": reference,
                "local_status": tx.status,
                "provider_outcome": "PROVIDER_UNAVAILABLE",
            })

    return jsonify({"status": "completed", "read_only": True, "results": results}), 200

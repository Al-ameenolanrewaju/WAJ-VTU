# Flutterwave payment setup

WAJ VTU uses Flutterwave Standard hosted checkout for wallet funding. The application does not collect or store card details.

## Render environment variables

Configure these variables in the WAJ VTU Render service:

- `FLW_SECRET_KEY`: Flutterwave secret key for the selected environment (sandbox or live).
- `FLW_WEBHOOK_SECRET_HASH`: The webhook secret hash configured in the Flutterwave dashboard. Use a long, random value and keep it private.
- `FLUTTERWAVE_CALLBACK_URL`: `https://wajvtu.com.ng/payments/flutterwave/callback`

Do not commit secret values to this repository. Use sandbox credentials for testing and live credentials only after the migration is approved for production.

## Flutterwave webhook

Configure the webhook URL in the Flutterwave dashboard as:

`https://wajvtu.com.ng/payments/flutterwave/webhook`

The webhook must send the `verif-hash` header. WAJ VTU rejects missing or mismatched hashes and independently verifies the transaction with Flutterwave before crediting a wallet. Authenticated events that fail terminal business checks (such as an unknown reference, wrong amount/currency, or an ineligible transaction) receive HTTP 200 with a `rejected` response body so Flutterwave does not retry them indefinitely. Temporary verification failures receive a non-2xx response so delivery can be retried.

## Wallet-credit safeguards

A payment is matched to a pending WAJ VTU deposit using its unique `tx_ref`. Before crediting, the server checks:

- Flutterwave reports the transaction as `successful`.
- The transaction reference matches the pending deposit.
- The currency is `NGN`.
- The verified amount exactly matches the expected checkout amount.
- The pending deposit has not already been credited.

The wallet receives the stored net deposit amount, not an amount supplied by the webhook. Duplicate notifications do not create duplicate credits.

## Rollout checklist

1. Add the sandbox credentials to a separate test deployment or local environment.
2. Configure the webhook URL and matching secret hash.
3. Test website and WhatsApp wallet funding.
4. Test duplicate webhook delivery, invalid signatures, wrong currency, wrong amount, and pending/failed payments.
5. Confirm the wallet and transaction history are correct.
6. Only after approval, configure live credentials and deploy the approved release.

The legacy Paystack virtual-account columns remain in the database model for historical records. They are not used by the Flutterwave funding flow and should not be dropped as part of this provider switch.

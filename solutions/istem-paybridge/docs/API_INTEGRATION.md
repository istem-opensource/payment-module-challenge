# API Integration Documentation

Part A describes how PayBridge uses the I-STEM API. Part B is the REST API that the institution's systems call. Part C is the notification contract for the payment gateway. The machine-readable specification of Part B is [openapi.json](openapi.json); a running instance serves it interactively at `/docs`.

## Part A. PayBridge → I-STEM

Source: Sandbox API and FBR Schema Reference, version 1.0. Items the reference does not state are marked **assumed** and are configurable.

### A.1 Authentication

| | |
|---|---|
| Request | `POST /auth/token`, form fields `username`, `password` (the issued API credentials) |
| Response | A JWT. **Assumed:** JSON with key `token` or `access_token`, or the bare token |
| Use | Header `Token: <jwt>` on every other request |
| Renewal | 30 seconds before the JWT's `exp`; also once on HTTP 401 `Invalid or expired token`, after which the request is retried once |

### A.2 FBR retrieval

| | |
|---|---|
| Request | `GET /api/fbr/{fbr_number}` (**assumed**; set `PAYBRIDGE_ISTEM_FBR_PATH`) |
| Response | The FBR payload of reference section 1, bare or wrapped in `data` / `fbr` / `result` |

Validation applied to the payload:

| Check | Result if it fails |
|---|---|
| All fields of section 1 present and well-typed | Refused |
| `fbr_number` equals the one requested | Refused |
| `cust_inst_id` equals `PAYBRIDGE_INSTITUTION_ID` | Refused |
| `fbr_stage` in `PAYBRIDGE_PAYABLE_STAGES` (default `SLOT_ALLOCATED`, `EXECUTED`) | Refused |
| `invoice_info` is `REGULAR` or `PROVISIONAL` | Refused |
| `gst_amount = cgst_amount + sgst_amount + igst_amount` | Refused |
| `total_payable = base_amount + gst_amount` | Refused |
| `INTRASTATE` has no IGST; `INTERSTATE` has no CGST/SGST | Refused |
| No negative amounts | Refused |
| `base_amount = usage + additional + other − discount` | Warning (formula not defined in the reference) |
| `usage_amount = rate_per_unit × usage_units` | Warning |
| `tds_amount` non-zero | Warning; `total_payable` is collected as stated |

### A.3 Payment initiation

`POST /api/payments/save-payment-details`, form fields:

| Field | Value | Basis |
|---|---|---|
| `trans_ref_id` | Prefix + 11-digit sequence, e.g. `SBX00000000001` | Reference 3.1 |
| `booking_ref` | The FBR's `request_id` | Reference 3.1 sample |
| `payment_mode` | `GATEWAY`, `OFFLINE` or `ZERO_PAYMENT` | Reference 2 |
| `payment_method` | `NEFT_RTGS`, `DEMAND_DRAFT`, `PURCHASE_ORDER`, `CREDIT_NOTE`; OFFLINE only | Reference 2 |
| `fbr_number`, `amount`, `currency` | From the FBR | **Assumed** |

Mapping of institutional channels:

| Channel / method | `payment_mode` | `payment_method` | Status |
|---|---|---|---|
| GATEWAY | GATEWAY | | Approved (v1.0) |
| OFFLINE / NEFT_RTGS | OFFLINE | NEFT_RTGS | Approved (v1.0) |
| OFFLINE / DEMAND_DRAFT | OFFLINE | DEMAND_DRAFT | Approved (v1.0) |
| OFFLINE / PURCHASE_ORDER | OFFLINE | PURCHASE_ORDER | Approved (v1.0) |
| OFFLINE / CREDIT_NOTE | OFFLINE | CREDIT_NOTE | Approved (v1.0) |
| ZERO_PAYMENT | ZERO_PAYMENT | | Approved (v1.0) |
| WALLET | OFFLINE | CREDIT_NOTE | Proposal; sandbox only |
| GRANT | OFFLINE | PURCHASE_ORDER | Proposal; sandbox only |
| OFFLINE / CASH | none | none | Blocked pending I-STEM approval |
| OFFLINE / BANK_CHALLAN | none | none | Blocked pending I-STEM approval |

### A.4 Status callback

`POST /api/payments/callback`, form fields, header `Token`:

| Field | Required | Source in PayBridge |
|---|---|---|
| `trans_ref_id` | Yes | Payment reference |
| `stat_pmt` | Yes | `SUCCESS`, `FAILED`, `PENDING_VERIFICATION`, `CANCELLED` |
| `amount_paid` | Yes | Amount payable on success or pending verification, else `0.00` |
| `currency` | Yes | `INR` |
| `booking_ref` | Yes | FBR `request_id` |
| `callback_time` | Yes | Moment of sending |
| `status_updated_by` | Yes | API user (checker, approver, operator) or `system:gateway-webhook`, `system:reconciler` |
| `status_updated_at` | Yes | Time of the status change |
| `transaction_date` | Yes | Gateway payment time, instrument date or ledger debit time |
| `fund_ref_no` | Yes | Bank reference, UTR / DD / PO number or ledger entry; gateway order number or `NA` if no money moved (**assumed**) |
| `fbr_number` | Yes | FBR number |
| `inv_number` | No | Sent when known |
| `remarks` | No | Operator remarks and failure reason |

Times are `YYYY-MM-DD HH:MM:SS` in `PAYBRIDGE_TIMEZONE`.

Handling of I-STEM responses:

| Response | Action |
|---|---|
| 2xx | Delivered |
| 401 | Refresh token, retry once |
| 408, 429, 5xx, network error | Retry with exponential back-off (`base × 2ⁿ`, capped), up to `PAYBRIDGE_CALLBACK_MAX_ATTEMPTS` |
| Other 4xx | Dead-lettered for an administrator |

## Part B. Institution systems → PayBridge

Base path `/v1`. JSON bodies. Authentication: header `X-API-Key`. An `admin` may call every route.

| Method and path | Role | Purpose |
|---|---|---|
| `GET /health` | none | Liveness |
| `GET /v1/fbr/{fbr_number}` | operator, maker, checker, approver | Retrieve and validate an FBR |
| `POST /v1/payments` | operator | Initiate a payment |
| `GET /v1/payments?fbr_number=&status=` | any | List payments |
| `GET /v1/payments/{trans_ref_id}` | any | One payment |
| `GET /v1/payments/{trans_ref_id}/history` | any | Audit trail |
| `GET /v1/payments/{trans_ref_id}/callbacks` | any | Callbacks produced for the payment |
| `POST /v1/payments/{trans_ref_id}/authorise` | approver | Authorise a wallet or grant debit |
| `POST /v1/payments/{trans_ref_id}/offline/submit` | maker | Record the offline instrument |
| `POST /v1/payments/{trans_ref_id}/offline/verify` | checker | Approve or reject the instrument |
| `POST /v1/payments/{trans_ref_id}/cancel` | operator | Cancel an unpaid payment |
| `POST /v1/payments/{trans_ref_id}/refund` | admin | Refund or record a refund |
| `GET /v1/accounts/{account_id}` | operator, approver | Wallet or grant balance |
| `GET /v1/mode-mappings` | any | Payment-mode mapping in force |
| `POST /v1/callbacks/dispatch` | admin | Send due callbacks now |
| `GET /v1/callbacks?state=` | admin | Callback queue |
| `POST /v1/callbacks/{event_id}/requeue` | admin | Retry a dead-lettered callback |
| `POST /v1/reconciliation/run` | admin | Reconcile and return the report |
| `POST /v1/webhooks/gateway` | signature | Gateway notification (Part C) |

### B.1 Initiate a payment

```http
POST /v1/payments
X-API-Key: <operator key>
Idempotency-Key: 5f0c9c3e-booking-100123
Content-Type: application/json

{"fbr_number": "9999000123", "channel": "GATEWAY"}
```

| Field | Notes |
|---|---|
| `fbr_number` | Required |
| `channel` | `GATEWAY`, `WALLET`, `GRANT`, `OFFLINE`, `ZERO_PAYMENT` |
| `payment_method` | Required for `OFFLINE` |
| `account_id` | Required for `WALLET` and `GRANT` |
| `remarks` | Optional, forwarded to I-STEM |
| `Idempotency-Key` header | Optional, recommended. A repeat returns the original payment |

Response `201`:

```json
{
  "trans_ref_id": "SBX00000000001",
  "fbr_number": "9999000123",
  "booking_ref": "100123",
  "channel": "GATEWAY",
  "istem_payment_mode": "GATEWAY",
  "amount": "1180.00",
  "currency": "INR",
  "status": "INITIATED",
  "gateway_order_id": "MOCKORD-SBX00000000001",
  "redirect_url": "https://gateway.sandbox.invalid/pay/MOCKORD-SBX00000000001",
  "expires_at": "2026-11-25 12:02:01"
}
```

(Abridged; the full object also carries the maker, checker, approver, refund and review fields.)

### B.2 Offline instrument

```http
POST /v1/payments/SBX00000000003/offline/submit      (maker)
{"reference": "SBXUTR0000000042", "amount": "1180.00", "instrument_date": "2026-11-25 11:32:01"}

POST /v1/payments/SBX00000000003/offline/verify      (checker, a different user)
{"approve": true}
```

Rejecting (`"approve": false, "remarks": "..."`) fails the payment and frees the reference.

### B.3 Wallet or grant

```http
POST /v1/payments                                    (operator)
{"fbr_number": "9999000127", "channel": "WALLET", "account_id": "WAL-CIF-01"}

POST /v1/payments/SBX00000000006/authorise           (approver listed on the account)
```

### B.4 Refund

```http
POST /v1/payments/SBX00000000009/refund              (admin)
{"reason": "facility downtime"}
```

`amount` is optional for a successful payment (defaults to the full amount) and required when refunding a flagged mismatch. `reference` (the outgoing UTR) is required for offline payments.

### B.5 Reconciliation

```http
POST /v1/reconciliation/run                          (admin)
{"settlement_csv": "trans_ref_id,amount,status,bank_ref\nSBX00000000001,1180.00,SUCCESS,SBXBANK0000123\n"}
```

The report contains: `stale_gateway_payments`, `callback_dispatch`, `gateway_settlement` (`matched`, `amount_mismatch`, `status_mismatch`, `missing_locally`, `missing_in_settlement`), `totals`, `needs_review`, `awaiting_verification`, `callbacks` (`pending`, `dead`), `success_not_yet_acknowledged_by_istem`, `ledger_exceptions`, `refunds_not_reportable_to_istem`, `orphan_gateway_notifications`, `clean`, `run_id`.

### B.6 Errors

```json
{"error": "conflict", "message": "FBR 9999000123 already has payment SBX00000000001 (SUCCESS)",
 "details": {"trans_ref_id": "SBX00000000001", "status": "SUCCESS"}}
```

| HTTP | `error` | Meaning |
|---|---|---|
| 401 | `unauthorised` | Missing or unknown API key |
| 401 | `signature_invalid` | Gateway notification failed verification |
| 403 | `forbidden` | Role missing, maker-checker breach, or approver not listed |
| 404 | `not_found` | Unknown payment, account or callback |
| 409 | `conflict` | Duplicate payment, reused idempotency key or instrument, or an action the current status does not allow |
| 422 | `validation_failed` | FBR or request failed validation; `details.problems` lists each fault |
| 422 | `mapping_not_approved` | Channel has no approved I-STEM mapping |
| 422 | `insufficient_funds` | Wallet or grant balance too low |
| 502 | `istem_unavailable`, `istem_rejected`, `istem_auth_failed` | I-STEM could not complete the request |

## Part C. Gateway → PayBridge

`POST /v1/webhooks/gateway`

| Header | Value |
|---|---|
| `X-PayBridge-Timestamp` | Unix time in seconds |
| `X-PayBridge-Signature` | Hex `HMAC-SHA256(secret, "<timestamp>.<raw body>")` |

```json
{
  "event_id": "evt_7c1e…",
  "order_id": "MOCKORD-SBX00000000001",
  "trans_ref_id": "SBX00000000001",
  "status": "SUCCESS",
  "amount": "1180.00",
  "currency": "INR",
  "bank_ref": "SBXBANK0000123",
  "paid_at": "2026-11-25T11:32:01+05:30"
}
```

`status` is `SUCCESS`, `FAILED`, `PENDING` or `CANCELLED`. The response is `200` with an `outcome`:

| `outcome` | Meaning |
|---|---|
| `success`, `failed`, `cancelled`, `pending` | Status applied |
| `duplicate_event` | This `event_id` was already processed |
| `duplicate_notification` | Payment already in that state |
| `amount_mismatch_flagged` | Amount or currency differs; held for review |
| `late_success_flagged` | Paid after the payment was closed; flagged |
| `conflict_flagged` | Contradicts a recorded success; flagged |
| `unknown_payment` | No such order; recorded for reconciliation |

A notification that fails verification gets `401` and changes nothing.

This is the contract of the generic adapter. A commercial gateway has its own signature scheme and payload; its adapter translates both (see ARCHITECTURE.md, section 9).

# Standard Operating Procedure

For the staff who implement and operate PayBridge at an institution. Commands use `$PB` for the PayBridge base URL and `$KEY` for the caller's API key.

## 1. Roles

| Role | Typical holder | Responsibility |
|---|---|---|
| Operator | Facility office staff | Retrieve FBRs, initiate and cancel payments |
| Maker | Cashier / accounts assistant | Record offline instruments (UTR, DD, PO, credit note) |
| Checker | Accounts officer | Verify offline instruments against the bank statement |
| Approver | Principal investigator / account holder | Authorise wallet and grant debits |
| Administrator | Finance or IT in-charge | Refunds, reconciliation, callback queue, API keys |

Rules that must hold: the maker and checker of an entry are different people; the initiator and approver of a debit are different people; API keys are personal and never shared.

## 2. Implementation procedure

1. Obtain sandbox API credentials from I-STEM and confirm the items listed under "assumptions" in the README.
2. Install and configure PayBridge in the sandbox (INSTALLATION.md, sections 2 to 4).
3. Run `pytest` and `python scripts/sandbox_demo.py`; both must pass.
4. Point PayBridge at the I-STEM sandbox and repeat sections 3.1 to 3.4 below with synthetic FBRs.
5. Build and test the adapter for the institution's gateway in the gateway's test mode.
6. Complete the institution's security assessment and approvals.
7. Follow the production steps and go-live checklist (INSTALLATION.md, sections 5 and 6).

## 3. Daily operation

### 3.1 Before taking any payment

```bash
curl -s -H "X-API-Key: $KEY" $PB/v1/fbr/<fbr_number>
```

Proceed only if the response is `200` with `"payable": true`. Read any `warnings` to the payer. On `422`, do not collect money; `details.problems` says why (cancelled booking, charges inconsistent, another institution's FBR). Refer the user to I-STEM or the facility in-charge.

### 3.2 Online payment

1. Operator initiates:

   ```bash
   curl -s -X POST $PB/v1/payments -H "X-API-Key: $KEY" -H "Idempotency-Key: <unique per attempt>" \
        -H "Content-Type: application/json" -d '{"fbr_number":"<fbr>","channel":"GATEWAY"}'
   ```
2. Send the payer to `redirect_url`.
3. Wait for the status to become `SUCCESS` (`GET /v1/payments/<trans_ref_id>`). Do not treat the gateway's "thank you" page or a payer's screenshot as payment.
4. If the status is `FAILED`, `CANCELLED` or `EXPIRED`, a new payment may be initiated for the same FBR.

### 3.3 Offline payment (NEFT/RTGS, DD, purchase order, credit note)

1. Operator initiates with `"channel":"OFFLINE","payment_method":"NEFT_RTGS"` (or `DEMAND_DRAFT`, `PURCHASE_ORDER`, `CREDIT_NOTE`).
2. Maker records the instrument once the payer provides it:

   ```bash
   curl -s -X POST $PB/v1/payments/<trans_ref_id>/offline/submit -H "X-API-Key: $KEY" \
        -H "Content-Type: application/json" \
        -d '{"reference":"<UTR or instrument no.>","amount":"<amount>","instrument_date":"YYYY-MM-DD HH:MM:SS"}'
   ```

   I-STEM now shows the payment as pending verification.
3. Checker confirms the credit in the bank statement (amount, UTR, date) or the validity of the DD, PO or credit note, then:

   ```bash
   curl -s -X POST $PB/v1/payments/<trans_ref_id>/offline/verify -H "X-API-Key: $KEY" \
        -H "Content-Type: application/json" -d '{"approve":true}'
   ```

   If the credit cannot be found: `{"approve":false,"remarks":"<reason>"}`. The payment fails and the reference becomes reusable.

Cash and bank challan are not available until I-STEM approves a payment-method value for them.

### 3.4 Wallet or grant payment

1. Operator initiates with `"channel":"WALLET"` or `"GRANT"` and `"account_id"`. An insufficient balance is refused at this point.
2. The approver authorises: `POST /v1/payments/<trans_ref_id>/authorise`. The debit happens only now.

Use in production requires an I-STEM-approved payment-mode mapping (INSTALLATION.md, section 5, step 3).

### 3.5 Zero-value bookings

Initiate with `"channel":"ZERO_PAYMENT"`. It completes immediately.

### 3.6 Cancelling

`POST /v1/payments/<trans_ref_id>/cancel` with a reason. If the gateway has already collected the money the cancel is refused and the payment is marked paid; refund it instead.

## 4. Daily reconciliation (administrator)

1. Download the previous day's settlement report from the gateway and save it as CSV with the columns `trans_ref_id,amount,status,bank_ref`.
2. Run `paybridge reconcile --settlement <file>` (or `POST /v1/reconciliation/run`).
3. If `"clean": true`, file the report. Otherwise clear each section:

| Report section | Meaning | Action |
|---|---|---|
| `gateway_settlement.amount_mismatch` | Bank settled a different amount | Confirm with the gateway; refund or collect the difference outside PayBridge; note the outcome in the finance register |
| `gateway_settlement.status_mismatch` | Bank holds money for a payment recorded as unpaid | Payment is flagged `LATE_SUCCESS`: refund it, then ask the user to pay again if the booking stands |
| `gateway_settlement.missing_locally` | Settlement line for a reference PayBridge does not know | Raise with the gateway; it is not an I-STEM payment |
| `gateway_settlement.missing_in_settlement` | Paid here, not yet settled | Normal for same-day payments; escalate to the gateway if it persists beyond the settlement cycle |
| `needs_review` | Payments carrying a review flag | See section 5 |
| `awaiting_verification` | Offline entries waiting for a checker | Checker to act the same day |
| `callbacks.pending` | Statuses not yet accepted by I-STEM | Usually clears on the next dispatch; if older than an hour, check I-STEM availability |
| `callbacks.dead` | I-STEM refused the callback or retries ran out | Read `last_error`, fix the cause, then `POST /v1/callbacks/<event_id>/requeue` |
| `success_not_yet_acknowledged_by_istem` | Paid here, I-STEM not yet informed | Same as above; do not ask the user to pay again |
| `ledger_exceptions` | Wallet/grant success without exactly one debit | Stop wallet and grant payments and escalate to IT |
| `refunds_not_reportable_to_istem` | Refunds made | Inform I-STEM by the agreed channel; the API has no refund status |
| `orphan_gateway_notifications` | Signed notification for an unknown order | Raise with the gateway |

## 5. Review flags

| Flag | Cause | Resolution |
|---|---|---|
| `AMOUNT_MISMATCH` | Gateway confirmed a different amount than the FBR total | `POST /v1/payments/<ref>/refund` with the amount actually received; initiate a fresh payment |
| `LATE_SUCCESS` | Money arrived after the payment expired, failed or was cancelled | Refund with the amount received; initiate a fresh payment if needed |
| `CONFLICTING_NOTIFICATION` | Gateway reported failure after success | Check the gateway dashboard and the settlement file. If the money was received, no further action. If it was not, inform I-STEM and collect again |
| `ISTEM_REGISTRATION_UNCONFIRMED` | I-STEM did not answer when the payment was being registered | No money moved. Initiate again. If I-STEM shows a stray initiated payment under the old reference, ask I-STEM to close it |
| `SETTLEMENT_AMOUNT_MISMATCH`, `UNCONFIRMED_SETTLEMENT` | Raised by reconciliation | As for the matching settlement section above |

## 6. Refunds

Only an administrator may refund, and a reason is mandatory.

- Gateway payment: `POST /v1/payments/<ref>/refund {"reason": "..."}`. PayBridge instructs the gateway.
- Wallet or grant: the same call reverses the ledger debit.
- Offline: make the outgoing transfer first, then record it with `"reference": "<outgoing UTR>"`.

## 7. Incidents

| Incident | Action |
|---|---|
| I-STEM unavailable | Keep operating. Statuses queue and are delivered when I-STEM returns. New initiations fail until then because the FBR cannot be retrieved |
| Gateway unavailable | Use an offline method, or wait. Do not accept informal proof of payment |
| Suspected leaked API key | Remove its entry from `PAYBRIDGE_API_KEYS`, restart, issue a new key, and review that user's entries in the audit trail |
| Suspected leaked webhook secret or I-STEM credential | Rotate with the gateway or I-STEM, update the environment file, restart; review notifications received since the suspected leak |
| Wrong status reported to I-STEM | Do not edit the database. Correct through the proper action (refund, new payment) and inform I-STEM with the audit trail of the payment |
| Database loss | Restore the latest backup, then run reconciliation with settlement files covering the gap |

## 8. Records

- The audit trail of a payment: `GET /v1/payments/<trans_ref_id>/history`.
- Reconciliation reports are stored in the `recon_runs` table.
- Retain database backups and settlement files for the period the institution's finance rules require.

## 9. Routine maintenance

| Frequency | Task |
|---|---|
| Daily | Reconciliation; clear `awaiting_verification` |
| Weekly | Review dead callbacks and open review flags; confirm backups |
| Quarterly | Rotate API keys and the webhook secret; review who holds which role |
| On each I-STEM API change | Re-run the test suite against the I-STEM sandbox before upgrading production |

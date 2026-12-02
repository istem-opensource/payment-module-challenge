# Test Cases and Test Evidence

## How to run

```bash
pip install -e ".[dev]"
pytest -v                       # automated suite
python scripts/sandbox_demo.py  # end-to-end demonstration over HTTP
```

## Result

| Run | Result | Evidence |
|---|---|---|
| Automated suite | 86 passed, 0 failed | [evidence/pytest_output.txt](evidence/pytest_output.txt) |
| Sandbox demonstration | All 20 checks passed | [evidence/sandbox_demo_output.txt](evidence/sandbox_demo_output.txt) |

Environment of the recorded run: Python 3.13.18 on Linux, SQLite, FastAPI 0.165.0, SQLAlchemy 2.1.9, httpx 0.29.0, pydantic 2.14.4, pytest 9.2.0.

## Scope and limits

- Every test runs against the bundled mock of the I-STEM sandbox (reference v1.0) and the mock gateway. Nothing was run against the live I-STEM sandbox, because no sandbox credentials were available.
- The suite uses SQLite, in memory and on disk. PostgreSQL and MySQL have not been exercised; the code uses only portable SQLAlchemy constructs.
- All data is synthetic: FBR numbers `9999000xxx`, references `SBX…`, and credentials that exist only in the mock.

## Test cases by requirement

The four cases the problem statement names (successful, failed, pending and duplicate transactions) are marked ●.

### FBR retrieval and validation — `tests/test_fbr_validation.py` (17)

| Case | Expected |
|---|---|
| Reference sample record | Valid, payable, `booking_ref` 100123 |
| Interstate record (IGST only) | Valid |
| `total_payable` ≠ base + GST; GST components do not add up | Refused |
| Stage CANCELLED, PENDING, REJECTED, unknown | Refused |
| FBR of another institution; wrong FBR number | Refused |
| IGST on an intrastate record; unknown GST type; negative amount | Refused |
| Missing or malformed fields | Refused, every fault listed |
| Base amount differs from the undefined derivation | Warning only |
| Retrieval over the API; unknown FBR; invalid FBR | 200; 502; 422 |

### Online gateway — `tests/test_gateway.py` (19)

| Case | Expected |
|---|---|
| ● Successful payment end to end | SUCCESS; I-STEM receives all required callback fields |
| ● Failed payment | FAILED reported with amount 0.00; FBR can be paid again |
| ● Pending then success | PENDING_VERIFICATION then SUCCESS, in order |
| Cancelled by payer | CANCELLED reported |
| ● Same notification delivered twice | Processed once, one callback |
| ● Repeat notification with a new event id | No change, one callback |
| Forged signature; tampered body; unsigned | 401, payment unchanged |
| Hour-old notification replayed | 401 |
| Amount differs from FBR | Held and flagged, not SUCCESS; refund closes it as FAILED |
| No notification before timeout | EXPIRED, reported FAILED "timed out" |
| Notification lost but gateway was paid | Status enquiry resolves to SUCCESS |
| Success after expiry | Flagged `LATE_SUCCESS`, status unchanged |
| Failure after success | Flagged, status unchanged |
| Notification for unknown order | Recorded as orphan |
| Cancel when the gateway already collected | Refused, payment becomes SUCCESS |
| Operator cancel; gateway refund | CANCELLED; refund reference recorded |
| Audit trail | Every transition recorded with actor |

### Duplicate prevention — `tests/test_duplicates.py` (6)

| Case | Expected |
|---|---|
| ● Second payment for an FBR with a live payment | 409 with the existing reference |
| ● Payment for an FBR already paid | 409 |
| ● Same `Idempotency-Key` twice | Same payment; I-STEM told once |
| `Idempotency-Key` reused for another FBR | 409 |
| Five FBRs | Five distinct references |
| ● Eight concurrent initiations for one FBR | Exactly one payment, one I-STEM registration |

### Offline with maker-checker — `tests/test_offline.py` (14)

| Case | Expected |
|---|---|
| NEFT: initiate, maker submits, checker approves | PENDING_VERIFICATION reported first, SUCCESS only after the checker |
| DD, purchase order, credit note | SUCCESS with the matching `payment_method` |
| Maker verifies own entry | 403 |
| Operator submits; maker verifies | 403 |
| Verify without an instrument | 409 |
| ● Same UTR for two bookings (case-insensitive) | 409 |
| Instrument amount differs | 422, no change |
| Checker rejects | FAILED reported with reason; UTR reusable |
| ● Maker submits twice | One callback |
| CASH, BANK_CHALLAN | 422 `mapping_not_approved`; nothing sent to I-STEM |
| No method; unknown method | 422 |

### Wallet, grant and zero payment — `tests/test_wallet_grant.py` (11)

| Case | Expected |
|---|---|
| Wallet payment | No debit until authorised; then 5000.00 → 3820.00 and SUCCESS |
| Grant payment then refund | Balance restored |
| Balance too low at initiation | 422; nothing created |
| Balance spent before authorisation | FAILED reported; no overdraft |
| Approver not listed on account | 403 |
| Initiator authorises own debit | 403 |
| ● Authorise twice | One debit |
| Unknown account; account of the wrong kind; no account | 404; 404; 422 |
| Wallet and grant mapping in production | Refused |
| Zero payment | SUCCESS, amount 0.00, mode ZERO_PAYMENT |
| Zero payment on a non-zero FBR; gateway on a zero FBR | 422 |

### Status communication — `tests/test_callbacks.py` (9)

| Case | Expected |
|---|---|
| I-STEM returns 503 twice | Retried with back-off; delivered on attempt 3; one callback received |
| Token revoked by I-STEM | One refresh, delivered |
| Wrong I-STEM credentials | 502, one token request, no loop |
| I-STEM rejects the callback (404) | Dead-lettered; re-queue delivers |
| I-STEM down beyond the attempt limit | Dead-lettered |
| Later status while an earlier one is undelivered | Held; order preserved |
| I-STEM down at initiation | Payment FAILED and flagged; nothing reported; same key may retry |
| Gateway order creation fails | FAILED reported |
| Timestamp format | `YYYY-MM-DD HH:MM:SS` |

### Security and reconciliation — `tests/test_security_and_reconciliation.py` (10)

| Case | Expected |
|---|---|
| No key; unknown key | 401 |
| Role lacking for initiate, reconcile, dispatch, refund | 403 |
| Production with mock gateway, SQLite, HTTP | Configuration refused |
| Secrets and token in settings repr and logs | Absent |
| Webhook with no secret configured | Refused |
| Token placement | `Token` header carries a JWT |
| Clean reconciliation | `clean: true`, settlement matched |
| Amount mismatch, bank holds money for a failed payment, unknown line, unsettled success, refund | Each in its own section; flags raised |
| Undelivered callback; orphan notification | Listed |
| Malformed settlement file | Explained with line number |

## Sandbox demonstration

`scripts/sandbox_demo.py` starts the mock I-STEM sandbox on port 8900 and PayBridge on port 8800 and exercises, over HTTP:

1. FBR retrieval, and refusal of three invalid records
2. Gateway success
3. Gateway failure, then NEFT with maker-checker for the same FBR
4. Duplicate payment, duplicate notification, forged and replayed notifications
5. Wallet and grant settlement, including an insufficient balance
6. Zero payment
7. Callback delivery through an I-STEM outage
8. Reconciliation against a settlement file, including a timed-out payment

It ends by printing every callback the mock I-STEM received and the audit trail of one payment. The gateway timeout is set to zero and the retry delay to one second for the demonstration only.

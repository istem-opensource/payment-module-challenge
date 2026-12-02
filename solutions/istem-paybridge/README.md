# I-STEM PayBridge

A reusable payment integration module for the I-STEM Facility Booking Record (FBR) workflow, submitted to the I-STEM Code Exchange Hub Payment Module Development Challenge.

PayBridge sits between an institution's payment systems and I-STEM. It retrieves and validates an FBR, registers the payment with I-STEM, settles it through the institution's gateway, wallet, grant ledger or an offline instrument, and reports the verified status back to I-STEM. It keeps a full audit trail and reconciles its records against the gateway and I-STEM.

- **Contributor:** Abhishek Sharma, Madhav Institute of Technology and Science, Gwalior
- **I-STEM Challenge Registration ID:** 2 (individual, faculty)
- **Licence:** GPL-3.0-or-later, matching this repository
- **Stack:** Python 3.10+, FastAPI, SQLAlchemy, httpx

## What it does

| Challenge requirement | How PayBridge meets it |
|---|---|
| FBR retrieval and validation | Fetches the FBR over the I-STEM API, checks schema, ownership, stage and the tax arithmetic defined in the reference, and refuses anything not payable |
| Online payment gateway | Adapter interface for any gateway; orders, HMAC-signed webhooks, server-to-server status enquiry and refunds |
| Institutional wallet and grant settlement | Built-in ledger with balance checks, named approvers, and debits that cannot double-spend |
| Offline and bank-assisted payments | NEFT/RTGS, DD, purchase order and credit note with UTR capture and maker-checker verification before success is reported |
| Verified status communication | Every status change queues a callback in the same database transaction; delivery retries with back-off and preserves order |
| Transaction tracking and reconciliation | Unique `trans_ref_id` per attempt, append-only audit trail, settlement-file reconciliation and an exceptions report |
| Failure handling and duplicate prevention | State machine, one live payment per FBR enforced by the database, idempotency keys, event de-duplication, timeout handling |
| Secure API authentication | JWT in the `Token` header for I-STEM, hashed API keys with roles for callers, signed and time-bound gateway notifications |

## Try it in two minutes

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest                          # 86 tests
python scripts/sandbox_demo.py  # end-to-end demonstration over real HTTP
```

The demonstration starts a mock of the I-STEM sandbox and the PayBridge API on localhost and drives every payment mode and failure path. Its output is recorded in [docs/evidence/sandbox_demo_output.txt](docs/evidence/sandbox_demo_output.txt).

## Deliverables

| # | Deliverable | Where |
|---|---|---|
| 01 | Source code | [src/istem_paybridge](src/istem_paybridge) |
| 02 | Architecture and workflow | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| 03 | API integration documentation | [docs/API_INTEGRATION.md](docs/API_INTEGRATION.md), [docs/openapi.json](docs/openapi.json) |
| 04 | Installation and configuration guide | [docs/INSTALLATION.md](docs/INSTALLATION.md) |
| 05 | Standard Operating Procedure | [docs/SOP.md](docs/SOP.md) |
| 06 | Test cases and evidence | [tests](tests), [docs/TESTING.md](docs/TESTING.md), [docs/evidence](docs/evidence) |
| 07 | Sandbox demonstration | [scripts/sandbox_demo.py](scripts/sandbox_demo.py) |
| 08 | Dependencies and licensing | [docs/DEPENDENCIES_AND_LICENSING.md](docs/DEPENDENCIES_AND_LICENSING.md) |

## What reviewers should know

**The demonstration runs against a mock, not the live I-STEM sandbox.** No sandbox credentials had been issued when this was written, and on 2 December 2026 the portal listed the Sandbox API and FBR Schema Reference as temporarily unavailable while it was being updated. The module is built to version 1.0 of that reference, and the bundled mock ([src/istem_paybridge/sandbox/mock_istem.py](src/istem_paybridge/sandbox/mock_istem.py)) implements the same version. If the reference changes, the affected paths and field names are configuration or are confined to `istem_client.py` and `service.py`.

**Some details are assumptions, because version 1.0 does not state them.** Each is a configuration value or isolated in one place:

| Topic | What v1.0 says | What PayBridge does |
|---|---|---|
| FBR retrieval URL | Documents the payload, not the endpoint | `GET /api/fbr/{fbr_number}`, set by `PAYBRIDGE_ISTEM_FBR_PATH` |
| Fields of `save-payment-details` | Names `payment_mode`, `payment_method`, and that `trans_ref_id` and `booking_ref` are sent at initiation | Sends those plus `fbr_number`, `amount`, `currency` as form fields |
| Token response body | Not shown | Accepts `token`, `access_token` or a bare string |
| `booking_ref` | Sample value equals the FBR's `request_id` | Uses `request_id` |
| `fund_ref_no` on a failed payment | Field is required | Sends the gateway order number, or `NA` when none exists |
| Refunds | No status code | Recorded locally and listed in the reconciliation report; nothing is sent to I-STEM |

**Wallet, grant, cash and bank challan have no `payment_mode` value in version 1.0.** The problem statement asks for these modes and also says additional mappings need I-STEM technical approval. PayBridge therefore implements wallet and grant settlement, maps them to proposed values in the sandbox only, and refuses unapproved mappings when `PAYBRIDGE_APP_ENV=production`. Cash and bank challan are blocked until I-STEM approves a value. The table is in [src/istem_paybridge/mapping.py](src/istem_paybridge/mapping.py) and can be overridden per institution.

**Real gateways need an adapter.** The repository ships a mock gateway and a generic HMAC-webhook adapter. An institution implements four methods for its own gateway; see "Adding a gateway" in the architecture document.

## Security

Only synthetic FBR records and synthetic credentials appear in this contribution. No production credential, API secret, personal data or I-STEM internal data is included. Configuration is read from the environment; `.env` is git-ignored.

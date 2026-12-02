# Architecture and Workflow

## 1. Position in the institution

PayBridge is a small service the institution runs on its own infrastructure. The institution's portal, finance desk tools or ERP call its REST API. PayBridge alone talks to I-STEM and to the payment gateway, so I-STEM credentials and gateway secrets are held in one place.

```mermaid
flowchart LR
    subgraph Institution
        UI["Institution portal,<br/>finance desk or ERP"]
        PB[PayBridge API]
        DB[(Database)]
        LG[Wallet and grant ledger]
        UI -- "REST + X-API-Key" --> PB
        PB --- DB
        PB --- LG
    end
    GW[Payment gateway]
    IS[I-STEM API]
    PB -- "create order, status enquiry, refund" --> GW
    GW -- "signed webhook" --> PB
    PB -- "POST /auth/token<br/>GET FBR<br/>POST save-payment-details<br/>POST callback" --> IS
```

## 2. Components

| Module | Responsibility |
|---|---|
| `config.py` | Settings from environment; refuses unsafe production configuration |
| `istem_client.py` | I-STEM HTTP client: token lifecycle, `Token` header, error classification |
| `fbr.py`, `models.py` | FBR schema and validation; enumerations and the state machine table |
| `mapping.py` | Institutional channel → I-STEM `payment_mode` / `payment_method`, with approval status |
| `service.py` | Payment orchestration; the only code that changes a payment's status |
| `gateways/` | Adapter interface, generic HMAC-webhook adapter, sandbox mock |
| `ledger.py` | Wallet and grant accounts: balance check, authorised debit, reversal |
| `outbox.py` | Delivery of status callbacks to I-STEM with retry and dead-lettering |
| `reconciliation.py` | Settlement matching and the exceptions report |
| `api.py` | REST API, API-key authentication, role checks |
| `cli.py` | `paybridge serve`, `dispatch`, `reconcile`, `new-api-key`, `add-account`, `mock-istem` |
| `sandbox/mock_istem.py` | Mock of the I-STEM sandbox built from reference v1.0 |

## 3. Payment lifecycle

Each payment attempt is one row with a unique `trans_ref_id`. All status changes go through one function that checks the table below, writes the audit event and queues the I-STEM callback in the same database transaction.

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> INITIATED: registered with I-STEM
    CREATED --> FAILED: I-STEM registration failed
    INITIATED --> PENDING_VERIFICATION: instrument recorded, gateway pending or amount mismatch
    INITIATED --> SUCCESS: verified
    INITIATED --> FAILED
    INITIATED --> CANCELLED
    INITIATED --> EXPIRED: timed out
    PENDING_VERIFICATION --> SUCCESS: checker approves or gateway confirms
    PENDING_VERIFICATION --> FAILED
    PENDING_VERIFICATION --> CANCELLED
    PENDING_VERIFICATION --> EXPIRED
    SUCCESS --> [*]
    FAILED --> [*]
    CANCELLED --> [*]
    EXPIRED --> [*]
```

Status reported to I-STEM (`stat_pmt`, reference section 3.2):

| Local status | `stat_pmt` | `amount_paid` |
|---|---|---|
| PENDING_VERIFICATION | PENDING_VERIFICATION | amount of the instrument |
| SUCCESS | SUCCESS | amount payable |
| FAILED | FAILED | 0.00 |
| EXPIRED | FAILED, remarks "timed out" | 0.00 |
| CANCELLED | CANCELLED | 0.00 |

CREATED and INITIATED are internal and are not reported.

## 4. Workflows

### 4.1 Online gateway

```mermaid
sequenceDiagram
    participant U as Institution portal
    participant P as PayBridge
    participant I as I-STEM
    participant G as Gateway
    U->>P: POST /v1/payments {fbr_number, GATEWAY}
    P->>I: GET FBR
    P->>P: validate FBR, refuse if a live payment exists
    P->>I: POST save-payment-details (trans_ref_id, GATEWAY)
    P->>G: create order
    P-->>U: 201 {trans_ref_id, redirect_url}
    U->>G: payer pays
    G->>P: signed webhook {event_id, status, amount}
    P->>P: verify signature and timestamp,<br/>reject replay, compare amount
    P->>P: status change + callback queued (one transaction)
    P->>I: POST callback (stat_pmt=SUCCESS)
```

The payer's browser redirect is never treated as proof of payment. Only a signed webhook or a server-to-server status enquiry can move a payment to SUCCESS, and only if the amount and currency match the FBR.

If no notification arrives before `gateway_pending_timeout_min`, reconciliation asks the gateway for the order's status. A paid order becomes SUCCESS; otherwise the payment becomes EXPIRED and is reported as FAILED.

### 4.2 Offline and bank-assisted (maker-checker)

```mermaid
sequenceDiagram
    participant O as Operator
    participant M as Maker
    participant C as Checker
    participant P as PayBridge
    participant I as I-STEM
    O->>P: POST /v1/payments {OFFLINE, NEFT_RTGS}
    P->>I: POST save-payment-details (OFFLINE, NEFT_RTGS)
    M->>P: offline/submit {UTR, amount, date}
    P->>P: amount must equal amount payable,<br/>UTR must be unused
    P->>I: POST callback (PENDING_VERIFICATION)
    C->>P: offline/verify {approve}
    P->>P: checker must differ from maker
    P->>I: POST callback (SUCCESS or FAILED)
```

### 4.3 Institutional wallet and project grant

```mermaid
sequenceDiagram
    participant O as Operator
    participant A as Approver
    participant P as PayBridge
    participant L as Ledger
    participant I as I-STEM
    O->>P: POST /v1/payments {WALLET or GRANT, account_id}
    P->>L: balance check
    P->>I: POST save-payment-details
    A->>P: authorise
    P->>L: approver listed on account? balance sufficient?<br/>debit (compare-and-swap, idempotent)
    P->>I: POST callback (SUCCESS, fund_ref_no = ledger entry)
```

The approver must be listed on the account and must not be the person who initiated the payment. If the balance was spent between initiation and authorisation, the payment fails and I-STEM is told FAILED.

### 4.4 Zero payment

For an FBR whose `total_payable` is 0.00 the payment is registered with `payment_mode=ZERO_PAYMENT` and reported as SUCCESS at once. Requesting ZERO_PAYMENT for a non-zero FBR is refused.

### 4.5 Status callback delivery

```mermaid
flowchart TD
    A[Status change committed<br/>with outbox row] --> B{Dispatcher: row due?}
    B -- "earlier callback for the same<br/>payment still pending" --> H[Hold, keep order]
    B -- yes --> C["POST /api/payments/callback"]
    C -- "2xx" --> D[DELIVERED]
    C -- "401" --> E[Refresh token once and retry]
    E --> C
    C -- "5xx / timeout / 429" --> F{Attempts below<br/>the maximum?}
    F -- yes --> G[Back off, doubling each time, capped]
    G --> B
    F -- no --> X[DEAD, shown in reconciliation]
    C -- "other 4xx" --> X
```

A callback row is created in the same transaction as the status change, so a crash cannot leave a status change unreported or report one that was rolled back. Delivery is at-least-once; each row has a stable event identifier (`trans_ref_id:stat_pmt`).

## 5. Duplicate prevention

| Risk | Control |
|---|---|
| Two payments for one FBR | `payments.active_key` is unique and holds the FBR number while a payment is live or successful. The database rejects a second one, including under concurrent requests (tested with eight racing threads) |
| Client retries an initiation | `Idempotency-Key` header returns the original payment; reuse with a different body is refused |
| Gateway delivers a notification twice | `inbound_events` primary key `(source, event_id)` |
| Gateway sends a repeat with a new event id | The state machine sees the payment is already in that state and does nothing |
| An old notification is replayed | Timestamp is inside the signature; deliveries outside the tolerance window are rejected |
| One UTR used for two bookings | `offline_instruments` primary key `(method, reference)` |
| Wallet debited twice | `ledger_entries` unique `(account_id, ref, entry_type)`; balance update is a compare-and-swap on a version counter |
| Callback sent twice | `outbox_callbacks.event_id` is unique |

## 6. Failure handling

| Situation | Behaviour |
|---|---|
| I-STEM unreachable while fetching the FBR | Initiation fails with 502; nothing is created |
| I-STEM unreachable at `save-payment-details` | Payment is closed as FAILED locally and flagged `ISTEM_REGISTRATION_UNCONFIRMED`, because the request may have reached I-STEM. No money has moved. The caller may retry with the same idempotency key |
| Gateway order cannot be created | Payment FAILED, I-STEM told FAILED |
| Gateway reports a different amount | Held in PENDING_VERIFICATION with flag `AMOUNT_MISMATCH`; never reported as success; an administrator refunds |
| No gateway notification | Status enquiry at timeout, then SUCCESS or EXPIRED |
| Success arrives after the payment was closed | Status is not changed; flag `LATE_SUCCESS` for refund or re-booking |
| Failure arrives after success | Status is not changed; flag `CONFLICTING_NOTIFICATION` |
| I-STEM rejects a callback (4xx) | Dead-lettered; an administrator re-queues it after fixing the cause |
| Operator cancels an order the gateway already collected | Cancel refused; payment moves to SUCCESS |

## 7. Security controls

| Requirement (problem statement, section 5) | Implementation |
|---|---|
| Secure API authentication and authorisation | I-STEM: JWT from `/auth/token` in the `Token` header, refreshed before expiry and once on 401. Callers: `X-API-Key` compared against stored SHA-256 digests in constant time; five roles |
| Encrypted communication (HTTPS) | Production configuration is refused unless the I-STEM base URL is `https://`. PayBridge itself is deployed behind a TLS reverse proxy |
| Signed status callbacks or equivalent | Outbound callbacks are authenticated with the I-STEM token, as the reference specifies. Inbound gateway notifications carry HMAC-SHA256 over `timestamp.body` |
| Unique event identifiers and idempotency | See section 5 |
| Timestamp validation and replay protection | Signed timestamp, configurable tolerance (default 300 s), event de-duplication |
| Secure management of configuration and credentials | Environment variables only; secrets typed as `SecretStr` and never logged; API keys stored as digests; `.env` git-ignored |
| Error handling, logging and reconciliation | Typed errors with stable codes; audit trail table; reconciliation report |
| Separation of test and production | `PAYBRIDGE_APP_ENV`. Production refuses the mock gateway, SQLite, plain HTTP, missing credentials and unapproved payment-mode mappings |

Segregation of duties is enforced in code: a maker cannot verify their own entry, and an initiator cannot authorise their own wallet or grant debit.

## 8. Data model

| Table | Purpose |
|---|---|
| `fbr_records` | Last validated copy of each FBR |
| `payments` | One row per payment attempt |
| `payment_events` | Append-only audit trail |
| `idempotency_keys` | Initiation idempotency |
| `inbound_events` | Processed gateway notifications |
| `outbox_callbacks` | Callbacks owed to and delivered to I-STEM |
| `ledger_accounts`, `ledger_entries` | Wallets and grant ledgers |
| `offline_instruments` | UTR, DD, PO and credit-note references in use |
| `recon_runs` | Stored reconciliation reports |

Amounts are stored as fixed two-decimal strings and handled as `Decimal`; floating point is never used for money. Timestamps are stored in UTC and sent to I-STEM as `YYYY-MM-DD HH:MM:SS` in the configured zone (default Asia/Kolkata).

## 9. Adapting to an institution

**Configuration only:** I-STEM URL, paths and credentials, institution id, reference prefix, payable FBR stages, timeouts, retry policy, API users and roles, payment-mode mapping file.

**Adding a gateway.** Subclass `GatewayAdapter` (or `HmacWebhookGateway` if the gateway signs JSON with HMAC) and implement:

| Method | Purpose |
|---|---|
| `create_order(trans_ref_id, amount, currency, fbr_number)` | Open an order; return its id and the redirect URL |
| `parse_webhook(headers, body)` | Verify the gateway's signature and return a normalised `GatewayEvent`; raise `SignatureInvalid` otherwise |
| `fetch_status(order_id)` | Server-to-server status enquiry |
| `refund(order_id, amount, reason)` | Start a refund; return its reference |

Register the class in `gateways/__init__.py::build_gateway` and set `PAYBRIDGE_GATEWAY_ADAPTER`. Nothing else changes.

**Using an existing finance system for wallets or grants.** Replace the functions in `ledger.py` (`get_account`, `check_funds`, `debit`, `reverse`) with calls to that system, keeping `debit` idempotent on the payment reference.

**Database.** Any SQLAlchemy-supported server database. SQLite is for the sandbox.

## 10. Limits of this version

- Built to reference v1.0; see the assumptions table in the README.
- No adapter for a specific commercial gateway is included.
- Refunds are not reported to I-STEM because the reference defines no status for them.
- API keys are static; an institution with single sign-on should place PayBridge behind it and map identities to roles.
- The background dispatcher runs inside one API process. With several API processes, set `PAYBRIDGE_DISPATCH_INTERVAL_S=0` and run `paybridge dispatch` from one scheduler.

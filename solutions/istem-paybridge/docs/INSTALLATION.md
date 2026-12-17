# Installation and Configuration Guide

## 1. Requirements

- Python 3.10 or later
- Sandbox: nothing else (SQLite is built in)
- Production: PostgreSQL or MySQL/MariaDB, and a reverse proxy that terminates TLS

## 2. Install

```bash
git clone <URL of the repository that holds PayBridge>
cd <folder that contains pyproject.toml>
python -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -e ".[dev]"         # omit [dev] on a production host
```

Check the installation:

```bash
pytest
python scripts/sandbox_demo.py
```

## 3. Configure

Copy `.env.example` to `.env` and edit it. Every setting can also be supplied as an environment variable.

| Variable | Default | Meaning |
|---|---|---|
| `PAYBRIDGE_APP_ENV` | `sandbox` | `sandbox` or `production` |
| `PAYBRIDGE_DATABASE_URL` | `sqlite:///./paybridge.db` | SQLAlchemy URL |
| `PAYBRIDGE_TIMEZONE` | `Asia/Kolkata` | Zone for timestamps sent to I-STEM |
| `PAYBRIDGE_ISTEM_BASE_URL` | `http://127.0.0.1:8900` | I-STEM API base URL |
| `PAYBRIDGE_ISTEM_USERNAME`, `PAYBRIDGE_ISTEM_PASSWORD` | empty | API credentials issued by I-STEM |
| `PAYBRIDGE_ISTEM_TOKEN_PATH` | `/auth/token` | |
| `PAYBRIDGE_ISTEM_INITIATE_PATH` | `/api/payments/save-payment-details` | |
| `PAYBRIDGE_ISTEM_CALLBACK_PATH` | `/api/payments/callback` | |
| `PAYBRIDGE_ISTEM_FBR_PATH` | `/api/fbr/{fbr_number}` | Not given in reference v1.0; confirm with I-STEM |
| `PAYBRIDGE_ISTEM_TIMEOUT_S` | `15` | |
| `PAYBRIDGE_INSTITUTION_ID` | none | Your `cust_inst_id`; FBRs of other institutions are refused |
| `PAYBRIDGE_TRANS_REF_PREFIX` | `SBX` | Prefix of `trans_ref_id` |
| `PAYBRIDGE_PAYABLE_STAGES` | `["SLOT_ALLOCATED","EXECUTED"]` | FBR stages that may be paid |
| `PAYBRIDGE_MODE_MAPPING_FILE` | none | Overrides for the payment-mode mapping |
| `PAYBRIDGE_GATEWAY_ADAPTER` | `mock` | `mock`, `hmac`, or your adapter's name |
| `PAYBRIDGE_GATEWAY_WEBHOOK_SECRET` | empty | Shared secret for gateway notifications. Empty means every notification is refused |
| `PAYBRIDGE_WEBHOOK_TOLERANCE_S` | `300` | Accepted clock difference |
| `PAYBRIDGE_GATEWAY_PENDING_TIMEOUT_MIN` | `30` | When an unpaid gateway payment is checked and expired |
| `PAYBRIDGE_CALLBACK_MAX_ATTEMPTS` | `8` | |
| `PAYBRIDGE_CALLBACK_BACKOFF_BASE_S` | `30` | First retry delay; doubles each attempt |
| `PAYBRIDGE_CALLBACK_BACKOFF_CAP_S` | `3600` | |
| `PAYBRIDGE_DISPATCH_INTERVAL_S` | `0` | Seconds between automatic dispatches inside the API process; `0` disables |
| `PAYBRIDGE_API_KEYS` | `[]` | JSON list of API users |
| `PAYBRIDGE_LOG_LEVEL` | `INFO` | |

### API users

```bash
paybridge new-api-key ops1 operator
paybridge new-api-key cashier1 maker
paybridge new-api-key accounts1 checker
paybridge new-api-key pi.physics approver
paybridge new-api-key finance.admin admin
```

Each command prints the key once and a JSON entry containing only its SHA-256 digest. Give the key to its user and put the entries, as one JSON list, in `PAYBRIDGE_API_KEYS`.

| Role | May |
|---|---|
| operator | Retrieve FBRs, initiate and cancel payments |
| maker | Record offline instruments |
| checker | Approve or reject offline instruments |
| approver | Authorise wallet and grant debits on accounts that list them |
| admin | Everything, including refunds, reconciliation and the callback queue |

Give maker and checker to different people. The software refuses a checker who is also the maker of that entry.

### Wallet and grant accounts

```bash
paybridge add-account WAL-CIF-01 WALLET "CIF user wallet" 50000.00 --approver pi.physics
paybridge add-account GRANT-PRJ-07 GRANT "Project grant 07" 200000.00 --approver pi.physics --approver dean.rd
```

## 4. Run in the sandbox

Terminal 1, the mock I-STEM sandbox:

```bash
paybridge mock-istem --port 8900
```

Terminal 2, PayBridge (use the mock's synthetic credentials, `sandbox-api-user` / `synthetic-password-for-mock-only`, in `.env`):

```bash
paybridge init-db
paybridge serve --port 8800
```

Open `http://127.0.0.1:8800/docs` for the interactive API.

To use the I-STEM sandbox itself, set `PAYBRIDGE_ISTEM_BASE_URL` and the issued sandbox credentials. No code changes.

## 5. Deploy to production

1. **Database.** Create a database and user. Install the driver (`pip install "psycopg[binary]"` or `pip install pymysql`) and set, for example, `PAYBRIDGE_DATABASE_URL=postgresql+psycopg://paybridge:<password>@db.internal/paybridge`. Tables are created on first start.
2. **Gateway adapter.** Implement and register the adapter for the institution's gateway (ARCHITECTURE.md, section 9). Set `PAYBRIDGE_GATEWAY_ADAPTER` and the webhook secret.
3. **Payment-mode mapping.** If wallet or grant settlement is used, obtain I-STEM's approval of the mapping, record it in a mapping file with `"approved": true`, and set `PAYBRIDGE_MODE_MAPPING_FILE`.
4. **Environment.** Set `PAYBRIDGE_APP_ENV=production`, the production I-STEM URL (HTTPS) and credentials, `PAYBRIDGE_INSTITUTION_ID`, and a production `PAYBRIDGE_TRANS_REF_PREFIX`. Start-up fails with an explanation if the mock gateway, SQLite, plain HTTP or empty credentials are configured.
5. **Service.** Run under a process manager, bound to localhost:

   ```ini
   # /etc/systemd/system/paybridge.service
   [Unit]
   Description=I-STEM PayBridge
   After=network.target

   [Service]
   User=paybridge
   WorkingDirectory=/opt/paybridge
   EnvironmentFile=/etc/paybridge/paybridge.env
   ExecStart=/opt/paybridge/.venv/bin/paybridge serve --host 127.0.0.1 --port 8800
   Restart=on-failure

   [Install]
   WantedBy=multi-user.target
   ```

   Keep `/etc/paybridge/paybridge.env` readable only by the service user (`chmod 600`).
6. **TLS.** Publish through a reverse proxy (nginx, Apache, IIS) with a valid certificate. Expose only `/v1/webhooks/gateway` to the gateway's addresses; keep the rest on the institution's network.
7. **Schedules.**

   ```cron
   * * * * *   paybridge dispatch  >> /var/log/paybridge/dispatch.log 2>&1
   30 6 * * *  paybridge reconcile --settlement /data/settlement/latest.csv >> /var/log/paybridge/recon.log 2>&1
   ```

   Alternatively set `PAYBRIDGE_DISPATCH_INTERVAL_S=15` when a single API process is running. `paybridge reconcile` exits with status 2 when the report is not clean, so the scheduler can alert.
8. **Clock.** Keep the host on NTP. Notification timestamps are checked against the local clock.
9. **Backups.** Back up the database daily. It is the institution's record of every payment and audit event.

## 6. Go-live checklist

- [ ] `PAYBRIDGE_APP_ENV=production` and the service starts without a configuration error
- [ ] I-STEM production credentials stored only in the environment file
- [ ] FBR retrieval path and `save-payment-details` fields confirmed with I-STEM
- [ ] Gateway adapter tested in the gateway's own test mode, including a failed payment, a refund and a status enquiry
- [ ] Webhook secret set and different from any test value
- [ ] Maker, checker, approver and admin keys issued to different people
- [ ] Dispatch and reconciliation schedules running; alert on a non-clean report
- [ ] Database backups verified by a restore
- [ ] Institution's own security assessment and approval completed

## 7. Upgrade and removal

Upgrade: stop the service, back up the database, `git pull`, `pip install -e .`, start the service. Removal: stop and disable the service, archive the database according to the institution's retention policy, delete the installation directory.

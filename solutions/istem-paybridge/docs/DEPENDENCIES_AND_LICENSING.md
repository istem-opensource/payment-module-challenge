# Dependencies and Licensing

## Licence of this contribution

I-STEM PayBridge is offered under the **GNU General Public License, version 3 or later** (SPDX: `GPL-3.0-or-later`), the licence of this repository. The licence text is the `LICENSE` file at the repository root.

The contributor has the authority to share this code. It contains no code copied from third-party projects; third-party software is used only as installed dependencies, listed below.

## Technology stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.10+ | Widely available at Indian academic institutions; readable for audit |
| HTTP API | FastAPI on Uvicorn | Request validation and an OpenAPI document generated from the code |
| HTTP client | httpx | Timeouts and connection reuse for the I-STEM API |
| Persistence | SQLAlchemy 2 | One code base for SQLite, PostgreSQL and MySQL/MariaDB |
| Configuration | pydantic-settings | Typed settings from the environment; secret types that do not print |
| Cryptography | Python standard library (`hmac`, `hashlib`, `secrets`) | No third-party cryptographic code in the module |

## Runtime dependencies

| Package | Minimum | Version tested | Licence |
|---|---|---|---|
| fastapi | 0.110 | 0.165.0 | MIT |
| uvicorn | 0.29 | 0.55.0 | BSD-3-Clause |
| httpx | 0.27 | 0.29.0 | BSD-3-Clause |
| SQLAlchemy | 2.0 | 2.1.9 | MIT |
| pydantic | 2.6 | 2.14.4 | MIT |
| pydantic-settings | 2.2 | 2.16.3 | MIT |
| python-multipart | 0.0.9 | 0.0.34 | Apache-2.0 |

FastAPI brings in Starlette (BSD-3-Clause, tested at 1.10.0). The full transitive set installed on a host can be listed with `pip list` and its licences with `pip-licenses`.

## Development and sandbox-only dependencies

| Package | Version tested | Licence | Used for |
|---|---|---|---|
| pytest | 9.2.0 | MIT | Test suite |
| PyJWT | 2.15.1 | MIT | Token issuing inside the mock I-STEM sandbox |

These are not needed on a production host.

## Optional, chosen by the institution

| Purpose | Package | Licence |
|---|---|---|
| PostgreSQL driver | psycopg | LGPL-3.0 |
| MySQL/MariaDB driver | PyMySQL | MIT |
| Gateway SDK | As supplied by the institution's gateway | Check the SDK's terms |

## Compatibility

MIT, BSD-3-Clause and Apache-2.0 are permissive licences that the Free Software Foundation lists as compatible with GPL version 3. LGPL-3.0 libraries may be used by GPL-3.0 software. An institution adding a gateway SDK must check that SDK's licence itself.

Licence identifiers above were read from each package's metadata as installed for the recorded test run.

## External services

| Service | Use | Credentials |
|---|---|---|
| I-STEM API | FBR retrieval, payment registration, status callback | Issued by I-STEM to the institution; supplied through the environment |
| Institution's payment gateway | Orders, notifications, status enquiry, refunds | Issued by the gateway; supplied through the environment |

No telemetry or other third-party service is contacted.

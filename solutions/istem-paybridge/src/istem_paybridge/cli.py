"""Command line entry point: `paybridge <command>`."""
from __future__ import annotations

import argparse
import json
import secrets
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="paybridge", description="I-STEM PayBridge")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the PayBridge API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8800)

    mock = sub.add_parser("mock-istem", help="run the bundled mock of the I-STEM sandbox")
    mock.add_argument("--host", default="127.0.0.1")
    mock.add_argument("--port", type=int, default=8900)

    sub.add_parser("init-db", help="create the database tables")
    sub.add_parser("dispatch", help="send due status callbacks to I-STEM once")

    recon = sub.add_parser("reconcile", help="run reconciliation and print the report")
    recon.add_argument("--settlement", help="gateway settlement CSV")
    recon.add_argument("--actor", default="cli")

    key = sub.add_parser("new-api-key", help="generate an API key and its config entry")
    key.add_argument("user")
    key.add_argument("roles", nargs="+")

    acct = sub.add_parser("add-account", help="create a wallet or grant ledger account")
    acct.add_argument("account_id")
    acct.add_argument("kind", choices=["WALLET", "GRANT"])
    acct.add_argument("name")
    acct.add_argument("balance")
    acct.add_argument("--approver", action="append", default=[], required=True)

    args = parser.parse_args(argv)

    if args.command == "new-api-key":
        from .config import ROLES, hash_api_key
        unknown = set(args.roles) - ROLES
        if unknown:
            parser.error(f"unknown roles: {sorted(unknown)} (valid: {sorted(ROLES)})")
        api_key = secrets.token_urlsafe(32)
        print("API key (give to the caller once; it is not stored):")
        print(f"  {api_key}")
        print("Entry for PAYBRIDGE_API_KEYS:")
        print("  " + json.dumps({"user": args.user, "roles": args.roles,
                                 "key_sha256": hash_api_key(api_key)}))
        return 0

    if args.command == "mock-istem":
        import uvicorn
        from .sandbox.mock_istem import create_mock_istem
        uvicorn.run(create_mock_istem(), host=args.host, port=args.port, log_level="warning")
        return 0

    from .app_factory import build_container
    c = build_container()

    if args.command == "serve":
        import uvicorn
        from .api import create_app
        uvicorn.run(create_app(c), host=args.host, port=args.port)
    elif args.command == "init-db":
        print("database ready:", c.settings.database_url.split("@")[-1])
    elif args.command == "dispatch":
        print(json.dumps(c.dispatcher.dispatch_due(), indent=2))
    elif args.command == "reconcile":
        from .reconciliation import parse_settlement_csv, run_reconciliation
        rows = None
        if args.settlement:
            rows = parse_settlement_csv(Path(args.settlement).read_text(encoding="utf-8"))
        report = run_reconciliation(c.service, c.dispatcher, args.actor, rows)
        print(json.dumps(report, indent=2))
        return 0 if report["clean"] else 2
    elif args.command == "add-account":
        from .db import LedgerAccount
        from .util import money_str
        with c.session_factory.begin() as session:
            session.add(LedgerAccount(account_id=args.account_id, kind=args.kind, name=args.name,
                                      balance=money_str(args.balance), currency=c.settings.currency,
                                      approvers=args.approver))
        print(f"created {args.kind} account {args.account_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Sandbox demonstration.

Starts two real HTTP servers on localhost:
  * the bundled mock of the I-STEM sandbox (Sandbox API and FBR Schema Reference v1.0)
  * the PayBridge API, with the mock payment gateway
and drives every payment mode and failure path through the public HTTP API.
All data and credentials are synthetic and generated for this run only.

    python scripts/sandbox_demo.py
"""
from __future__ import annotations

import json
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from istem_paybridge.api import create_app
from istem_paybridge.app_factory import build_container
from istem_paybridge.config import Settings, hash_api_key
from istem_paybridge.db import LedgerAccount
from istem_paybridge.sandbox.mock_istem import (SANDBOX_PASSWORD, SANDBOX_USERNAME,
                                                MockIstemState, create_mock_istem)

ISTEM_PORT, BRIDGE_PORT = 8900, 8800
failures: list[str] = []


def serve(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    return server


def title(text: str) -> None:
    print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def show(label: str, resp: httpx.Response, *fields: str) -> dict:
    body = resp.json()
    picked = {f: body.get(f) for f in fields} if fields and isinstance(body, dict) else body
    print(f"  {label}\n    HTTP {resp.status_code}  {json.dumps(picked)}")
    return body


def expect(condition: bool, what: str) -> None:
    print(f"    [{'PASS' if condition else 'FAIL'}] {what}")
    if not condition:
        failures.append(what)


def main() -> int:
    workdir = Path(tempfile.mkdtemp(prefix="paybridge-demo-"))
    users = {"ops1": ["operator"], "maker1": ["maker"], "checker1": ["checker"],
             "pi1": ["approver"], "admin1": ["admin"]}
    keys = {u: secrets.token_urlsafe(24) for u in users}
    webhook_secret = secrets.token_hex(24)
    settings = Settings(
        _env_file=None, app_env="sandbox", database_url=f"sqlite:///{workdir / 'demo.db'}",
        istem_base_url=f"http://127.0.0.1:{ISTEM_PORT}", istem_username=SANDBOX_USERNAME,
        istem_password=SANDBOX_PASSWORD, institution_id=42, gateway_webhook_secret=webhook_secret,
        gateway_pending_timeout_min=0,  # shortened so the timeout path can be shown
        callback_backoff_base_s=1, log_level="WARNING",
        api_keys=json.dumps([{"user": u, "roles": r, "key_sha256": hash_api_key(keys[u])}
                             for u, r in users.items()]))
    istem_state = MockIstemState()
    container = build_container(settings)
    with container.session_factory.begin() as s:
        s.add(LedgerAccount(account_id="WAL-CIF-01", kind="WALLET", name="Synthetic user wallet",
                            balance="5000.00", approvers=["pi1"]))
        s.add(LedgerAccount(account_id="GRANT-SYN-07", kind="GRANT", name="Synthetic project grant",
                            balance="1500.00", approvers=["pi1"]))
    servers = [serve(create_mock_istem(istem_state), ISTEM_PORT),
               serve(create_app(container), BRIDGE_PORT)]
    gateway = container.gateway  # the mock gateway: lets the demo play the bank's part
    api = httpx.Client(base_url=f"http://127.0.0.1:{BRIDGE_PORT}", timeout=20)
    H = lambda user: {"X-API-Key": keys[user]}  # noqa: E731

    def initiate(fbr, channel, **body):
        return api.post("/v1/payments", headers=H("ops1"),
                        json={"fbr_number": fbr, "channel": channel, **body})

    def gateway_says(order_id, status, **kw):
        headers, body = gateway.build_notification(order_id, status, **kw)
        return api.post("/v1/webhooks/gateway", content=body, headers=headers)

    def dispatch():
        return api.post("/v1/callbacks/dispatch", headers=H("admin1")).json()

    print("I-STEM PayBridge sandbox demonstration")
    print(f"mock I-STEM sandbox : http://127.0.0.1:{ISTEM_PORT}")
    print(f"PayBridge API       : http://127.0.0.1:{BRIDGE_PORT}   (OpenAPI at /docs)")

    title("1. FBR retrieval and validation")
    b = show("GET /v1/fbr/9999000123", api.get("/v1/fbr/9999000123", headers=H("ops1")))
    expect(b["fbr"]["total_payable"] == "1180.00", "sample FBR retrieved; total payable 1180.00")
    for fbr, why in [("9999000301", "cancelled booking"), ("9999000303", "total != base + GST"),
                     ("9999000304", "another institution's booking")]:
        r = api.get(f"/v1/fbr/{fbr}", headers=H("ops1"))
        print(f"  GET /v1/fbr/{fbr}\n    HTTP {r.status_code}  {r.json()['details']['problems']}")
        expect(r.status_code == 422, f"refused: {why}")

    title("2. Online gateway payment: success")
    p = show("POST /v1/payments (GATEWAY)", initiate("9999000123", "GATEWAY"),
             "trans_ref_id", "status", "amount", "redirect_url")
    ref_ok = p["trans_ref_id"]
    show("signed gateway notification: SUCCESS",
         gateway_says(p["gateway_order_id"], "SUCCESS", bank_ref="SBXBANK0000123"))
    print(f"  callback dispatch: {dispatch()}")
    expect(istem_state.latest_status(ref_ok) == "SUCCESS", "I-STEM received stat_pmt=SUCCESS")

    title("3. Gateway failure, then the same FBR paid by NEFT with maker-checker")
    p = initiate("9999000124", "GATEWAY").json()
    show("signed gateway notification: FAILED", gateway_says(p["gateway_order_id"], "FAILED"))
    dispatch()
    expect(istem_state.latest_status(p["trans_ref_id"]) == "FAILED", "I-STEM received stat_pmt=FAILED")
    q = show("POST /v1/payments (OFFLINE / NEFT_RTGS)",
             initiate("9999000124", "OFFLINE", payment_method="NEFT_RTGS"), "trans_ref_id", "status")
    ref_neft = q["trans_ref_id"]
    show("maker records the UTR", api.post(
        f"/v1/payments/{ref_neft}/offline/submit", headers=H("maker1"),
        json={"reference": "SBXUTR0000000042", "amount": "1180.00"}), "status", "maker")
    dispatch()
    expect(istem_state.latest_status(ref_neft) == "PENDING_VERIFICATION",
           "before the checker acts, I-STEM sees PENDING_VERIFICATION, not SUCCESS")
    show("checker approves", api.post(
        f"/v1/payments/{ref_neft}/offline/verify", headers=H("checker1"),
        json={"approve": True}), "status", "checker", "fund_ref_no")
    dispatch()
    expect(istem_state.latest_status(ref_neft) == "SUCCESS", "I-STEM received stat_pmt=SUCCESS")

    title("4. Duplicate and forged traffic")
    r = show("second payment for an FBR that is already paid", initiate("9999000123", "GATEWAY"),
             "error", "message")
    expect(r["error"] == "conflict", "duplicate payment refused (HTTP 409)")
    p = initiate("9999000125", "GATEWAY").json()
    a = gateway_says(p["gateway_order_id"], "SUCCESS", event_id="evt_demo_1", bank_ref="SBXBANK0000125")
    b = gateway_says(p["gateway_order_id"], "SUCCESS", event_id="evt_demo_1", bank_ref="SBXBANK0000125")
    print(f"  same notification delivered twice -> {a.json()['outcome']}, {b.json()['outcome']}")
    dispatch()
    n = len([c for c in istem_state.callbacks if c["trans_ref_id"] == p["trans_ref_id"]])
    expect(b.json()["outcome"] == "duplicate_event" and n == 1, "processed once; one callback sent")
    p2 = initiate("9999000126", "GATEWAY").json()
    headers, body = gateway.build_notification(p2["gateway_order_id"], "SUCCESS")
    headers["X-PayBridge-Signature"] = "0" * 64
    forged = api.post("/v1/webhooks/gateway", content=body, headers=headers)
    old = gateway_says(p2["gateway_order_id"], "SUCCESS", timestamp=int(time.time()) - 3600)
    print(f"  forged signature -> HTTP {forged.status_code}; hour-old replay -> HTTP {old.status_code}")
    still = api.get(f"/v1/payments/{p2['trans_ref_id']}", headers=H("ops1")).json()["status"]
    expect(forged.status_code == 401 and old.status_code == 401 and still == "INITIATED",
           "forged and replayed notifications rejected; payment unchanged")
    ref_timeout = p2["trans_ref_id"]

    title("5. Institutional wallet and project grant")
    w = show("POST /v1/payments (WALLET)", initiate("9999000127", "WALLET", account_id="WAL-CIF-01"),
             "trans_ref_id", "status", "istem_payment_mode", "istem_payment_method")
    show("approver authorises the debit",
         api.post(f"/v1/payments/{w['trans_ref_id']}/authorise", headers=H("pi1")),
         "status", "authorised_by", "fund_ref_no")
    bal = api.get("/v1/accounts/WAL-CIF-01", headers=H("ops1")).json()["balance"]
    expect(bal == "3820.00", f"wallet debited once: 5000.00 -> {bal}")
    g = initiate("9999000128", "GRANT", account_id="GRANT-SYN-07").json()
    api.post(f"/v1/payments/{g['trans_ref_id']}/authorise", headers=H("pi1"))
    r = show("second grant payment exceeds the remaining balance",
             initiate("9999000129", "GRANT", account_id="GRANT-SYN-07"), "error", "details")
    expect(r["error"] == "insufficient_funds", "refused before anything was registered")
    dispatch()

    title("6. Zero payment")
    z = show("POST /v1/payments (ZERO_PAYMENT)", initiate("9999000202", "ZERO_PAYMENT"),
             "trans_ref_id", "status", "amount")
    dispatch()
    expect(istem_state.latest_status(z["trans_ref_id"]) == "SUCCESS", "reported as SUCCESS, amount 0.00")

    title("7. I-STEM unavailable while a status is being reported")
    p = initiate("9999000130", "GATEWAY").json()
    gateway_says(p["gateway_order_id"], "SUCCESS", bank_ref="SBXBANK0000130")
    istem_state.fail_next["callback"] = 2
    print(f"  dispatch during outage : {dispatch()}")
    time.sleep(1.2)
    print(f"  dispatch during outage : {dispatch()}")
    time.sleep(2.2)
    print(f"  dispatch after recovery: {dispatch()}")
    row = api.get(f"/v1/payments/{p['trans_ref_id']}/callbacks", headers=H("ops1")).json()[0]
    expect(row["state"] == "DELIVERED" and row["attempts"] == 3,
           f"delivered on attempt {row['attempts']} after two HTTP 503 responses")

    title("8. Reconciliation (also expires the payment abandoned in step 4)")
    settlement = "\n".join([
        "trans_ref_id,amount,status,bank_ref",
        f"{ref_ok},1180.00,SUCCESS,SBXBANK0000123",
        f"{p['trans_ref_id']},1180.00,SUCCESS,SBXBANK0000130",
        "SBX00000009999,500.00,SUCCESS,SBXBANK0009999",
    ])
    report = api.post("/v1/reconciliation/run", headers=H("admin1"),
                      json={"settlement_csv": settlement}).json()
    print(json.dumps({k: report[k] for k in ("stale_gateway_payments", "gateway_settlement",
                                             "totals", "needs_review", "clean")}, indent=2))
    expect(report["stale_gateway_payments"]["expired"] == 1, "abandoned gateway payment expired")
    dispatch()
    expect(istem_state.latest_status(ref_timeout) == "FAILED", "timeout reported to I-STEM as FAILED")
    expect(len(report["gateway_settlement"]["matched"]) == 2, "two settlement lines matched")
    expect(len(report["gateway_settlement"]["missing_locally"]) == 1,
           "settlement line unknown to the institution reported")
    expect(len(report["gateway_settlement"]["missing_in_settlement"]) == 1,
           "successful payment absent from the settlement file reported")

    title("What the mock I-STEM sandbox received on POST /api/payments/callback")
    print(f"  {'trans_ref_id':<16}{'stat_pmt':<22}{'amount_paid':<13}{'fund_ref_no':<26}fbr_number")
    for cb in istem_state.callbacks:
        print(f"  {cb['trans_ref_id']:<16}{cb['stat_pmt']:<22}{cb['amount_paid']:<13}"
              f"{cb['fund_ref_no']:<26}{cb['fbr_number']}")
    print("\n  One callback in full (form fields as sent):")
    print("  " + json.dumps(istem_state.callbacks[0], indent=2).replace("\n", "\n  "))

    title("Audit trail of the NEFT payment")
    for e in api.get(f"/v1/payments/{ref_neft}/history", headers=H("ops1")).json():
        print(f"  {e['at']}  {e['actor']:<10} {e['action']:<14} "
              f"{e['from_status'] or '-':<21}-> {e['to_status'] or '-'}")

    for server in servers:
        server.should_exit = True
    print(f"\nRESULT: {'ALL CHECKS PASSED' if not failures else 'FAILED: ' + '; '.join(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

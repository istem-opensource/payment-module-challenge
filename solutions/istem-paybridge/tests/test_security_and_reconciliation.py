"""Requirements: secure API authentication, configuration safety, reconciliation."""
import logging

import pytest
from pydantic import ValidationError

from istem_paybridge import security
from istem_paybridge.errors import SignatureInvalid, ValidationFailed
from istem_paybridge.reconciliation import parse_settlement_csv
from istem_paybridge.sandbox.mock_istem import SANDBOX_PASSWORD

from conftest import FBR, Env, make_settings


# ------------------------------------------------------------------ security
def test_api_requires_a_known_key(env):
    assert env.api.get("/v1/payments").status_code == 401
    assert env.api.get("/v1/payments", headers={"X-API-Key": "guess"}).status_code == 401
    assert env.api.get("/health").status_code == 200


def test_roles_gate_sensitive_operations(env):
    assert env.initiate(user="maker1").status_code == 403
    assert env.api.post("/v1/reconciliation/run", headers=env.h("ops1"), json={}).status_code == 403
    assert env.api.post("/v1/callbacks/dispatch", headers=env.h("ops1")).status_code == 403
    p = env.initiate().json()
    r = env.api.post(f"/v1/payments/{p['trans_ref_id']}/refund", headers=env.h("ops1"),
                     json={"reason": "not allowed"})
    assert r.status_code == 403


def test_production_refuses_unsafe_configuration():
    with pytest.raises(ValidationError) as exc:
        make_settings(app_env="production")
    text = str(exc.value)
    for needle in ("HTTPS", "mock gateway", "SQLite"):
        assert needle in text
    ok = make_settings(app_env="production", istem_base_url="https://istem.example.invalid",
                       gateway_adapter="hmac", database_url="postgresql://db.example.invalid/pb")
    assert ok.app_env == "production"


def test_secrets_are_not_exposed_by_settings_or_logs(env, caplog):
    assert SANDBOX_PASSWORD not in repr(env.settings)
    assert "test-webhook-secret" not in repr(env.settings)
    with caplog.at_level(logging.DEBUG):
        p = env.initiate().json()
        env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
        env.dispatch()
    token = env.c.istem._token
    assert token and token not in caplog.text
    assert SANDBOX_PASSWORD not in caplog.text and "test-webhook-secret" not in caplog.text


def test_webhooks_are_refused_when_no_secret_is_configured():
    with pytest.raises(SignatureInvalid):
        security.verify("", b"{}", "1", "ab", 300)


def test_token_is_sent_in_the_token_header(env):
    seen = {}
    original = env.istem_http.request

    def spy(method, url, **kw):
        seen[url] = kw.get("headers", {})
        return original(method, url, **kw)
    env.istem_http.request = spy
    env.initiate()
    assert seen["/api/payments/save-payment-details"]["Token"].count(".") == 2  # a JWT


# ------------------------------------------------------------ reconciliation
def test_clean_reconciliation(env):
    p = env.initiate().json()
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    csv = f"trans_ref_id,amount,status,bank_ref\n{p['trans_ref_id']},1180.00,SUCCESS,B1\n"
    r = env.api.post("/v1/reconciliation/run", headers=env.h("admin1"), json={"settlement_csv": csv})
    report = r.json()
    assert report["clean"] is True
    assert report["callback_dispatch"]["delivered"] == 1  # reconciliation also flushes callbacks
    assert [m["trans_ref_id"] for m in report["gateway_settlement"]["matched"]] == [p["trans_ref_id"]]
    assert report["totals"]["GATEWAY:SUCCESS"] == {"count": 1, "amount": "1180.00"}
    assert report["success_not_yet_acknowledged_by_istem"] == []


def test_reconciliation_surfaces_every_exception(env):
    ok = env.initiate("9999000123").json()
    env.notify(ok["gateway_order_id"], "SUCCESS", bank_ref="B1")
    short = env.initiate("9999000124").json()
    env.notify(short["gateway_order_id"], "SUCCESS", bank_ref="B2")
    unsettled = env.initiate("9999000125").json()
    env.notify(unsettled["gateway_order_id"], "SUCCESS", bank_ref="B3")
    lost = env.initiate("9999000126").json()
    env.notify(lost["gateway_order_id"], "FAILED")
    refunded = env.initiate("9999000127").json()
    env.notify(refunded["gateway_order_id"], "SUCCESS", bank_ref="B5")
    env.api.post(f"/v1/payments/{refunded['trans_ref_id']}/refund", headers=env.h("admin1"),
                 json={"reason": "duplicate booking"})

    csv = "\n".join([
        "trans_ref_id,amount,status,bank_ref",
        f"{ok['trans_ref_id']},1180.00,SUCCESS,B1",
        f"{short['trans_ref_id']},1080.00,SUCCESS,B2",      # bank settled a different amount
        f"{lost['trans_ref_id']},1180.00,SUCCESS,B4",       # bank has money we recorded as failed
        f"{refunded['trans_ref_id']},1180.00,SUCCESS,B5",
        "SBX00000009999,500.00,SUCCESS,B9",                  # not ours
    ])
    report = env.api.post("/v1/reconciliation/run", headers=env.h("admin1"),
                          json={"settlement_csv": csv}).json()
    s = report["gateway_settlement"]
    assert report["clean"] is False
    assert [x["trans_ref_id"] for x in s["amount_mismatch"]] == [short["trans_ref_id"]]
    assert [x["trans_ref_id"] for x in s["status_mismatch"]] == [lost["trans_ref_id"]]
    assert [x["trans_ref_id"] for x in s["missing_locally"]] == ["SBX00000009999"]
    assert [x["trans_ref_id"] for x in s["missing_in_settlement"]] == [unsettled["trans_ref_id"]]
    flags = {x["trans_ref_id"]: x["review_flag"] for x in report["needs_review"]}
    assert flags == {short["trans_ref_id"]: "SETTLEMENT_AMOUNT_MISMATCH",
                     lost["trans_ref_id"]: "LATE_SUCCESS"}
    assert report["refunds_not_reportable_to_istem"][0]["trans_ref_id"] == refunded["trans_ref_id"]


def test_reconciliation_lists_undelivered_and_orphaned_items(env):
    p = env.initiate().json()
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    env.istem.fail_next["callback"] = 1
    env.gateway.orders["MOCKORD-GHOST"] = {"trans_ref_id": "SBX99999999999", "amount": "10.00",
                                           "currency": "INR", "status": "PENDING", "bank_ref": None}
    ghost = env.notify("MOCKORD-GHOST", "SUCCESS").json()
    report = env.api.post("/v1/reconciliation/run", headers=env.h("admin1"), json={}).json()
    assert report["success_not_yet_acknowledged_by_istem"] == [p["trans_ref_id"]]
    assert report["callbacks"]["pending"] == [f"{p['trans_ref_id']}:SUCCESS"]
    assert report["orphan_gateway_notifications"] == [ghost["event_id"]]
    assert report["clean"] is False


def test_settlement_file_errors_are_explained():
    with pytest.raises(ValidationFailed, match="lacks columns"):
        parse_settlement_csv("ref,amt\nA,1\n")
    with pytest.raises(ValidationFailed, match="line 2"):
        parse_settlement_csv("trans_ref_id,amount,status\nSBX1,abc,SUCCESS\n")
    rows = parse_settlement_csv("﻿trans_ref_id,amount,status\nSBX1, 10 ,success\n")
    assert rows[0]["status"] == "SUCCESS" and str(rows[0]["amount"]) == "10.00"

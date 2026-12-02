"""Requirement: reliable, authenticated status communication to I-STEM."""
from datetime import timedelta

from istem_paybridge.util import utcnow

from conftest import Env


def paid(env, fbr="9999000123"):
    p = env.initiate(fbr).json()
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    return p["trans_ref_id"]


def test_callback_survives_an_istem_outage(env):
    ref = paid(env)
    env.istem.fail_next["callback"] = 2
    now = utcnow()
    assert env.dispatch(now)["retry_scheduled"] == 1
    assert env.dispatch(now) == {"delivered": 0, "retry_scheduled": 0, "dead": 0, "held_for_order": 0}
    assert env.dispatch(now + timedelta(seconds=31))["retry_scheduled"] == 1  # 2nd failure
    assert env.dispatch(now + timedelta(seconds=31 + 61))["delivered"] == 1
    (row,) = env.api.get(f"/v1/payments/{ref}/callbacks", headers=env.h("ops1")).json()
    assert row["state"] == "DELIVERED" and row["attempts"] == 3
    assert env.istem.latest_status(ref) == "SUCCESS"
    assert len(env.istem_callbacks(ref)) == 1


def test_expired_token_is_refreshed_once(env):
    ref = paid(env)
    env.istem.revoked.add(env.c.istem._token)
    assert env.dispatch()["delivered"] == 1
    assert [r for r in env.istem.requests if r[1] == "/auth/token"].__len__() == 2
    assert env.istem.latest_status(ref) == "SUCCESS"


def test_wrong_credentials_do_not_loop():
    env = Env(istem_password="wrong")
    r = env.initiate()
    assert r.status_code == 502 and r.json()["error"] == "istem_auth_failed"
    assert len([x for x in env.istem.requests if x[1] == "/auth/token"]) == 1


def test_rejected_callback_is_dead_lettered_and_can_be_requeued(env):
    ref = paid(env)
    registration = env.istem.payments.pop(ref)  # I-STEM "forgets" the transaction
    assert env.dispatch()["dead"] == 1
    (row,) = env.api.get("/v1/callbacks?state=DEAD", headers=env.h("admin1")).json()
    assert row["response_code"] == 404

    env.istem.payments[ref] = registration  # cause fixed
    r = env.api.post(f"/v1/callbacks/{row['event_id']}/requeue", headers=env.h("admin1"))
    assert r.json()["state"] == "PENDING"
    assert env.dispatch()["delivered"] == 1


def test_callback_is_abandoned_after_max_attempts():
    env = Env(callback_max_attempts=3, callback_backoff_base_s=1)
    paid(env)
    env.istem.fail_next["callback"] = 99
    now = utcnow()
    outcomes = [env.dispatch(now + timedelta(seconds=10 * i)) for i in range(3)]
    assert [o["retry_scheduled"] for o in outcomes] == [1, 1, 0] and outcomes[2]["dead"] == 1


def test_later_status_waits_for_earlier_one(env):
    p = env.initiate(channel="OFFLINE", payment_method="NEFT_RTGS").json()
    ref = p["trans_ref_id"]
    env.api.post(f"/v1/payments/{ref}/offline/submit", headers=env.h("maker1"),
                 json={"reference": "UTR1", "amount": "1180.00"})
    env.istem.fail_next["callback"] = 1
    now = utcnow()
    env.dispatch(now)  # PENDING_VERIFICATION fails once and backs off
    env.api.post(f"/v1/payments/{ref}/offline/verify", headers=env.h("checker1"),
                 json={"approve": True})
    assert env.dispatch(now + timedelta(seconds=1))["held_for_order"] == 1  # SUCCESS must wait
    assert env.istem_callbacks(ref) == []
    env.dispatch(now + timedelta(seconds=31))
    env.dispatch(now + timedelta(seconds=32))
    assert [cb["stat_pmt"] for cb in env.istem_callbacks(ref)] == ["PENDING_VERIFICATION", "SUCCESS"]


def test_istem_outage_at_initiation_fails_cleanly(env):
    env.istem.fail_next["initiate"] = 1
    r = env.initiate(idem="req-9")
    assert r.status_code == 502 and r.json()["error"] == "istem_unavailable"
    (failed,) = env.api.get("/v1/payments", headers=env.h("ops1")).json()
    assert failed["status"] == "FAILED" and failed["status_reason"] == "ISTEM_REGISTRATION_FAILED"
    assert failed["review_flag"] == "ISTEM_REGISTRATION_UNCONFIRMED"
    assert env.c.dispatcher.list() == []  # nothing reported for an unregistered payment
    retry = env.initiate(idem="req-9")  # same key may be retried
    assert retry.status_code == 201 and retry.json()["trans_ref_id"] != failed["trans_ref_id"]


def test_gateway_order_failure_is_reported_as_failed(env):
    def boom(*a, **k):
        raise RuntimeError("gateway unreachable")
    env.gateway.create_order = boom
    r = env.initiate()
    assert r.status_code == 201 and r.json()["status"] == "FAILED"
    env.dispatch()
    assert env.istem.latest_status(r.json()["trans_ref_id"]) == "FAILED"


def test_callback_time_and_form_encoding(env):
    ref = paid(env)
    env.dispatch()
    (cb,) = env.istem_callbacks(ref)
    import re
    for key in ("callback_time", "status_updated_at", "transaction_date"):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", cb[key]), key

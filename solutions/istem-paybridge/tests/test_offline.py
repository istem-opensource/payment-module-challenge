"""Requirement: offline and bank-assisted payments with maker-checker verification."""
import pytest

from conftest import FBR


def start(env, method="NEFT_RTGS", fbr=FBR):
    r = env.initiate(fbr, "OFFLINE", payment_method=method)
    assert r.status_code == 201, r.text
    return r.json()


def submit(env, ref, user="maker1", reference="UTR0000000001", amount="1180.00"):
    return env.api.post(f"/v1/payments/{ref}/offline/submit", headers=env.h(user),
                        json={"reference": reference, "amount": amount,
                              "instrument_date": "2026-11-25 11:32:01"})


def verify(env, ref, user="checker1", approve=True, remarks=None):
    return env.api.post(f"/v1/payments/{ref}/offline/verify", headers=env.h(user),
                        json={"approve": approve, "remarks": remarks})


def test_neft_payment_needs_maker_then_checker(env):
    p = start(env)
    registered = env.istem.payments[p["trans_ref_id"]]
    assert (registered["payment_mode"], registered["payment_method"]) == ("OFFLINE", "NEFT_RTGS")

    r = submit(env, p["trans_ref_id"])
    assert r.status_code == 200 and r.json()["status"] == "PENDING_VERIFICATION"
    env.dispatch()
    assert env.istem.latest_status(p["trans_ref_id"]) == "PENDING_VERIFICATION"  # not yet success

    r = verify(env, p["trans_ref_id"])
    assert r.json()["status"] == "SUCCESS" and r.json()["checker"] == "checker1"
    env.dispatch()
    final = env.istem_callbacks(p["trans_ref_id"])[-1]
    assert (final["stat_pmt"], final["fund_ref_no"]) == ("SUCCESS", "UTR0000000001")
    assert final["transaction_date"] == "2026-11-25 11:32:01"
    assert final["status_updated_by"] == "checker1"


@pytest.mark.parametrize("method", ["DEMAND_DRAFT", "PURCHASE_ORDER", "CREDIT_NOTE"])
def test_other_approved_offline_methods(env, method):
    p = start(env, method)
    submit(env, p["trans_ref_id"], reference=f"{method}-0001")
    assert verify(env, p["trans_ref_id"]).json()["status"] == "SUCCESS"
    assert env.istem.payments[p["trans_ref_id"]]["payment_method"] == method


def test_maker_cannot_verify_own_entry(env):
    p = start(env)
    submit(env, p["trans_ref_id"], user="both1")
    r = verify(env, p["trans_ref_id"], user="both1")
    assert r.status_code == 403 and "maker-checker" in r.json()["message"]
    assert env.payment(p["trans_ref_id"])["status"] == "PENDING_VERIFICATION"


def test_roles_are_enforced(env):
    p = start(env)
    assert submit(env, p["trans_ref_id"], user="ops1").status_code == 403
    submit(env, p["trans_ref_id"])
    assert verify(env, p["trans_ref_id"], user="maker1").status_code == 403


def test_success_cannot_be_reported_without_an_instrument(env):
    p = start(env)
    assert verify(env, p["trans_ref_id"]).status_code == 409


def test_same_utr_cannot_pay_two_bookings(env):
    a, b = start(env), start(env, fbr="9999000124")
    submit(env, a["trans_ref_id"], reference="UTR-DUP-1")
    r = submit(env, b["trans_ref_id"], reference="utr-dup-1")  # case-insensitive
    assert r.status_code == 409 and r.json()["details"]["trans_ref_id"] == a["trans_ref_id"]


def test_instrument_amount_must_match(env):
    p = start(env)
    r = submit(env, p["trans_ref_id"], amount="1100.00")
    assert r.status_code == 422
    assert env.payment(p["trans_ref_id"])["status"] == "INITIATED"


def test_checker_rejection_fails_payment_and_frees_the_reference(env):
    p = start(env)
    submit(env, p["trans_ref_id"], reference="UTR-BAD-1")
    r = verify(env, p["trans_ref_id"], approve=False, remarks="credit not found in bank statement")
    assert r.json()["status"] == "FAILED"
    env.dispatch()
    last = env.istem_callbacks(p["trans_ref_id"])[-1]
    assert last["stat_pmt"] == "FAILED" and "credit not found" in last["remarks"]
    retry = start(env)
    assert submit(env, retry["trans_ref_id"], reference="UTR-BAD-1").status_code == 200


def test_repeat_submission_is_idempotent(env):
    p = start(env)
    submit(env, p["trans_ref_id"])
    assert submit(env, p["trans_ref_id"]).status_code == 200
    env.dispatch()
    assert len(env.istem_callbacks(p["trans_ref_id"])) == 1


@pytest.mark.parametrize("method", ["CASH", "BANK_CHALLAN"])
def test_methods_without_an_approved_istem_value_are_blocked(env, method):
    r = env.initiate(channel="OFFLINE", payment_method=method)
    assert r.status_code == 422 and r.json()["error"] == "mapping_not_approved"
    assert env.istem.payments == {}


def test_offline_requires_a_method(env):
    assert env.initiate(channel="OFFLINE").status_code == 422
    assert env.initiate(channel="OFFLINE", payment_method="CHEQUE").status_code == 422

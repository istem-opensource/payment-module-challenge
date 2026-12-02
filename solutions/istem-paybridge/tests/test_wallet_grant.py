"""Requirement: institutional wallet and grant-based settlement with balance
checks and debit authorisation."""
import pytest

from istem_paybridge.errors import MappingNotApproved
from istem_paybridge.mapping import ModeMapper
from istem_paybridge.models import Channel

from conftest import FBR


def authorise(env, ref, user="pi1"):
    return env.api.post(f"/v1/payments/{ref}/authorise", headers=env.h(user))


def test_wallet_payment_debits_after_authorisation(env):
    r = env.initiate(channel="WALLET", account_id="WAL-CIF-01")
    assert r.status_code == 201 and r.json()["status"] == "INITIATED"
    ref = r.json()["trans_ref_id"]
    assert env.balance("WAL-CIF-01") == "5000.00"  # nothing moves before authorisation

    r = authorise(env, ref)
    assert r.json()["status"] == "SUCCESS" and r.json()["authorised_by"] == "pi1"
    assert env.balance("WAL-CIF-01") == "3820.00"
    env.dispatch()
    (cb,) = env.istem_callbacks(ref)
    assert cb["stat_pmt"] == "SUCCESS" and cb["fund_ref_no"].startswith("LEDGER-")


def test_grant_payment_and_refund_restores_balance(env):
    ref = env.initiate(channel="GRANT", account_id="GRANT-SERB-07").json()["trans_ref_id"]
    authorise(env, ref)
    assert env.balance("GRANT-SERB-07") == "820.00"
    r = env.api.post(f"/v1/payments/{ref}/refund", headers=env.h("admin1"),
                     json={"reason": "instrument breakdown"})
    assert r.json()["refund_status"] == "REFUNDED"
    assert env.balance("GRANT-SERB-07") == "2000.00"


def test_insufficient_balance_is_refused_before_anything_is_created(env):
    env.initiate(channel="GRANT", account_id="GRANT-SERB-07")
    ref = env.payment("SBX00000000001")["trans_ref_id"]
    authorise(env, ref)  # 820.00 left, less than 1180.00
    r = env.initiate("9999000124", channel="GRANT", account_id="GRANT-SERB-07")
    assert r.status_code == 422 and r.json()["error"] == "insufficient_funds"
    assert len(env.istem.payments) == 1


def test_balance_drained_before_authorisation_fails_the_payment(env):
    a = env.initiate(channel="GRANT", account_id="GRANT-SERB-07").json()["trans_ref_id"]
    b = env.initiate("9999000124", channel="GRANT", account_id="GRANT-SERB-07").json()["trans_ref_id"]
    assert authorise(env, a).json()["status"] == "SUCCESS"
    r = authorise(env, b)
    assert r.status_code == 422 and r.json()["error"] == "insufficient_funds"
    assert env.payment(b)["status"] == "FAILED"
    assert env.balance("GRANT-SERB-07") == "820.00"
    env.dispatch()
    assert env.istem.latest_status(b) == "FAILED"


def test_only_listed_approvers_may_authorise(env):
    ref = env.initiate(channel="GRANT", account_id="GRANT-SERB-07").json()["trans_ref_id"]
    r = authorise(env, ref, user="pi2")
    assert r.status_code == 403
    assert env.payment(ref)["status"] == "INITIATED" and env.balance("GRANT-SERB-07") == "2000.00"


def test_initiator_cannot_authorise_own_debit(env):
    ref = env.initiate(channel="WALLET", account_id="WAL-CIF-01", user="opspi").json()["trans_ref_id"]
    assert authorise(env, ref, user="opspi").status_code == 403


def test_repeat_authorisation_debits_once(env):
    ref = env.initiate(channel="WALLET", account_id="WAL-CIF-01").json()["trans_ref_id"]
    authorise(env, ref)
    assert authorise(env, ref).status_code == 200
    assert env.balance("WAL-CIF-01") == "3820.00"


def test_account_must_exist_and_match_the_channel(env):
    assert env.initiate(channel="WALLET", account_id="NOPE").status_code == 404
    assert env.initiate(channel="WALLET", account_id="GRANT-SERB-07").status_code == 404
    assert env.initiate(channel="WALLET").status_code == 422


def test_wallet_and_grant_use_proposed_mapping_only_in_sandbox(env):
    ref = env.initiate(channel="WALLET", account_id="WAL-CIF-01").json()["trans_ref_id"]
    assert env.istem.payments[ref]["payment_mode"] == "OFFLINE"
    production = ModeMapper("production")
    for channel in (Channel.WALLET, Channel.GRANT):
        with pytest.raises(MappingNotApproved):
            production.resolve(channel, None)
    assert production.resolve(Channel.GATEWAY, None).approved


def test_zero_payment(env):
    r = env.initiate("9999000202", "ZERO_PAYMENT")
    assert r.status_code == 201 and r.json()["status"] == "SUCCESS" and r.json()["amount"] == "0.00"
    ref = r.json()["trans_ref_id"]
    env.dispatch()
    (cb,) = env.istem_callbacks(ref)
    assert (cb["stat_pmt"], cb["amount_paid"]) == ("SUCCESS", "0.00")
    assert env.istem.payments[ref]["payment_mode"] == "ZERO_PAYMENT"


def test_zero_payment_only_for_zero_amount(env):
    assert env.initiate(FBR, "ZERO_PAYMENT").status_code == 422
    assert env.initiate("9999000202", "GATEWAY").status_code == 422

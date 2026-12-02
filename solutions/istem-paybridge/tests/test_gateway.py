"""Requirements: online gateway integration, verified status communication,
failure handling, duplicate notifications, replay protection."""
import time
from datetime import timedelta

from istem_paybridge.util import utcnow

from conftest import FBR

REQUIRED = ["trans_ref_id", "stat_pmt", "amount_paid", "currency", "booking_ref", "callback_time",
            "status_updated_by", "status_updated_at", "transaction_date", "fund_ref_no", "fbr_number"]


def start(env, fbr=FBR):
    r = env.initiate(fbr)
    assert r.status_code == 201, r.text
    return r.json()


def test_successful_gateway_payment_end_to_end(env):
    p = start(env)
    assert p["status"] == "INITIATED" and p["trans_ref_id"] == "SBX00000000001"
    assert p["redirect_url"] and p["amount"] == "1180.00"
    registered = env.istem.payments[p["trans_ref_id"]]
    assert registered["payment_mode"] == "GATEWAY" and registered["booking_ref"] == "100123"

    r = env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="SBXBANK0000123")
    assert r.status_code == 200 and r.json()["outcome"] == "success"
    assert env.payment(p["trans_ref_id"])["status"] == "SUCCESS"

    assert env.dispatch()["delivered"] == 1
    (cb,) = env.istem_callbacks(p["trans_ref_id"])
    assert all(cb.get(k) for k in REQUIRED)
    assert (cb["stat_pmt"], cb["amount_paid"], cb["currency"]) == ("SUCCESS", "1180.00", "INR")
    assert (cb["booking_ref"], cb["fbr_number"], cb["fund_ref_no"]) == ("100123", FBR, "SBXBANK0000123")
    assert env.istem.latest_status(p["trans_ref_id"]) == "SUCCESS"


def test_failed_payment_is_reported_and_fbr_can_be_retried(env):
    p = start(env)
    assert env.notify(p["gateway_order_id"], "FAILED").json()["outcome"] == "failed"
    env.dispatch()
    (cb,) = env.istem_callbacks(p["trans_ref_id"])
    assert (cb["stat_pmt"], cb["amount_paid"]) == ("FAILED", "0.00")
    retry = start(env)
    assert retry["trans_ref_id"] != p["trans_ref_id"]


def test_pending_then_success_is_reported_in_order(env):
    p = start(env)
    assert env.notify(p["gateway_order_id"], "PENDING").json()["outcome"] == "pending"
    assert env.payment(p["trans_ref_id"])["status"] == "PENDING_VERIFICATION"
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="SBXBANK0000200")
    env.dispatch()
    assert [cb["stat_pmt"] for cb in env.istem_callbacks(p["trans_ref_id"])] == [
        "PENDING_VERIFICATION", "SUCCESS"]


def test_cancelled_by_payer(env):
    p = start(env)
    env.notify(p["gateway_order_id"], "CANCELLED")
    env.dispatch()
    assert env.istem.latest_status(p["trans_ref_id"]) == "CANCELLED"


def test_duplicate_delivery_of_same_event_is_processed_once(env):
    p = start(env)
    first = env.notify(p["gateway_order_id"], "SUCCESS", event_id="evt_fixed", bank_ref="B1")
    second = env.notify(p["gateway_order_id"], "SUCCESS", event_id="evt_fixed", bank_ref="B1")
    assert first.json()["outcome"] == "success"
    assert second.status_code == 200 and second.json()["outcome"] == "duplicate_event"
    env.dispatch()
    assert len(env.istem_callbacks(p["trans_ref_id"])) == 1


def test_repeat_notification_with_new_event_id_changes_nothing(env):
    p = start(env)
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    again = env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    assert again.json()["outcome"] == "duplicate_notification"
    env.dispatch()
    assert len(env.istem_callbacks(p["trans_ref_id"])) == 1


def test_forged_signature_is_rejected(env):
    p = start(env)
    headers, body = env.gateway.build_notification(p["gateway_order_id"], "SUCCESS")
    headers["X-PayBridge-Signature"] = "0" * 64
    r = env.api.post("/v1/webhooks/gateway", content=body, headers=headers)
    assert r.status_code == 401 and r.json()["error"] == "signature_invalid"
    assert env.payment(p["trans_ref_id"])["status"] == "INITIATED"


def test_tampered_body_is_rejected(env):
    p = start(env)
    headers, body = env.gateway.build_notification(p["gateway_order_id"], "FAILED")
    r = env.api.post("/v1/webhooks/gateway", content=body.replace(b"FAILED", b"SUCCESS"),
                     headers=headers)
    assert r.status_code == 401
    assert env.payment(p["trans_ref_id"])["status"] == "INITIATED"


def test_replayed_old_notification_is_rejected(env):
    p = start(env)
    r = env.notify(p["gateway_order_id"], "SUCCESS", timestamp=int(time.time()) - 3600)
    assert r.status_code == 401 and "window" in r.json()["message"]
    assert env.payment(p["trans_ref_id"])["status"] == "INITIATED"


def test_unsigned_notification_is_rejected(env):
    p = start(env)
    _, body = env.gateway.build_notification(p["gateway_order_id"], "SUCCESS")
    assert env.api.post("/v1/webhooks/gateway", content=body).status_code == 401


def test_amount_mismatch_is_held_not_reported_as_success(env):
    p = start(env)
    r = env.notify(p["gateway_order_id"], "SUCCESS", amount="118.00", bank_ref="B9")
    assert r.json()["outcome"] == "amount_mismatch_flagged"
    held = env.payment(p["trans_ref_id"])
    assert held["status"] == "PENDING_VERIFICATION" and held["review_flag"] == "AMOUNT_MISMATCH"
    env.dispatch()
    assert env.istem.latest_status(p["trans_ref_id"]) == "PENDING_VERIFICATION"

    # An administrator returns the money; the payment closes as failed.
    r = env.api.post(f"/v1/payments/{p['trans_ref_id']}/refund", headers=env.h("admin1"),
                     json={"reason": "short payment returned", "amount": "118.00"})
    assert r.status_code == 200 and r.json()["status"] == "FAILED"
    assert r.json()["refund_status"] == "REFUNDED" and r.json()["review_flag"] is None
    env.dispatch()
    assert env.istem.latest_status(p["trans_ref_id"]) == "FAILED"


def test_timed_out_payment_expires_and_is_reported_failed(env):
    p = start(env)
    later = utcnow() + timedelta(minutes=31)
    assert env.c.service.expire_stale(now=later) == {
        "checked": 1, "resolved": 0, "expired": 1, "enquiry_errors": 0}
    assert env.payment(p["trans_ref_id"])["status"] == "EXPIRED"
    env.dispatch()
    (cb,) = env.istem_callbacks(p["trans_ref_id"])
    assert cb["stat_pmt"] == "FAILED" and "timed out" in cb["remarks"]


def test_timeout_check_asks_gateway_before_expiring(env):
    # The notification was lost, but the gateway did collect the money.
    p = start(env)
    env.gateway.settle(p["gateway_order_id"], "SUCCESS", bank_ref="SBXBANK0000777")
    summary = env.c.service.expire_stale(now=utcnow() + timedelta(minutes=31))
    assert summary["resolved"] == 1 and summary["expired"] == 0
    paid = env.payment(p["trans_ref_id"])
    assert paid["status"] == "SUCCESS" and paid["fund_ref_no"] == "SBXBANK0000777"


def test_success_arriving_after_expiry_is_flagged_for_review(env):
    p = start(env)
    env.c.service.expire_stale(now=utcnow() + timedelta(minutes=31))
    r = env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="LATE1")
    assert r.json()["outcome"] == "late_success_flagged"
    late = env.payment(p["trans_ref_id"])
    assert late["status"] == "EXPIRED" and late["review_flag"] == "LATE_SUCCESS"
    env.dispatch()
    assert [cb["stat_pmt"] for cb in env.istem_callbacks(p["trans_ref_id"])] == ["FAILED"]


def test_failure_notification_after_success_is_flagged(env):
    p = start(env)
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    r = env.notify(p["gateway_order_id"], "FAILED")
    assert r.json()["outcome"] == "conflict_flagged"
    assert env.payment(p["trans_ref_id"])["status"] == "SUCCESS"


def test_notification_for_unknown_order_is_recorded(env):
    start(env)
    env.gateway.orders["MOCKORD-GHOST"] = {"trans_ref_id": "SBX99999999999", "amount": "10.00",
                                           "currency": "INR", "status": "PENDING", "bank_ref": None}
    r = env.notify("MOCKORD-GHOST", "SUCCESS")
    assert r.status_code == 200 and r.json()["outcome"] == "unknown_payment"


def test_cancel_is_refused_when_gateway_already_collected(env):
    p = start(env)
    env.gateway.settle(p["gateway_order_id"], "SUCCESS", bank_ref="B5")
    r = env.api.post(f"/v1/payments/{p['trans_ref_id']}/cancel", headers=env.h("ops1"), json={})
    assert r.json()["status"] == "SUCCESS" and "cancel_refused" in r.json()


def test_operator_cancel_and_gateway_refund(env):
    p = start(env)
    r = env.api.post(f"/v1/payments/{p['trans_ref_id']}/cancel", headers=env.h("ops1"),
                     json={"reason": "booking withdrawn"})
    assert r.json()["status"] == "CANCELLED"

    q = start(env, "9999000124")
    env.notify(q["gateway_order_id"], "SUCCESS", bank_ref="B6")
    r = env.api.post(f"/v1/payments/{q['trans_ref_id']}/refund", headers=env.h("admin1"),
                     json={"reason": "facility downtime"})
    assert r.json()["refund_status"] == "REFUNDED" and r.json()["refund_ref"].startswith("MOCKRFND-")
    assert env.gateway.refunds[0]["order_id"] == q["gateway_order_id"]


def test_audit_trail_records_every_step(env):
    p = start(env)
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    trail = env.api.get(f"/v1/payments/{p['trans_ref_id']}/history", headers=env.h("ops1")).json()
    assert [(e["from_status"], e["to_status"]) for e in trail] == [
        (None, "CREATED"), ("CREATED", "INITIATED"), ("INITIATED", "SUCCESS")]
    assert trail[-1]["actor"] == "system:gateway-webhook"

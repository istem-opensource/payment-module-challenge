"""Requirement: duplicate prevention and idempotency."""
import threading

from istem_paybridge.app_factory import build_container
from istem_paybridge.errors import Conflict
from istem_paybridge.sandbox.mock_istem import SAMPLE_FBR

from conftest import FBR, make_settings


def test_second_payment_for_same_fbr_is_refused(env):
    first = env.initiate().json()
    r = env.initiate(user="ops2")
    assert r.status_code == 409
    assert r.json()["details"]["trans_ref_id"] == first["trans_ref_id"]
    assert len(env.istem.payments) == 1


def test_paid_fbr_cannot_be_paid_again(env):
    p = env.initiate().json()
    env.notify(p["gateway_order_id"], "SUCCESS", bank_ref="B1")
    r = env.initiate(channel="OFFLINE", payment_method="NEFT_RTGS")
    assert r.status_code == 409 and r.json()["details"]["status"] == "SUCCESS"


def test_idempotency_key_returns_the_original_payment(env):
    a = env.initiate(idem="req-001")
    b = env.initiate(idem="req-001")
    assert a.status_code == 201 and b.status_code == 201
    assert a.json()["trans_ref_id"] == b.json()["trans_ref_id"]
    saves = [r for r in env.istem.requests if r[1].endswith("save-payment-details")]
    assert len(saves) == 1  # I-STEM was told once


def test_idempotency_key_cannot_be_reused_for_a_different_request(env):
    env.initiate(idem="req-002")
    r = env.initiate("9999000124", idem="req-002")
    assert r.status_code == 409 and "Idempotency-Key" in r.json()["message"]


def test_different_fbrs_get_distinct_references(env):
    refs = {env.initiate(f"99990001{n}").json()["trans_ref_id"] for n in range(23, 28)}
    assert len(refs) == 5


def test_concurrent_initiations_create_exactly_one_payment(tmp_path):
    """Eight threads race to pay one FBR against a file database."""

    class StubIstem:
        def __init__(self):
            self.saved = []

        def get_fbr(self, fbr_number):
            return dict(SAMPLE_FBR)

        def save_payment_details(self, fields):
            self.saved.append(fields["trans_ref_id"])
            return 200

    c = build_container(make_settings(database_url=f"sqlite:///{tmp_path / 'race.db'}"))
    stub = StubIstem()
    c.service.istem = stub
    results, barrier = [], threading.Barrier(8)

    def worker(n):
        barrier.wait()
        try:
            results.append(("ok", c.service.initiate(fbr_number=FBR, channel="GATEWAY",
                                                      actor=f"ops{n}")["trans_ref_id"]))
        except Conflict:
            results.append(("conflict", None))

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(kind for kind, _ in results) == ["conflict"] * 7 + ["ok"]
    assert len(stub.saved) == 1

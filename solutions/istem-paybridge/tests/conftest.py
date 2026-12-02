"""Shared fixtures. Every test runs against the bundled mock of the I-STEM
sandbox and the mock gateway; all data is synthetic."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from istem_paybridge.api import create_app
from istem_paybridge.app_factory import build_container
from istem_paybridge.config import Settings, hash_api_key
from istem_paybridge.db import LedgerAccount
from istem_paybridge.gateways.mock import MockGateway
from istem_paybridge.sandbox.mock_istem import (SANDBOX_PASSWORD, SANDBOX_USERNAME,
                                                MockIstemState, create_mock_istem)

WEBHOOK_SECRET = "test-webhook-secret"
USERS = {
    "ops1": ["operator"], "ops2": ["operator"], "maker1": ["maker"], "checker1": ["checker"],
    "both1": ["maker", "checker"], "pi1": ["approver"], "pi2": ["approver"],
    "opspi": ["operator", "approver"], "admin1": ["admin"],
}
FBR = "9999000123"


def key_for(user: str) -> str:
    return f"key-{user}"


def make_settings(**overrides) -> Settings:
    base = dict(
        app_env="sandbox", database_url="sqlite://", istem_base_url="http://istem.sandbox.test",
        istem_username=SANDBOX_USERNAME, istem_password=SANDBOX_PASSWORD, institution_id=42,
        gateway_webhook_secret=WEBHOOK_SECRET, callback_backoff_base_s=30,
        api_keys=json.dumps([{"user": u, "roles": r, "key_sha256": hash_api_key(key_for(u))}
                             for u, r in USERS.items()]),
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


class Env:
    """Everything a test needs, with small helpers for readable scenarios."""

    def __init__(self, **settings_overrides):
        self.istem = MockIstemState()
        self.istem_http = TestClient(create_mock_istem(self.istem),
                                     base_url="http://istem.sandbox.test")
        self.settings = make_settings(**settings_overrides)
        self.gateway = MockGateway(WEBHOOK_SECRET, self.settings.webhook_tolerance_s)
        self.c = build_container(self.settings, istem_http=self.istem_http, gateway=self.gateway)
        self.api = TestClient(create_app(self.c))
        with self.c.session_factory.begin() as s:
            s.add(LedgerAccount(account_id="WAL-CIF-01", kind="WALLET", name="CIF user wallet",
                                balance="5000.00", approvers=["pi1", "opspi"]))
            s.add(LedgerAccount(account_id="GRANT-SERB-07", kind="GRANT", name="Synthetic project grant",
                                balance="2000.00", approvers=["pi1"]))

    def h(self, user: str, **extra) -> dict:
        return {"X-API-Key": key_for(user), **extra}

    def initiate(self, fbr=FBR, channel="GATEWAY", user="ops1", idem=None, **body):
        headers = self.h(user, **({"Idempotency-Key": idem} if idem else {}))
        return self.api.post("/v1/payments", json={"fbr_number": fbr, "channel": channel, **body},
                             headers=headers)

    def notify(self, order_id, status, **kw):
        headers, body = self.gateway.build_notification(order_id, status, **kw)
        return self.api.post("/v1/webhooks/gateway", content=body, headers=headers)

    def dispatch(self, now=None):
        return self.c.dispatcher.dispatch_due(now)

    def payment(self, ref):
        return self.api.get(f"/v1/payments/{ref}", headers=self.h("ops1")).json()

    def istem_callbacks(self, ref):
        return [cb for cb in self.istem.callbacks if cb["trans_ref_id"] == ref]

    def balance(self, account_id):
        with self.c.session_factory() as s:
            return s.get(LedgerAccount, account_id).balance


@pytest.fixture
def env():
    return Env()

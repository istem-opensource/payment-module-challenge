"""Sandbox gateway simulator. Holds orders in memory and lets tests and the
demonstration decide each order's outcome. Refused when APP_ENV=production."""
from __future__ import annotations

import json
import uuid
from decimal import Decimal

from .. import security
from .base import GatewayOrder, GatewayStatus
from .hmac_gateway import HmacWebhookGateway


class MockGateway(HmacWebhookGateway):
    name = "mock"

    def __init__(self, secret: str, tolerance_s: int = 300):
        super().__init__(secret, tolerance_s)
        self.orders: dict[str, dict] = {}
        self.refunds: list[dict] = []

    def create_order(self, trans_ref_id: str, amount: Decimal, currency: str,
                     fbr_number: str) -> GatewayOrder:
        order_id = f"MOCKORD-{trans_ref_id}"
        self.orders[order_id] = {"trans_ref_id": trans_ref_id, "amount": amount,
                                 "currency": currency, "status": "PENDING", "bank_ref": None}
        return GatewayOrder(order_id, f"https://gateway.sandbox.invalid/pay/{order_id}")

    def fetch_status(self, order_id: str) -> GatewayStatus:
        o = self.orders.get(order_id)
        if o is None:
            return GatewayStatus("UNKNOWN")
        return GatewayStatus(o["status"], o["amount"], o["currency"], o["bank_ref"])

    def refund(self, order_id: str, amount: Decimal, reason: str) -> str:
        ref = f"MOCKRFND-{uuid.uuid4().hex[:10].upper()}"
        self.refunds.append({"order_id": order_id, "amount": amount, "reason": reason, "ref": ref})
        return ref

    # -- simulator controls ----------------------------------------------------
    def settle(self, order_id: str, status: str, bank_ref: str | None = None,
               amount: Decimal | None = None) -> None:
        """Set what the gateway itself believes about an order."""
        o = self.orders[order_id]
        o["status"] = status
        o["bank_ref"] = bank_ref
        if amount is not None:
            o["amount"] = amount

    def build_notification(self, order_id: str, status: str, *, event_id: str | None = None,
                           amount=None, bank_ref: str | None = None,
                           timestamp: int | None = None) -> tuple[dict[str, str], bytes]:
        """Produce the signed (headers, body) a real gateway would POST."""
        o = self.orders[order_id]
        body = json.dumps({
            "event_id": event_id or f"evt_{uuid.uuid4().hex}",
            "order_id": order_id,
            "trans_ref_id": o["trans_ref_id"],
            "status": status,
            "amount": f"{Decimal(str(amount if amount is not None else o['amount'])):.2f}",
            "currency": o["currency"],
            "bank_ref": bank_ref,
        }).encode()
        headers = security.sign(self._secret, body, timestamp)
        headers["Content-Type"] = "application/json"
        return headers, body

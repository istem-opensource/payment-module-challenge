"""Generic adapter for gateways that sign JSON notifications with HMAC-SHA256.

Notification body:
    {"event_id": "...", "order_id": "...", "trans_ref_id": "...",
     "status": "SUCCESS|FAILED|PENDING|CANCELLED", "amount": "1180.00",
     "currency": "INR", "bank_ref": "...", "paid_at": "2026-11-25T11:32:01+05:30"}

Order creation, status enquiry and refunds are gateway-specific; subclass and
implement them against the institution's gateway using its official SDK."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

from .. import security
from ..errors import SignatureInvalid
from ..util import money
from .base import GatewayAdapter, GatewayEvent, GatewayOrder, GatewayStatus

_STATUSES = {"SUCCESS", "FAILED", "PENDING", "CANCELLED"}


class HmacWebhookGateway(GatewayAdapter):
    name = "hmac"

    def __init__(self, secret: str, tolerance_s: int = 300):
        self._secret = secret
        self._tolerance_s = tolerance_s

    def parse_webhook(self, headers: dict[str, str], body: bytes) -> GatewayEvent:
        lowered = {k.lower(): v for k, v in headers.items()}
        security.verify(
            self._secret, body,
            lowered.get(security.TIMESTAMP_HEADER.lower()),
            lowered.get(security.SIGNATURE_HEADER.lower()),
            self._tolerance_s,
        )
        try:
            data = json.loads(body)
            status = str(data["status"]).upper()
            if status not in _STATUSES:
                raise ValueError(f"unknown status {status}")
            paid_at = None
            if data.get("paid_at"):
                paid_at = datetime.fromisoformat(str(data["paid_at"]))
                if paid_at.tzinfo is not None:
                    paid_at = paid_at.astimezone(timezone.utc).replace(tzinfo=None)
            return GatewayEvent(
                event_id=str(data["event_id"]),
                status=status,
                amount=money(data["amount"]),
                currency=str(data["currency"]).upper(),
                order_id=data.get("order_id"),
                trans_ref_id=data.get("trans_ref_id"),
                bank_ref=data.get("bank_ref"),
                paid_at=paid_at,
                reason=data.get("reason"),
            )
        except (KeyError, ValueError, TypeError) as exc:
            # Signed but malformed: treat as untrusted rather than guess.
            raise SignatureInvalid(f"notification body rejected: {exc}") from exc

    def create_order(self, trans_ref_id: str, amount: Decimal, currency: str,
                     fbr_number: str) -> GatewayOrder:
        raise NotImplementedError("implement create_order for the institution's gateway")

    def fetch_status(self, order_id: str) -> GatewayStatus:
        raise NotImplementedError("implement fetch_status for the institution's gateway")

    def refund(self, order_id: str, amount: Decimal, reason: str) -> str:
        raise NotImplementedError("implement refund for the institution's gateway")

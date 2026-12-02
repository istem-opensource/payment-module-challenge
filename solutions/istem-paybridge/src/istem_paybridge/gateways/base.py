"""The contract an institution's payment gateway adapter must fulfil."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass
class GatewayOrder:
    order_id: str
    redirect_url: str | None = None


@dataclass
class GatewayEvent:
    """A verified notification from the gateway."""

    event_id: str
    status: str  # SUCCESS | FAILED | PENDING | CANCELLED
    amount: Decimal
    currency: str
    order_id: str | None = None
    trans_ref_id: str | None = None
    bank_ref: str | None = None
    paid_at: datetime | None = None
    reason: str | None = None


@dataclass
class GatewayStatus:
    """Answer to a server-to-server status enquiry."""

    status: str  # SUCCESS | FAILED | PENDING | CANCELLED | UNKNOWN
    amount: Decimal | None = None
    currency: str | None = None
    bank_ref: str | None = None
    paid_at: datetime | None = None


class GatewayAdapter(ABC):
    name = "abstract"

    @abstractmethod
    def create_order(self, trans_ref_id: str, amount: Decimal, currency: str,
                     fbr_number: str) -> GatewayOrder:
        """Open an order with the gateway and return where to send the payer."""

    @abstractmethod
    def parse_webhook(self, headers: dict[str, str], body: bytes) -> GatewayEvent:
        """Authenticate a notification and normalise it. Must raise
        SignatureInvalid when the notification cannot be trusted."""

    @abstractmethod
    def fetch_status(self, order_id: str) -> GatewayStatus:
        """Ask the gateway for the authoritative state of an order."""

    @abstractmethod
    def refund(self, order_id: str, amount: Decimal, reason: str) -> str:
        """Start a refund and return the gateway's refund reference."""

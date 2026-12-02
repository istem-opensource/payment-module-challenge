"""Enumerations and the FBR schema from the Sandbox API and FBR Schema Reference v1.0."""
from __future__ import annotations

from decimal import Decimal
from enum import Enum

from pydantic import BaseModel, ConfigDict, field_validator

from .util import money


class Channel(str, Enum):
    """How the institution settles the payment internally."""

    GATEWAY = "GATEWAY"
    WALLET = "WALLET"
    GRANT = "GRANT"
    OFFLINE = "OFFLINE"
    ZERO_PAYMENT = "ZERO_PAYMENT"


class OfflineMethod(str, Enum):
    NEFT_RTGS = "NEFT_RTGS"
    DEMAND_DRAFT = "DEMAND_DRAFT"
    PURCHASE_ORDER = "PURCHASE_ORDER"
    CREDIT_NOTE = "CREDIT_NOTE"
    # Named in the problem statement, absent from the v1.0 reference:
    CASH = "CASH"
    BANK_CHALLAN = "BANK_CHALLAN"


class Status(str, Enum):
    """Local lifecycle of a payment."""

    CREATED = "CREATED"  # row exists, not yet registered with I-STEM
    INITIATED = "INITIATED"  # registered with I-STEM, waiting for the payer or approver
    PENDING_VERIFICATION = "PENDING_VERIFICATION"  # waiting for checker / gateway confirmation
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


TERMINAL = {Status.SUCCESS, Status.FAILED, Status.CANCELLED, Status.EXPIRED}
# Statuses that block a second payment for the same FBR.
ACTIVE = {Status.CREATED, Status.INITIATED, Status.PENDING_VERIFICATION, Status.SUCCESS}

ALLOWED_TRANSITIONS: dict[Status, set[Status]] = {
    Status.CREATED: {Status.INITIATED, Status.FAILED},
    Status.INITIATED: {
        Status.PENDING_VERIFICATION, Status.SUCCESS, Status.FAILED, Status.CANCELLED, Status.EXPIRED,
    },
    Status.PENDING_VERIFICATION: {Status.SUCCESS, Status.FAILED, Status.CANCELLED, Status.EXPIRED},
    Status.SUCCESS: set(),
    Status.FAILED: set(),
    Status.CANCELLED: set(),
    Status.EXPIRED: set(),
}

# stat_pmt values approved in section 3.2 of the reference.
ISTEM_STATUS = {
    Status.PENDING_VERIFICATION: "PENDING_VERIFICATION",
    Status.SUCCESS: "SUCCESS",
    Status.FAILED: "FAILED",
    Status.EXPIRED: "FAILED",  # a timed-out payment is reported as failed
    Status.CANCELLED: "CANCELLED",
}

FBR_STAGES = {"PENDING", "SLOT_ALLOCATED", "EXECUTED", "REJECTED", "CANCELLED"}

_MONEY_FIELDS = (
    "rate_per_unit", "usage_amount", "additional_amount", "other_amount", "discount_amount",
    "base_amount", "cgst_rate", "cgst_amount", "sgst_rate", "sgst_amount", "igst_rate",
    "igst_amount", "gst_amount", "tds_rate", "tds_amount", "total_payable",
)


class Fbr(BaseModel):
    """Facility Booking Record, field for field as in section 1 of the reference."""

    model_config = ConfigDict(extra="allow")  # tolerate fields I-STEM adds later

    fbr_number: str
    request_id: int
    bkg_confirmation_id: int
    cust_inst_id: int
    equip_id: int
    res_usr_id: int
    user_cat: str
    fbr_stage: str
    invoice_info: str
    user_gstin: str = ""
    rate_per_unit: Decimal
    usage_units: Decimal
    usage_amount: Decimal
    additional_amount: Decimal = Decimal("0.00")
    other_amount: Decimal = Decimal("0.00")
    discount_amount: Decimal = Decimal("0.00")
    base_amount: Decimal
    gst_type: str
    cgst_rate: Decimal = Decimal("0.00")
    cgst_amount: Decimal = Decimal("0.00")
    sgst_rate: Decimal = Decimal("0.00")
    sgst_amount: Decimal = Decimal("0.00")
    igst_rate: Decimal = Decimal("0.00")
    igst_amount: Decimal = Decimal("0.00")
    gst_amount: Decimal
    tds_rate: Decimal = Decimal("0.00")
    tds_amount: Decimal = Decimal("0.00")
    total_payable: Decimal

    @field_validator("fbr_number", mode="before")
    @classmethod
    def _fbr_number(cls, v):
        v = str(v).strip()
        if not v:
            raise ValueError("fbr_number is empty")
        return v

    @field_validator(*_MONEY_FIELDS, mode="before")
    @classmethod
    def _money(cls, v):
        return money(v)

    @property
    def booking_ref(self) -> str:
        """booking_ref in the callback sample equals the FBR's request_id."""
        return str(self.request_id)

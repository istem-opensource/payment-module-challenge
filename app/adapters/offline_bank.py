import re
import uuid
from typing import Any

from app.adapters.base import (
    BasePaymentAdapter,
    CallbackVerificationResult,
    PaymentInitiationRequest,
    PaymentInitiationResponse,
    RefundRequest,
    RefundResult,
)
from app.core.state_machine import (
    OfflinePaymentMethod,
    PaymentMode,
    TransactionStatus,
)


class OfflineBankAdapter(BasePaymentAdapter):
    """Handles NEFT_RTGS, DEMAND_DRAFT, PURCHASE_ORDER, and CREDIT_NOTE settlements."""

    mode = PaymentMode.OFFLINE
    adapter_name = "offline_bank"

    def __init__(self, config: dict[str, Any]) -> None:
        super().__init__(config)
        self.allowed_methods = set(
            config.get("allowed_methods", [m.value for m in OfflinePaymentMethod])
        )

    @staticmethod
    def _validate_instrument_ref(payment_method: OfflinePaymentMethod, instrument_ref: str) -> None:
        if not instrument_ref:
            raise ValueError("fund_ref_no (UTR / DD / PO / Credit Note reference) is required")

        if payment_method == OfflinePaymentMethod.NEFT_RTGS:
            if not re.fullmatch(r"(?=.{6,34}\Z)[A-Z0-9][A-Z0-9-]*", instrument_ref, re.ASCII | re.IGNORECASE):
                raise ValueError(
                    "NEFT/RTGS UTR must be 6-34 characters and contain letters, digits, or hyphens"
                )
        elif payment_method == OfflinePaymentMethod.DEMAND_DRAFT:
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9-]{5,19}", instrument_ref, re.ASCII | re.IGNORECASE):
                raise ValueError(
                    "Demand Draft number must be 6-20 characters and contain letters, digits, or hyphens"
                )
        elif (
            payment_method == OfflinePaymentMethod.PURCHASE_ORDER
            and not re.fullmatch(r"[A-Z0-9][A-Z0-9/.-]{2,29}", instrument_ref, re.ASCII | re.IGNORECASE)
        ):
            raise ValueError(
                "Purchase Order reference must be 3-30 characters and contain letters, digits, '/', '.', or '-'"
            )
        elif (
            payment_method == OfflinePaymentMethod.CREDIT_NOTE
            and not re.fullmatch(r"[A-Z0-9][A-Z0-9/.-]{2,29}", instrument_ref, re.ASCII | re.IGNORECASE)
        ):
            raise ValueError(
                "Credit Note reference must be 3-30 characters and contain letters, digits, '/', '.', or '-'"
            )

    async def initiate_payment(
        self, request: PaymentInitiationRequest
    ) -> PaymentInitiationResponse:
        if not request.payment_method or request.payment_method.value not in self.allowed_methods:
            raise ValueError(f"Unsupported offline payment_method: {request.payment_method}")

        instrument_ref = str(request.metadata.get("fund_ref_no", "")).strip()
        if not instrument_ref:
            raise ValueError("fund_ref_no (UTR / DD / PO / Credit Note reference) is required")
        self._validate_instrument_ref(request.payment_method, instrument_ref)

        return PaymentInitiationResponse(
            transaction_id=request.transaction_id,
            trans_ref_id=request.trans_ref_id,
            status=TransactionStatus.PENDING_VERIFICATION,
            fund_ref_no=instrument_ref,
            message=(
                f"Offline {request.payment_method.value} reference {instrument_ref} logged; "
                "queued for Maker-Checker verification"
            ),
        )

    async def verify_callback(
        self, headers: dict[str, str], raw_body: bytes
    ) -> CallbackVerificationResult:
        raise NotImplementedError("OfflineBankAdapter verifies via institutional Checker role")

    async def check_status(self, fund_ref_no: str) -> TransactionStatus:
        if not str(fund_ref_no).strip():
            raise ValueError("fund_ref_no is required for offline status lookup")
        return TransactionStatus.PENDING_VERIFICATION

    async def process_refund(self, request: RefundRequest) -> RefundResult:
        if not str(request.fund_ref_no).strip():
            raise ValueError("fund_ref_no is required for offline reversal")
        return RefundResult(
            refund_ref=f"OFF-REV-{uuid.uuid4().hex[:8].upper()}",
            status=TransactionStatus.REVERSED,
            message=f"Offline reversal recorded for instrument {request.fund_ref_no}",
        )
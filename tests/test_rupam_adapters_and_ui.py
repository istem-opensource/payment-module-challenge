import asyncio
import uuid
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app.adapters.base import PaymentInitiationRequest, RefundRequest
from app.adapters.gateway_providers import (
    extract_webhook_fields,
    normalize_gateway_status,
    resolve_webhook_scheme,
)
from app.adapters.offline_bank import OfflineBankAdapter
from app.adapters.online_gateway import OnlineGatewayAdapter, OnlineGatewayError
from app.adapters.registry import AdapterRegistry
from app.core.state_machine import (
    OfflinePaymentMethod,
    PaymentMode,
    TransactionStatus,
)
from app.security.signatures import compute_hmac_sha256
from app.ui.receipt import (
    FbrPaymentReceipt,
    QrVerificationBlock,
    TaxBreakdown,
    amount_in_words_inr,
    render_printable_receipt_html,
)
from app.ui.routes import router
from app.ui.simulator import DemoEvent, DemoEventBus, simulator_router


def _init_request(payment_method: OfflinePaymentMethod, fund_ref_no: str) -> PaymentInitiationRequest:
    return PaymentInitiationRequest(
        transaction_id=uuid.uuid4(),
        trans_ref_id="SBX-RUPAM-001",
        fbr_number="9999000123",
        booking_ref="700123",
        amount_paid=Decimal("1180.00"),
        res_usr_id=108,
        idempotency_key="idem-rupam",
        payment_mode=PaymentMode.OFFLINE,
        payment_method=payment_method,
        metadata={"fund_ref_no": fund_ref_no},
    )


@pytest.mark.asyncio
async def test_offline_validation_status_refund_and_not_implemented() -> None:
    adapter = OfflineBankAdapter(config={})

    for method, ref in (
        (OfflinePaymentMethod.NEFT_RTGS, "SBIN26329123456"),
        (OfflinePaymentMethod.NEFT_RTGS, "UTR-USER-001"),
        (OfflinePaymentMethod.DEMAND_DRAFT, "DD123456"),
        (OfflinePaymentMethod.PURCHASE_ORDER, "PO-2026/001"),
        (OfflinePaymentMethod.CREDIT_NOTE, "CN-2026/001"),
    ):
        result = await adapter.initiate_payment(_init_request(method, ref))
        assert result.status == TransactionStatus.PENDING_VERIFICATION

    with pytest.raises(ValueError, match="Unsupported offline"):
        await adapter.initiate_payment(
            _init_request(OfflinePaymentMethod.NEFT_RTGS, "valid-ref").model_copy(
                update={"payment_method": None}
            )
        )
    with pytest.raises(ValueError, match="fund_ref_no"):
        await adapter.initiate_payment(_init_request(OfflinePaymentMethod.NEFT_RTGS, " "))
    with pytest.raises(ValueError, match="NEFT/RTGS"):
        await adapter.initiate_payment(_init_request(OfflinePaymentMethod.NEFT_RTGS, "bad"))
    with pytest.raises(ValueError, match="fund_ref_no"):
        await adapter.check_status(" ")
    with pytest.raises(NotImplementedError):
        await adapter.verify_callback({}, b"")
    assert await adapter.check_status("UTR-USER-001") == TransactionStatus.PENDING_VERIFICATION

    refund = await adapter.process_refund(
        RefundRequest(
            transaction_id=uuid.uuid4(),
            trans_ref_id="SBX-RUPAM-001",
            fbr_number="9999000123",
            fund_ref_no="UTR-USER-001",
            amount_paid=Decimal("1180.00"),
            reason="Test reversal",
        )
    )
    assert refund.status == TransactionStatus.REVERSED
    with pytest.raises(ValueError, match="fund_ref_no"):
        await adapter.process_refund(
            RefundRequest(
                transaction_id=uuid.uuid4(),
                trans_ref_id="SBX-RUPAM-001",
                fbr_number="9999000123",
                fund_ref_no=" ",
                amount_paid=Decimal("1180.00"),
                reason="Test reversal",
            )
        )

    for method, ref, match in (
        (OfflinePaymentMethod.NEFT_RTGS, "bad", "NEFT/RTGS"),
        (OfflinePaymentMethod.DEMAND_DRAFT, "DD", "Demand Draft"),
        (OfflinePaymentMethod.PURCHASE_ORDER, "?", "Purchase Order"),
        (OfflinePaymentMethod.CREDIT_NOTE, "?", "Credit Note"),
    ):
        with pytest.raises(ValueError, match=match):
            OfflineBankAdapter._validate_instrument_ref(method, ref)
    with pytest.raises(ValueError, match="fund_ref_no"):
        OfflineBankAdapter._validate_instrument_ref(
            OfflinePaymentMethod.NEFT_RTGS, ""
        )


@pytest.mark.asyncio
async def test_online_gateway_http_error_branches_and_unknown_status() -> None:
    def transport(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/orders"):
            return httpx.Response(503, text="Unavailable")
        if "/orders/" in request.url.path:
            return httpx.Response(404, text="Missing")
        return httpx.Response(500, text="Refund failed")

    adapter = OnlineGatewayAdapter(
        config={"provider": "payu"},
        webhook_secret="secret",
        api_base_url="https://sandbox-gateway.example.org",
        api_key="sandbox-key",
        api_secret="sandbox-secret",
        transport=httpx.MockTransport(transport),
    )

    with pytest.raises(OnlineGatewayError, match="order creation"):
        await adapter.initiate_payment(
            _init_request(OfflinePaymentMethod.NEFT_RTGS, "UTR-USER-001").model_copy(
                update={"payment_mode": PaymentMode.GATEWAY}
            )
        )
    with pytest.raises(OnlineGatewayError, match="status lookup"):
        await adapter.check_status("ORD-123")
    with pytest.raises(OnlineGatewayError, match="refund"):
        await adapter.process_refund(
            RefundRequest(
                transaction_id=uuid.uuid4(),
                trans_ref_id="SBX-RUPAM-001",
                fbr_number="9999000123",
                fund_ref_no="ORD-123",
                amount_paid=Decimal("1180.00"),
                reason="Test",
            )
        )

    assert normalize_gateway_status("payu", "UNKNOWN") == TransactionStatus.PENDING_GATEWAY
    assert resolve_webhook_scheme("razorpay") == "razorpay_hmac_hex"
    assert resolve_webhook_scheme("cashfree") == "cashfree_ts_b64"
    assert resolve_webhook_scheme("phonepe") == "phonepe_sha256_auth"
    assert resolve_webhook_scheme("paytm") == "generic_hmac_hex"
    assert resolve_webhook_scheme("cashfree", "generic_hmac_hex") == "generic_hmac_hex"

    malformed_body = b"{not-json"
    malformed = await adapter.verify_callback(
        {
            "X-Signature": f"sha256={compute_hmac_sha256('secret', malformed_body)}",
            "X-Event-Id": "evt-bad",
        },
        malformed_body,
    )
    assert malformed.is_valid is False
    assert malformed.failure_reason == "Webhook payload is not valid JSON"

    success_adapter = OnlineGatewayAdapter(
        config={"provider": "generic"},
        webhook_secret="secret",
        api_base_url="https://sandbox-gateway.example.org",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=(
                    {"order_id": "ord-success", "redirect_url": "https://sandbox-gateway.example.org/pay"}
                    if request.url.path.endswith("/orders")
                    else (
                        {"status": "PAID"}
                        if "/orders/" in request.url.path
                        else {"refund_ref": "refund-success", "message": "Refunded"}
                    )
                ),
            )
        ),
    )
    initiated = await success_adapter.initiate_payment(
        _init_request(OfflinePaymentMethod.NEFT_RTGS, "UTR-USER-001").model_copy(
            update={"payment_mode": PaymentMode.GATEWAY}
        )
    )
    assert initiated.gateway_order_id == "ord-success"
    assert await success_adapter.check_status("ord-success") == TransactionStatus.SUCCESS
    refunded = await success_adapter.process_refund(
        RefundRequest(
            transaction_id=uuid.uuid4(),
            trans_ref_id="SBX-RUPAM-001",
            fbr_number="9999000123",
            fund_ref_no="ord-success",
            amount_paid=Decimal("1180.00"),
            reason="Test",
        )
    )
    assert refunded.refund_ref == "refund-success"


def test_provider_status_and_webhook_field_normalization() -> None:
    provider_cases = {
        "razorpay": ("PAYMENT.CAPTURED", TransactionStatus.SUCCESS),
        "cashfree": ("USER_DROPPED", TransactionStatus.CANCELLED),
        "phonepe": ("COMPLETED", TransactionStatus.SUCCESS),
        "payu": ("NOT FOUND", TransactionStatus.PENDING_GATEWAY),
        "paytm": ("TXN_FAILURE", TransactionStatus.FAILED),
        "billdesk": ("0300", TransactionStatus.SUCCESS),
        "ccavenue": ("ABORTED", TransactionStatus.CANCELLED),
    }
    for provider, (raw_status, expected) in provider_cases.items():
        assert normalize_gateway_status(provider, raw_status) == expected

    razorpay_fields = extract_webhook_fields(
        "razorpay",
        {"x-event-id": "evt-1"},
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "order_id": "ord-1",
                        "status": "captured",
                        "id": "pay-1",
                        "notes": {"trans_ref_id": "SBX-1"},
                    }
                }
            },
        },
    )
    assert razorpay_fields["gateway_order_id"] == "ord-1"
    assert razorpay_fields["fund_ref_no"] == "pay-1"


def test_registry_disabled_adapters_and_mode_mismatch() -> None:
    registry = AdapterRegistry()
    offline = OfflineBankAdapter(config={})
    registry.register(offline)
    assert registry.resolve("offline_bank").adapter_name == "offline_bank"
    with pytest.raises(ValueError, match="not 'GATEWAY'"):
        registry.resolve("offline_bank", expected_mode=PaymentMode.GATEWAY)
    assert registry.resolve("offline_bank", expected_mode=PaymentMode.OFFLINE) is offline
    assert registry.get("missing") is None

    disabled_registry = AdapterRegistry.from_config(
        config={
            "adapters": {
                "online_gateway": {"enabled": False},
                "offline_bank": {"enabled": False},
                "grant_ledger": {"enabled": False},
            }
        },
        db_pool=None,
        webhook_secret="test-secret",
        app_env="sandbox",
    )
    assert disabled_registry.as_dict() == {}
    assert disabled_registry.diagnostics() == []
    with pytest.raises(ValueError, match="Unknown or disabled"):
        disabled_registry.resolve("online_gateway")


def test_qr_capacity_and_invalid_payload() -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/ui/qr.svg", params={"data": "a" * 17}).status_code == 200
    assert client.get("/ui/qr.svg", params={"data": "a" * 271}).status_code == 200
    assert client.get("/ui/qr.svg").status_code == 422
    assert client.get("/ui/qr.svg", params={"data": "a" * 272}).status_code == 422


def test_day3_ui_elements_and_mobile_styles() -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    html = client.get("/ui").text
    for element_id in (
        "usrFbr",
        "usrActorId",
        "usrMethodSelect",
        "receiptFbrLookup",
        "pendingQueueFilter",
        "userStepper",
    ):
        assert f'id="{element_id}"' in html
    assert "applyPendingFilter()" in html
    assert "openReceiptByFbr()" in html
    assert "@media (max-width: 375px)" in html


def test_amount_words_and_demo_event_bus() -> None:
    assert amount_in_words_inr(Decimal("100000.00")) == "Rupees One Lakh Only"
    assert amount_in_words_inr(Decimal("10000000.00")) == "Rupees One Crore Only"
    assert amount_in_words_inr(Decimal("12.34")) == "Rupees Twelve and Thirty Four Paise Only"
    assert amount_in_words_inr(Decimal("0.01")) == "Rupees Zero and One Paise Only"

    bus = DemoEventBus(maxlen=50)
    for i in range(55):
        bus.publish(DemoEvent(category="TEST", title=f"Event {i}", status="SETTLED"))
    history = bus.history(limit=50)
    assert len(history) == 50
    assert history[0]["title"] == "Event 54"


def test_receipt_html_empty_rows_and_zero_amount() -> None:
    receipt = FbrPaymentReceipt(
        receipt_number="RCPT-TEST",
        issued_at="2026-12-21T00:00:00Z",
        transaction_id=str(uuid.uuid4()),
        trans_ref_id="SBX-TEST",
        fbr_number="9999000123",
        booking_ref="700123",
        status="SUCCESS",
        payment_mode="GATEWAY",
        payment_method="UPI",
        adapter_name="online_gateway",
        tax_breakdown=TaxBreakdown(
            base_amount=Decimal("0.00"),
            gst_type="NONE",
            cgst_amount=Decimal("0.00"),
            sgst_amount=Decimal("0.00"),
            igst_amount=Decimal("0.00"),
            total_gst_amount=Decimal("0.00"),
            tds_amount=Decimal("0.00"),
            total_payable=Decimal("0.00"),
            amount_paid=Decimal("0.00"),
        ),
        ledger_postings=[],
        correlation_ids=[],
        audit_trail=[],
        amount_in_words="",
        qr_verification=QrVerificationBlock(
            verification_code="TEST",
            verification_digest="digest",
            verification_payload="payload",
            qr_svg="<svg></svg>",
        ),
    )
    html = render_printable_receipt_html(receipt)
    assert "No posted double-entry lines" in html
    assert "No audit transitions recorded" in html
    assert "Rupees Zero Only" in html


@pytest.mark.asyncio
async def test_demo_event_bus_evicts_full_subscriber_queue() -> None:
    bus = DemoEventBus(maxlen=50)
    queue = bus.subscribe()
    for i in range(51):
        await asyncio.sleep(0)
        bus.publish(DemoEvent(category="TEST", title=f"Queue {i}", status="SETTLED"))
    assert queue.qsize() == 50


@pytest.mark.asyncio
async def test_demo_seed_and_non_json_webhook_paths() -> None:
    app = FastAPI()
    app.include_router(simulator_router)
    app.state.event_bus = DemoEventBus()

    class _Orchestrator:
        def __init__(self) -> None:
            self.adapters = {"online_gateway": object()}

    app.state.orchestrator = _Orchestrator()

    @app.post("/api/v1/fbr/ingest")
    async def ingest() -> dict[str, str]:
        return {"status": "seeded"}

    @app.post("/api/v1/payments/initiate")
    async def initiate() -> dict[str, str]:
        return {"status": "PENDING_GATEWAY", "gateway_order_id": "ORD-TEST"}

    @app.post("/api/v1/webhooks/{adapter_name}")
    async def webhook(adapter_name: str, request: Request) -> Response:
        await request.body()
        return Response(content="gateway unavailable", media_type="text/plain", status_code=503)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://simulator-test",
    ) as client:
        seed = await client.post("/api/v1/ui/simulator/seed-demo")
        assert seed.status_code == 200
        assert seed.json()["fbr_status"] == 200
        assert seed.json()["initiate_status"] == 200
        assert seed.json()["fbr_number"]

        webhook_result = await client.post(
            "/api/v1/ui/simulator/webhook",
            json={
                "provider": "generic",
                "scenario": "VALID_CAPTURED",
                "gateway_order_id": "ORD-TEST",
            },
        )
        assert webhook_result.status_code == 200
        assert webhook_result.json()["response"] == "gateway unavailable"

        stream = await client.get("/api/v1/ui/events/stream?max_events=1")
        assert stream.status_code == 200
        assert "SSE stream connected" in stream.text


def test_invalid_gateway_timeout_values() -> None:
    for timeout in (0, -1, "not-a-number", "Infinity"):
        with pytest.raises(ValueError, match="positive"):
            OnlineGatewayAdapter(
                config={"timeout_seconds": timeout},
                webhook_secret="test-secret",
            )

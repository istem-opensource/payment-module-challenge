"""HTTP API of PayBridge, consumed by the institution's own systems.

Every route except /health and the gateway webhook needs an X-API-Key. The
webhook is authenticated by its signature instead."""
from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .app_factory import Container, build_container
from .config import ApiUser, hash_api_key
from .db import LedgerAccount
from .errors import Forbidden, NotFound, PayBridgeError, Unauthorised
from .reconciliation import parse_settlement_csv, run_reconciliation

log = logging.getLogger("paybridge.api")


class InitiateRequest(BaseModel):
    fbr_number: str = Field(min_length=1, max_length=32)
    channel: str = Field(description="GATEWAY | WALLET | GRANT | OFFLINE | ZERO_PAYMENT")
    payment_method: str | None = Field(default=None, description="required for OFFLINE")
    account_id: str | None = Field(default=None, description="required for WALLET and GRANT")
    remarks: str | None = Field(default=None, max_length=200)


class OfflineSubmitRequest(BaseModel):
    reference: str = Field(min_length=1, max_length=64, description="UTR / DD / PO / credit-note number")
    amount: str
    instrument_date: str | None = Field(default=None, description="YYYY-MM-DD HH:MM:SS, local time")
    remarks: str | None = Field(default=None, max_length=200)


class OfflineVerifyRequest(BaseModel):
    approve: bool
    remarks: str | None = Field(default=None, max_length=200)


class CancelRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


class RefundRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=200)
    amount: str | None = None
    reference: str | None = Field(default=None, max_length=64)


class ReconcileRequest(BaseModel):
    settlement_csv: str | None = Field(
        default=None, description="gateway settlement file content: trans_ref_id,amount,status[,bank_ref]")


def create_app(container: Container | None = None) -> FastAPI:
    c = container or build_container()
    settings = c.settings

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = None
        if settings.dispatch_interval_s > 0:
            async def loop():
                while True:
                    try:
                        await asyncio.to_thread(c.dispatcher.dispatch_due)
                    except Exception:
                        log.exception("callback dispatch failed")
                    await asyncio.sleep(settings.dispatch_interval_s)
            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()

    app = FastAPI(title="I-STEM PayBridge", version=__version__, lifespan=lifespan,
                  description="Payment integration module for the I-STEM FBR workflow.")
    app.state.container = c

    @app.exception_handler(PayBridgeError)
    async def _domain_error(_: Request, exc: PayBridgeError):
        return JSONResponse(status_code=exc.http_status,
                            content={"error": exc.code, "message": exc.message,
                                     "details": exc.details})

    def caller(*roles: str):
        def dependency(x_api_key: str | None = Header(default=None)) -> ApiUser:
            if not x_api_key:
                raise Unauthorised("a valid X-API-Key header is required")
            digest = hash_api_key(x_api_key)
            user = None
            for known, candidate in settings.api_users.items():
                if hmac.compare_digest(known, digest):
                    user = candidate
            if user is None:
                raise Unauthorised("a valid X-API-Key header is required")
            if roles and not (set(roles) | {"admin"}) & set(user.roles):
                raise Forbidden(f"role required: {' or '.join(roles)}")
            return user
        return dependency

    # ------------------------------------------------------------- general
    @app.get("/health", tags=["general"])
    def health():
        return {"status": "ok", "version": __version__, "environment": settings.app_env}

    @app.get("/v1/mode-mappings", tags=["general"])
    def mode_mappings(_: ApiUser = Depends(caller())):
        return [m.__dict__ for m in c.service.mapper.table()]

    # ----------------------------------------------------------------- FBR
    @app.get("/v1/fbr/{fbr_number}", tags=["fbr"],
             summary="Retrieve an FBR from I-STEM and validate it")
    def fetch_fbr(fbr_number: str, _: ApiUser = Depends(caller("operator", "maker", "checker", "approver"))):
        check = c.service.fetch_fbr(fbr_number)
        return {"fbr": check.fbr.model_dump(mode="json"), "warnings": check.warnings,
                "payable": True}

    # ------------------------------------------------------------ payments
    @app.post("/v1/payments", status_code=201, tags=["payments"], summary="Initiate a payment")
    def initiate(req: InitiateRequest, user: ApiUser = Depends(caller("operator")),
                 idempotency_key: str | None = Header(default=None, max_length=128)):
        return c.service.initiate(fbr_number=req.fbr_number, channel=req.channel,
                                  method=req.payment_method, account_id=req.account_id,
                                  actor=user.user, idempotency_key=idempotency_key,
                                  remarks=req.remarks)

    @app.get("/v1/payments", tags=["payments"])
    def list_payments(fbr_number: str | None = None, status: str | None = None, limit: int = 100,
                      _: ApiUser = Depends(caller())):
        return c.service.list(fbr_number, status, limit)

    @app.get("/v1/payments/{trans_ref_id}", tags=["payments"])
    def get_payment(trans_ref_id: str, _: ApiUser = Depends(caller())):
        return c.service.get(trans_ref_id)

    @app.get("/v1/payments/{trans_ref_id}/history", tags=["payments"], summary="Audit trail")
    def history(trans_ref_id: str, _: ApiUser = Depends(caller())):
        return c.service.history(trans_ref_id)

    @app.get("/v1/payments/{trans_ref_id}/callbacks", tags=["payments"],
             summary="I-STEM callbacks produced for this payment")
    def callbacks_for(trans_ref_id: str, _: ApiUser = Depends(caller())):
        return c.dispatcher.list(trans_ref_id=trans_ref_id)

    @app.post("/v1/payments/{trans_ref_id}/authorise", tags=["wallet / grant"],
              summary="Authorise the wallet or grant debit")
    def authorise(trans_ref_id: str, user: ApiUser = Depends(caller("approver"))):
        return c.service.authorise(trans_ref_id, user.user)

    @app.post("/v1/payments/{trans_ref_id}/offline/submit", tags=["offline"],
              summary="Maker records the offline instrument")
    def offline_submit(trans_ref_id: str, req: OfflineSubmitRequest,
                       user: ApiUser = Depends(caller("maker"))):
        return c.service.submit_offline(trans_ref_id, user.user, req.reference, req.amount,
                                        req.instrument_date, req.remarks)

    @app.post("/v1/payments/{trans_ref_id}/offline/verify", tags=["offline"],
              summary="Checker approves or rejects the instrument")
    def offline_verify(trans_ref_id: str, req: OfflineVerifyRequest,
                       user: ApiUser = Depends(caller("checker"))):
        return c.service.verify_offline(trans_ref_id, user.user, req.approve, req.remarks)

    @app.post("/v1/payments/{trans_ref_id}/cancel", tags=["payments"])
    def cancel(trans_ref_id: str, req: CancelRequest, user: ApiUser = Depends(caller("operator"))):
        return c.service.cancel(trans_ref_id, user.user, req.reason)

    @app.post("/v1/payments/{trans_ref_id}/refund", tags=["payments"])
    def refund(trans_ref_id: str, req: RefundRequest, user: ApiUser = Depends(caller("admin"))):
        return c.service.refund(trans_ref_id, user.user, req.reason, req.amount, req.reference)

    # ------------------------------------------------------------- webhook
    @app.post("/v1/webhooks/gateway", tags=["gateway"],
              summary="Signed payment notification from the gateway")
    async def gateway_webhook(request: Request):
        body = await request.body()
        result = await asyncio.to_thread(c.service.handle_gateway_webhook,
                                         dict(request.headers), body)
        return result

    # ------------------------------------------------------------ operations
    @app.post("/v1/callbacks/dispatch", tags=["operations"],
              summary="Send due status callbacks to I-STEM now")
    def dispatch(_: ApiUser = Depends(caller("admin"))):
        return c.dispatcher.dispatch_due()

    @app.get("/v1/callbacks", tags=["operations"])
    def callbacks(state: str | None = None, _: ApiUser = Depends(caller("admin"))):
        return c.dispatcher.list(state=state)

    @app.post("/v1/callbacks/{event_id}/requeue", tags=["operations"])
    def requeue(event_id: str, _: ApiUser = Depends(caller("admin"))):
        return c.dispatcher.requeue(event_id)

    @app.post("/v1/reconciliation/run", tags=["operations"])
    def reconcile(req: ReconcileRequest, user: ApiUser = Depends(caller("admin"))):
        rows = parse_settlement_csv(req.settlement_csv) if req.settlement_csv else None
        return run_reconciliation(c.service, c.dispatcher, user.user, rows)

    @app.get("/v1/accounts/{account_id}", tags=["wallet / grant"])
    def account(account_id: str, _: ApiUser = Depends(caller("operator", "approver"))):
        with c.session_factory() as session:
            a = session.get(LedgerAccount, account_id)
            if a is None:
                raise NotFound(f"no account {account_id!r}")
            return {"account_id": a.account_id, "kind": a.kind, "name": a.name,
                    "balance": a.balance, "currency": a.currency, "active": a.active,
                    "approvers": a.approvers}

    return app

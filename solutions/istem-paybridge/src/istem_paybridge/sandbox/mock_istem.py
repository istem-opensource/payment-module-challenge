"""A stand-in for the I-STEM sandbox, built from the Sandbox API and FBR Schema
Reference v1.0. It lets the module be demonstrated and tested without issued
sandbox credentials. Everything in it is synthetic.

It implements: POST /auth/token, POST /api/payments/save-payment-details,
POST /api/payments/callback (form fields, `Token` header), and an FBR lookup.
The reference does not publish the FBR lookup URL, so GET /api/fbr/{fbr_number}
here is an assumption that mirrors PAYBRIDGE_ISTEM_FBR_PATH."""
from __future__ import annotations

import copy
import secrets
import time
from dataclasses import dataclass, field

import jwt
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SANDBOX_USERNAME = "sandbox-api-user"
# Synthetic credential, valid only against this mock. It protects nothing.
SANDBOX_PASSWORD = "synthetic-password-for-mock-only"
_JWT_KEY = secrets.token_hex(32)  # fresh signing key for each run of the mock

PAYMENT_MODES = {"GATEWAY", "OFFLINE", "ZERO_PAYMENT"}
PAYMENT_METHODS = {"NEFT_RTGS", "DEMAND_DRAFT", "PURCHASE_ORDER", "CREDIT_NOTE"}
STATUS_CODES = {"SUCCESS", "FAILED", "PENDING_VERIFICATION", "CANCELLED"}
CALLBACK_REQUIRED = ("trans_ref_id", "stat_pmt", "amount_paid", "currency", "booking_ref",
                     "callback_time", "status_updated_by", "status_updated_at",
                     "transaction_date", "fund_ref_no", "fbr_number")

# The sample record from section 1 of the reference.
SAMPLE_FBR = {
    "fbr_number": "9999000123", "request_id": 100123, "bkg_confirmation_id": 200456,
    "cust_inst_id": 42, "equip_id": 1001, "res_usr_id": 7781, "user_cat": "EXTERNAL_ACADEMIC",
    "fbr_stage": "SLOT_ALLOCATED", "invoice_info": "REGULAR", "user_gstin": "",
    "rate_per_unit": "250.00", "usage_units": 4, "usage_amount": "1000.00",
    "additional_amount": "0.00", "other_amount": "0.00", "discount_amount": "0.00",
    "base_amount": "1000.00", "gst_type": "INTRASTATE", "cgst_rate": "9.00",
    "cgst_amount": "90.00", "sgst_rate": "9.00", "sgst_amount": "90.00", "igst_rate": "18.00",
    "igst_amount": "0.00", "gst_amount": "180.00", "tds_rate": "0.00", "tds_amount": "0.00",
    "total_payable": "1180.00",
}


def synthetic_fbr(n: int, **overrides) -> dict:
    """A payable synthetic FBR derived from the sample, numbered 9999000000 + n."""
    fbr = copy.deepcopy(SAMPLE_FBR)
    fbr.update(fbr_number=str(9999000000 + n), request_id=100000 + n,
               bkg_confirmation_id=200000 + n)
    fbr.update(overrides)
    return fbr


def default_fbrs() -> dict[str, dict]:
    records = [copy.deepcopy(SAMPLE_FBR)] + [synthetic_fbr(n) for n in range(124, 136)]
    records.append(synthetic_fbr(
        201, gst_type="INTERSTATE", cgst_amount="0.00", sgst_amount="0.00",
        igst_amount="180.00"))
    records.append(synthetic_fbr(
        202, user_cat="INTERNAL_ACADEMIC", rate_per_unit="0.00", usage_amount="0.00",
        base_amount="0.00", cgst_amount="0.00", sgst_amount="0.00", gst_amount="0.00",
        total_payable="0.00"))
    records.append(synthetic_fbr(301, fbr_stage="CANCELLED"))
    records.append(synthetic_fbr(302, fbr_stage="PENDING"))
    records.append(synthetic_fbr(303, total_payable="1200.00"))  # breaks total = base + gst
    records.append(synthetic_fbr(304, cust_inst_id=77))  # another institution's booking
    return {r["fbr_number"]: r for r in records}


@dataclass
class MockIstemState:
    fbrs: dict[str, dict] = field(default_factory=default_fbrs)
    payments: dict[str, dict] = field(default_factory=dict)
    callbacks: list[dict] = field(default_factory=list)
    fail_next: dict[str, int] = field(default_factory=dict)  # endpoint -> number of 503s to serve
    token_ttl_s: int = 900
    revoked: set = field(default_factory=set)
    requests: list[tuple[str, str]] = field(default_factory=list)

    def latest_status(self, trans_ref_id: str) -> str | None:
        return self.payments.get(trans_ref_id, {}).get("stat_pmt")


def create_mock_istem(state: MockIstemState | None = None) -> FastAPI:
    st = state or MockIstemState()
    app = FastAPI(title="Mock I-STEM sandbox (synthetic data only)")
    app.state.mock = st

    def injected_failure(name: str):
        if st.fail_next.get(name, 0) > 0:
            st.fail_next[name] -= 1
            return JSONResponse({"message": "Service temporarily unavailable"}, status_code=503)
        return None

    def authorised(request: Request) -> bool:
        token = request.headers.get("Token")
        if not token or token in st.revoked:
            return False
        try:
            jwt.decode(token, _JWT_KEY, algorithms=["HS256"])
            return True
        except jwt.PyJWTError:
            return False

    unauthorised = JSONResponse({"message": "Invalid or expired token"}, status_code=401)

    @app.post("/auth/token")
    async def token(request: Request):
        st.requests.append(("POST", "/auth/token"))
        if (resp := injected_failure("token")) is not None:
            return resp
        form = await request.form()
        if form.get("username") != SANDBOX_USERNAME or form.get("password") != SANDBOX_PASSWORD:
            return JSONResponse({"message": "Invalid credentials"}, status_code=401)
        now = int(time.time())
        return {"token": jwt.encode({"sub": SANDBOX_USERNAME, "iat": now, "jti": str(time.time_ns()),
                                     "exp": now + st.token_ttl_s}, _JWT_KEY, algorithm="HS256")}

    @app.get("/api/fbr/{fbr_number}")
    async def fbr(fbr_number: str, request: Request):
        st.requests.append(("GET", f"/api/fbr/{fbr_number}"))
        if (resp := injected_failure("fbr")) is not None:
            return resp
        if not authorised(request):
            return unauthorised
        record = st.fbrs.get(fbr_number)
        if record is None:
            return JSONResponse({"message": "FBR not found"}, status_code=404)
        return record

    @app.post("/api/payments/save-payment-details")
    async def save_payment_details(request: Request):
        st.requests.append(("POST", "/api/payments/save-payment-details"))
        if (resp := injected_failure("initiate")) is not None:
            return resp
        if not authorised(request):
            return unauthorised
        f = dict(await request.form())
        mode, method = f.get("payment_mode"), f.get("payment_method")
        if mode not in PAYMENT_MODES:
            return JSONResponse({"message": f"Unknown payment_mode {mode}"}, status_code=422)
        if mode == "OFFLINE" and method not in PAYMENT_METHODS:
            return JSONResponse({"message": f"Unknown payment_method {method}"}, status_code=422)
        if f.get("fbr_number") not in st.fbrs or not f.get("trans_ref_id"):
            return JSONResponse({"message": "Unknown FBR or missing trans_ref_id"}, status_code=422)
        st.payments.setdefault(f["trans_ref_id"], {**f, "stat_pmt": None})
        return {"status": "saved", "trans_ref_id": f["trans_ref_id"]}

    @app.post("/api/payments/callback")
    async def callback(request: Request):
        st.requests.append(("POST", "/api/payments/callback"))
        if (resp := injected_failure("callback")) is not None:
            return resp
        if not authorised(request):
            return unauthorised
        f = dict(await request.form())
        missing = [k for k in CALLBACK_REQUIRED if not f.get(k)]
        if missing:
            return JSONResponse({"message": f"Missing fields: {', '.join(missing)}"}, status_code=422)
        if f["stat_pmt"] not in STATUS_CODES:
            return JSONResponse({"message": f"Unknown stat_pmt {f['stat_pmt']}"}, status_code=422)
        payment = st.payments.get(f["trans_ref_id"])
        if payment is None or payment.get("fbr_number") != f["fbr_number"]:
            return JSONResponse({"message": "Unknown transaction"}, status_code=404)
        st.callbacks.append(f)
        payment["stat_pmt"] = f["stat_pmt"]
        return {"status": "received", "trans_ref_id": f["trans_ref_id"]}

    return app

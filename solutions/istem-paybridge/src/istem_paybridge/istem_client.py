"""Client for the I-STEM payment API (Sandbox API and FBR Schema Reference v1.0).

Authentication: POST /auth/token with the issued API username and password
returns a JWT, sent on every later request in the `Token` header. A 401
triggers exactly one token refresh and retry."""
from __future__ import annotations

import base64
import json
import logging
import threading
import time

import httpx

from .config import Settings
from .errors import IstemAuthError, IstemRejected, IstemUnavailable

log = logging.getLogger("paybridge.istem")


def _jwt_expiry(token: str) -> float | None:
    """Read `exp` from a JWT without verifying it (only I-STEM can verify it)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None


class IstemClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None):
        self.s = settings
        self.http = http or httpx.Client(base_url=settings.istem_base_url,
                                         timeout=settings.istem_timeout_s)
        self._token: str | None = None
        self._token_expiry = 0.0
        self._lock = threading.Lock()

    # -- authentication ------------------------------------------------------
    def _fetch_token(self) -> str:
        try:
            resp = self.http.post(self.s.istem_token_path, data={
                "username": self.s.istem_username,
                "password": self.s.istem_password.get_secret_value(),
            })
        except httpx.HTTPError as exc:
            raise IstemUnavailable(f"token request failed: {type(exc).__name__}") from exc
        if resp.status_code >= 500:
            raise IstemUnavailable(f"token endpoint returned HTTP {resp.status_code}")
        if resp.status_code != 200:
            raise IstemAuthError(f"token endpoint returned HTTP {resp.status_code}")
        token = None
        try:
            body = resp.json()
            if isinstance(body, dict):
                token = body.get("token") or body.get("access_token") or body.get("Token")
            elif isinstance(body, str):
                token = body
        except ValueError:
            token = resp.text.strip() or None
        if not token:
            raise IstemAuthError("token endpoint returned no token")
        exp = _jwt_expiry(token)
        self._token = token
        # Refresh 30 s early so a request never departs with a dying token.
        self._token_expiry = (exp if exp else time.time() + self.s.istem_token_ttl_s) - 30
        return token

    def _get_token(self, force: bool = False) -> str:
        with self._lock:
            if force or not self._token or time.time() >= self._token_expiry:
                return self._fetch_token()
            return self._token

    # -- transport -------------------------------------------------------------
    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        for attempt in (1, 2):
            token = self._get_token(force=(attempt == 2))
            try:
                resp = self.http.request(method, path, headers={"Token": token}, **kwargs)
            except httpx.HTTPError as exc:
                raise IstemUnavailable(f"{method} {path} failed: {type(exc).__name__}") from exc
            if resp.status_code == 401 and attempt == 1:
                log.info("I-STEM rejected the token; refreshing once")
                continue
            break
        if resp.status_code == 401:
            raise IstemAuthError(f"{method} {path}: token rejected after refresh")
        if resp.status_code >= 500 or resp.status_code in (408, 429):
            raise IstemUnavailable(f"{method} {path} returned HTTP {resp.status_code}",
                                   status_code=resp.status_code)
        if resp.status_code >= 400:
            raise IstemRejected(f"{method} {path} returned HTTP {resp.status_code}",
                                status_code=resp.status_code, body=resp.text[:500])
        return resp

    # -- operations --------------------------------------------------------------
    def get_fbr(self, fbr_number: str) -> dict:
        resp = self._request("GET", self.s.istem_fbr_path.format(fbr_number=fbr_number))
        try:
            body = resp.json()
        except ValueError as exc:
            raise IstemRejected("FBR response is not JSON") from exc
        # Accept either the bare record or an envelope such as {"data": {...}}.
        if isinstance(body, dict) and "fbr_number" not in body:
            for key in ("data", "fbr", "result"):
                if isinstance(body.get(key), dict):
                    return body[key]
        return body

    def save_payment_details(self, fields: dict) -> int:
        """Register an initiated payment (POST /api/payments/save-payment-details)."""
        return self._request("POST", self.s.istem_initiate_path, data=fields).status_code

    def send_callback(self, fields: dict) -> int:
        """Report a payment status (POST /api/payments/callback, form fields)."""
        return self._request("POST", self.s.istem_callback_path, data=fields).status_code

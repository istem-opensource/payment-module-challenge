"""Configuration. Every value comes from the environment (prefix PAYBRIDGE_)
or a local .env file, so no credential ever needs to live in source control."""
from __future__ import annotations

import hashlib
import json
from functools import cached_property
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ROLES = {"operator", "maker", "checker", "approver", "admin"}


class ApiUser(BaseModel):
    """A caller of the PayBridge API. Only the SHA-256 of the key is configured."""

    user: str
    roles: list[str]
    key_sha256: str

    @model_validator(mode="after")
    def _check(self):
        unknown = set(self.roles) - ROLES
        if unknown:
            raise ValueError(f"unknown roles for {self.user}: {sorted(unknown)}")
        if len(self.key_sha256) != 64:
            raise ValueError(f"key_sha256 for {self.user} must be a SHA-256 hex digest")
        return self


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PAYBRIDGE_", env_file=".env", extra="ignore")

    # --- environment -------------------------------------------------------
    app_env: Literal["sandbox", "production"] = "sandbox"
    database_url: str = "sqlite:///./paybridge.db"
    timezone: str = "Asia/Kolkata"
    log_level: str = "INFO"

    # --- I-STEM API (Sandbox API and FBR Schema Reference v1.0) -------------
    istem_base_url: str = "http://127.0.0.1:8900"
    istem_username: str = ""
    istem_password: SecretStr = SecretStr("")
    istem_token_path: str = "/auth/token"
    istem_initiate_path: str = "/api/payments/save-payment-details"
    istem_callback_path: str = "/api/payments/callback"
    # The v1.0 reference documents the FBR payload but not its retrieval URL.
    # This path is therefore a deployment setting, not a fact about I-STEM.
    istem_fbr_path: str = "/api/fbr/{fbr_number}"
    istem_timeout_s: float = 15.0
    istem_token_ttl_s: int = 600  # used only when the token carries no readable expiry

    # --- institution --------------------------------------------------------
    institution_id: int | None = None  # cust_inst_id this deployment may collect for
    trans_ref_prefix: str = "SBX"
    currency: str = "INR"
    payable_stages: list[str] = Field(default_factory=lambda: ["SLOT_ALLOCATED", "EXECUTED"])
    mode_mapping_file: str | None = None

    # --- gateway ------------------------------------------------------------
    gateway_adapter: str = "mock"
    gateway_webhook_secret: SecretStr = SecretStr("")
    webhook_tolerance_s: int = 300
    gateway_pending_timeout_min: int = 30

    # --- callback delivery ----------------------------------------------------
    callback_max_attempts: int = 8
    callback_backoff_base_s: int = 30
    callback_backoff_cap_s: int = 3600
    dispatch_interval_s: int = 0  # >0 starts a background dispatcher in the API process

    # --- API callers ----------------------------------------------------------
    api_keys: str = "[]"  # JSON list of {"user", "roles", "key_sha256"}

    @cached_property
    def api_users(self) -> dict[str, ApiUser]:
        users = [ApiUser(**item) for item in json.loads(self.api_keys or "[]")]
        return {u.key_sha256: u for u in users}

    @model_validator(mode="after")
    def _production_guards(self):
        _ = self.api_users  # fail early on malformed PAYBRIDGE_API_KEYS
        if self.app_env == "production":
            problems = []
            if not self.istem_base_url.lower().startswith("https://"):
                problems.append("istem_base_url must use HTTPS")
            if self.gateway_adapter == "mock":
                problems.append("the mock gateway adapter cannot be used")
            if not self.istem_username or not self.istem_password.get_secret_value():
                problems.append("I-STEM API credentials are required")
            if self.institution_id is None:
                problems.append("institution_id is required")
            if self.database_url.startswith("sqlite"):
                problems.append("use a server database (PostgreSQL/MySQL), not SQLite")
            if problems:
                raise ValueError("unsafe production configuration: " + "; ".join(problems))
        return self

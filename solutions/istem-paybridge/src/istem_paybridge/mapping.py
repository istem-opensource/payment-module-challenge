"""Mapping from institutional settlement channels to the payment_mode and
payment_method values I-STEM accepts.

The problem statement says: "Use only the currently approved API fields and
status values; any additional mappings require I-STEM technical approval."
Rows marked approved=True are taken directly from section 2 of the reference.
Rows marked approved=False are proposals. They work in the sandbox so the
channel can be demonstrated, and are refused in production until an
institution replaces them with a mapping I-STEM has approved."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .errors import MappingNotApproved, ValidationFailed
from .models import Channel, OfflineMethod


@dataclass(frozen=True)
class ModeMapping:
    channel: str
    method: str | None
    istem_mode: str | None
    istem_method: str | None
    approved: bool
    note: str = ""


DEFAULT_MAPPINGS: tuple[ModeMapping, ...] = (
    ModeMapping("GATEWAY", None, "GATEWAY", None, True, "reference v1.0, section 2"),
    ModeMapping("OFFLINE", "NEFT_RTGS", "OFFLINE", "NEFT_RTGS", True, "reference v1.0, section 2"),
    ModeMapping("OFFLINE", "DEMAND_DRAFT", "OFFLINE", "DEMAND_DRAFT", True, "reference v1.0, section 2"),
    ModeMapping("OFFLINE", "PURCHASE_ORDER", "OFFLINE", "PURCHASE_ORDER", True, "reference v1.0, section 2"),
    ModeMapping("OFFLINE", "CREDIT_NOTE", "OFFLINE", "CREDIT_NOTE", True, "reference v1.0, section 2"),
    ModeMapping("ZERO_PAYMENT", None, "ZERO_PAYMENT", None, True, "reference v1.0, section 2"),
    ModeMapping("WALLET", None, "OFFLINE", "CREDIT_NOTE", False,
                "proposal: no wallet value exists in v1.0; needs I-STEM approval"),
    ModeMapping("GRANT", None, "OFFLINE", "PURCHASE_ORDER", False,
                "proposal: no grant value exists in v1.0; needs I-STEM approval"),
    ModeMapping("OFFLINE", "CASH", None, None, False,
                "no equivalent in v1.0; blocked until I-STEM approves a value"),
    ModeMapping("OFFLINE", "BANK_CHALLAN", None, None, False,
                "no equivalent in v1.0; blocked until I-STEM approves a value"),
)


class ModeMapper:
    def __init__(self, app_env: str, mapping_file: str | None = None):
        self.app_env = app_env
        rows = {(m.channel, m.method): m for m in DEFAULT_MAPPINGS}
        if mapping_file:
            for item in json.loads(Path(mapping_file).read_text(encoding="utf-8")):
                m = ModeMapping(**item)
                rows[(m.channel, m.method)] = m
        self._rows = rows

    def table(self) -> list[ModeMapping]:
        return list(self._rows.values())

    def resolve(self, channel: Channel, method: OfflineMethod | None) -> ModeMapping:
        if channel is Channel.OFFLINE and method is None:
            raise ValidationFailed("payment_method is required for OFFLINE payments")
        if channel is not Channel.OFFLINE and method is not None:
            raise ValidationFailed("payment_method applies to OFFLINE payments only")
        key = (channel.value, method.value if method else None)
        row = self._rows.get(key)
        if row is None or row.istem_mode is None:
            raise MappingNotApproved(
                f"{key[0]}{'/' + key[1] if key[1] else ''} has no I-STEM payment_mode mapping; "
                "configure one after I-STEM technical approval",
            )
        if not row.approved and self.app_env == "production":
            raise MappingNotApproved(
                f"{key[0]}{'/' + key[1] if key[1] else ''} maps to "
                f"{row.istem_mode}/{row.istem_method}, which I-STEM has not approved; "
                "refused in production",
            )
        return row

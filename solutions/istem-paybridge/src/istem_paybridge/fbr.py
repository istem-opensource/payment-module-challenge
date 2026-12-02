"""FBR validation: is this record well-formed, ours, and payable?"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from pydantic import ValidationError

from .errors import ValidationFailed
from .models import FBR_STAGES, Fbr


@dataclass
class FbrCheck:
    fbr: Fbr
    warnings: list[str] = field(default_factory=list)


def validate_fbr(
    payload: dict,
    *,
    expected_fbr_number: str | None = None,
    institution_id: int | None = None,
    payable_stages: list[str] | None = None,
) -> FbrCheck:
    """Validate an FBR payload. Raises ValidationFailed listing every hard error.

    Hard errors (payment refused): schema problems, wrong FBR or institution,
    a stage that is not payable, and breaches of the two formulas the reference
    defines (gst_amount and total_payable).
    Warnings (payment allowed, shown to the operator): arithmetic the reference
    does not define, so a mismatch may be legitimate."""
    try:
        fbr = Fbr.model_validate(payload)
    except ValidationError as exc:
        problems = [f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()]
        raise ValidationFailed("FBR payload does not match the schema", problems=problems) from exc

    errors: list[str] = []
    warnings: list[str] = []
    zero = Decimal("0.00")

    if expected_fbr_number is not None and fbr.fbr_number != str(expected_fbr_number):
        errors.append(f"fbr_number is {fbr.fbr_number}, expected {expected_fbr_number}")
    if institution_id is not None and fbr.cust_inst_id != institution_id:
        errors.append(f"FBR belongs to institution {fbr.cust_inst_id}, not {institution_id}")
    if fbr.fbr_stage not in FBR_STAGES:
        errors.append(f"unknown fbr_stage {fbr.fbr_stage!r}")
    elif payable_stages is not None and fbr.fbr_stage not in payable_stages:
        errors.append(f"fbr_stage {fbr.fbr_stage} is not payable (payable: {', '.join(payable_stages)})")
    if fbr.invoice_info not in {"REGULAR", "PROVISIONAL"}:
        errors.append(f"unknown invoice_info {fbr.invoice_info!r}")

    for name in ("usage_amount", "additional_amount", "other_amount", "discount_amount",
                 "base_amount", "cgst_amount", "sgst_amount", "igst_amount", "gst_amount",
                 "tds_amount", "total_payable"):
        if getattr(fbr, name) < zero:
            errors.append(f"{name} is negative")

    # Formulas stated in the reference.
    gst_sum = fbr.cgst_amount + fbr.sgst_amount + fbr.igst_amount
    if fbr.gst_amount != gst_sum:
        errors.append(f"gst_amount {fbr.gst_amount} != cgst + sgst + igst ({gst_sum})")
    if fbr.total_payable != fbr.base_amount + fbr.gst_amount:
        errors.append(
            f"total_payable {fbr.total_payable} != base_amount + gst_amount "
            f"({fbr.base_amount + fbr.gst_amount})"
        )
    if fbr.gst_type == "INTRASTATE":
        if fbr.igst_amount != zero:
            errors.append("INTRASTATE record carries an IGST amount")
    elif fbr.gst_type == "INTERSTATE":
        if fbr.cgst_amount != zero or fbr.sgst_amount != zero:
            errors.append("INTERSTATE record carries CGST/SGST amounts")
    else:
        errors.append(f"unknown gst_type {fbr.gst_type!r}")

    # Arithmetic the reference leaves undefined: reported, not enforced.
    derived_base = fbr.usage_amount + fbr.additional_amount + fbr.other_amount - fbr.discount_amount
    if fbr.base_amount != derived_base:
        warnings.append(
            f"base_amount {fbr.base_amount} differs from usage + additional + other - discount ({derived_base})"
        )
    if fbr.usage_amount != (fbr.rate_per_unit * fbr.usage_units).quantize(Decimal("0.01")):
        warnings.append("usage_amount differs from rate_per_unit x usage_units")
    if fbr.tds_amount != zero:
        warnings.append(
            f"TDS of {fbr.tds_amount} is recorded; total_payable is collected as stated by I-STEM"
        )

    if errors:
        raise ValidationFailed("FBR failed validation", problems=errors, fbr_number=fbr.fbr_number)
    return FbrCheck(fbr=fbr, warnings=warnings)

"""Requirement: FBR retrieval and validation."""
import pytest

from istem_paybridge.errors import ValidationFailed
from istem_paybridge.fbr import validate_fbr
from istem_paybridge.sandbox.mock_istem import SAMPLE_FBR, synthetic_fbr


def check(payload, **kw):
    kw.setdefault("institution_id", 42)
    kw.setdefault("payable_stages", ["SLOT_ALLOCATED", "EXECUTED"])
    return validate_fbr(payload, **kw)


def test_reference_sample_is_valid_and_payable():
    result = check(SAMPLE_FBR, expected_fbr_number="9999000123")
    assert str(result.fbr.total_payable) == "1180.00"
    assert result.fbr.booking_ref == "100123"  # as in the callback sample of the reference
    assert result.warnings == []


def test_interstate_record_is_valid():
    fbr = synthetic_fbr(201, gst_type="INTERSTATE", cgst_amount="0.00", sgst_amount="0.00",
                        igst_amount="180.00")
    assert check(fbr).fbr.gst_type == "INTERSTATE"


@pytest.mark.parametrize("override, expected", [
    ({"total_payable": "1200.00"}, "total_payable"),
    ({"gst_amount": "170.00", "total_payable": "1170.00"}, "gst_amount"),
    ({"fbr_stage": "CANCELLED"}, "not payable"),
    ({"fbr_stage": "PENDING"}, "not payable"),
    ({"fbr_stage": "REJECTED"}, "not payable"),
    ({"fbr_stage": "SOMETHING_ELSE"}, "unknown fbr_stage"),
    ({"cust_inst_id": 77}, "institution 77"),
    ({"igst_amount": "10.00", "gst_amount": "190.00", "total_payable": "1190.00"}, "INTRASTATE"),
    ({"gst_type": "NONE"}, "unknown gst_type"),
    ({"discount_amount": "-5.00"}, "negative"),
])
def test_invalid_records_are_refused(override, expected):
    with pytest.raises(ValidationFailed) as exc:
        check(synthetic_fbr(123, **override))
    assert any(expected in p for p in exc.value.details["problems"])


def test_wrong_fbr_number_is_refused():
    with pytest.raises(ValidationFailed):
        check(SAMPLE_FBR, expected_fbr_number="9999000999")


def test_missing_and_malformed_fields_are_schema_errors():
    broken = dict(SAMPLE_FBR)
    del broken["total_payable"]
    broken["base_amount"] = "one thousand"
    with pytest.raises(ValidationFailed) as exc:
        check(broken)
    problems = " ".join(exc.value.details["problems"])
    assert "total_payable" in problems and "base_amount" in problems


def test_undefined_arithmetic_is_a_warning_not_an_error():
    # base_amount's derivation is not defined in the reference, so it only warns.
    fbr = synthetic_fbr(123, additional_amount="50.00")
    result = check(fbr)
    assert any("base_amount" in w for w in result.warnings)


def test_fbr_endpoint_retrieves_from_istem(env):
    r = env.api.get("/v1/fbr/9999000123", headers=env.h("ops1"))
    assert r.status_code == 200 and r.json()["fbr"]["total_payable"] == "1180.00"
    assert ("GET", "/api/fbr/9999000123") in env.istem.requests


def test_fbr_endpoint_reports_unknown_and_invalid_records(env):
    assert env.api.get("/v1/fbr/1", headers=env.h("ops1")).status_code == 502  # I-STEM 404
    r = env.api.get("/v1/fbr/9999000303", headers=env.h("ops1"))
    assert r.status_code == 422 and r.json()["error"] == "validation_failed"

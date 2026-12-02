"""Reconciliation: bring local records, the gateway and I-STEM back in step and
list everything a person must look at."""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import select

from .db import InboundEvent, LedgerEntry, OutboxCallback, Payment, ReconRun
from .errors import ValidationFailed
from .models import Channel, Status
from .outbox import CallbackDispatcher
from .service import PaymentService
from .util import money, money_str, to_local_str

SETTLEMENT_COLUMNS = ("trans_ref_id", "amount", "status", "bank_ref")


def parse_settlement_csv(text: str) -> list[dict]:
    """Read a gateway settlement file: trans_ref_id,amount,status[,bank_ref]."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    missing = {"trans_ref_id", "amount", "status"} - set(reader.fieldnames or [])
    if missing:
        raise ValidationFailed(f"settlement file lacks columns: {', '.join(sorted(missing))}")
    rows = []
    for n, raw in enumerate(reader, start=2):
        try:
            rows.append({"trans_ref_id": raw["trans_ref_id"].strip(),
                         "amount": money(raw["amount"]),
                         "status": raw["status"].strip().upper(),
                         "bank_ref": (raw.get("bank_ref") or "").strip() or None})
        except (ValueError, AttributeError) as exc:
            raise ValidationFailed(f"settlement file line {n}: {exc}") from exc
    return rows


def run_reconciliation(service: PaymentService, dispatcher: CallbackDispatcher, actor: str,
                       settlement_rows: list[dict] | None = None) -> dict:
    tz = service.s.timezone
    report: dict = {
        "stale_gateway_payments": service.expire_stale(actor="system:reconciler"),
        "callback_dispatch": dispatcher.dispatch_due(),
    }

    settlement = None
    if settlement_rows is not None:
        settlement = {"matched": [], "amount_mismatch": [], "status_mismatch": [],
                      "missing_locally": [], "missing_in_settlement": []}
        seen = set()
        with service.Session.begin() as session:
            for row in settlement_rows:
                ref = row["trans_ref_id"]
                seen.add(ref)
                p = session.scalar(select(Payment).where(Payment.trans_ref_id == ref))
                item = {"trans_ref_id": ref, "settlement_amount": money_str(row["amount"]),
                        "settlement_status": row["status"]}
                if p is None:
                    settlement["missing_locally"].append(item)
                    continue
                item.update(local_amount=p.amount, local_status=p.status)
                settled_ok = row["status"] == "SUCCESS"
                if settled_ok != (p.status == Status.SUCCESS.value):
                    if settled_ok and p.review_flag is None:
                        # The bank holds money for a payment we closed or never confirmed.
                        p.review_flag = "LATE_SUCCESS" if p.status != Status.INITIATED.value \
                            else "UNCONFIRMED_SETTLEMENT"
                        service._event(session, p, actor, "SETTLEMENT_FLAGGED", p.status, None, item)
                    settlement["status_mismatch"].append(item)
                elif settled_ok and row["amount"] != money(p.amount):
                    if p.review_flag is None:
                        p.review_flag = "SETTLEMENT_AMOUNT_MISMATCH"
                        service._event(session, p, actor, "SETTLEMENT_FLAGGED", p.status, None, item)
                    settlement["amount_mismatch"].append(item)
                else:
                    settlement["matched"].append(item)
            for p in session.scalars(select(Payment).where(
                    Payment.channel == Channel.GATEWAY.value,
                    Payment.status == Status.SUCCESS.value)):
                if p.trans_ref_id not in seen:
                    settlement["missing_in_settlement"].append(
                        {"trans_ref_id": p.trans_ref_id, "local_amount": p.amount,
                         "transaction_date": to_local_str(p.transaction_date, tz)})
    report["gateway_settlement"] = settlement

    with service.Session() as session:
        totals: dict = defaultdict(lambda: {"count": 0, "amount": Decimal("0.00")})
        for p in session.scalars(select(Payment)):
            bucket = totals[f"{p.channel}:{p.status}"]
            bucket["count"] += 1
            bucket["amount"] += money(p.amount)
        report["totals"] = {k: {"count": v["count"], "amount": money_str(v["amount"])}
                            for k, v in sorted(totals.items())}

        report["needs_review"] = [
            {"trans_ref_id": p.trans_ref_id, "fbr_number": p.fbr_number, "status": p.status,
             "review_flag": p.review_flag, "amount": p.amount}
            for p in session.scalars(select(Payment).where(Payment.review_flag.is_not(None)))]

        report["awaiting_verification"] = [
            {"trans_ref_id": p.trans_ref_id, "fbr_number": p.fbr_number, "channel": p.channel,
             "since": to_local_str(p.status_updated_at, tz)}
            for p in session.scalars(select(Payment).where(
                Payment.status == Status.PENDING_VERIFICATION.value))]

        report["callbacks"] = {
            "pending": [r.event_id for r in session.scalars(
                select(OutboxCallback).where(OutboxCallback.state == "PENDING"))],
            "dead": [{"event_id": r.event_id, "response_code": r.response_code,
                      "last_error": r.last_error}
                     for r in session.scalars(
                         select(OutboxCallback).where(OutboxCallback.state == "DEAD"))],
        }

        # A successful payment whose SUCCESS callback I-STEM has not accepted yet.
        delivered = set(session.scalars(select(OutboxCallback.trans_ref_id).where(
            OutboxCallback.stat_pmt == "SUCCESS", OutboxCallback.state == "DELIVERED")))
        report["success_not_yet_acknowledged_by_istem"] = [
            p.trans_ref_id for p in session.scalars(
                select(Payment).where(Payment.status == Status.SUCCESS.value))
            if p.trans_ref_id not in delivered]

        # Every wallet/grant success must be backed by exactly one ledger debit.
        debits = defaultdict(int)
        for e in session.scalars(select(LedgerEntry).where(LedgerEntry.entry_type == "DEBIT")):
            debits[e.ref] += 1
        report["ledger_exceptions"] = [
            p.trans_ref_id for p in session.scalars(select(Payment).where(
                Payment.channel.in_([Channel.WALLET.value, Channel.GRANT.value]),
                Payment.status == Status.SUCCESS.value))
            if debits[p.trans_ref_id] != 1]

        # v1.0 of the reference has no refund status, so refunds stay local.
        report["refunds_not_reportable_to_istem"] = [
            {"trans_ref_id": p.trans_ref_id, "refund_status": p.refund_status,
             "refunded_amount": p.refunded_amount, "refund_ref": p.refund_ref}
            for p in session.scalars(select(Payment).where(Payment.refund_status != "NONE"))]

        report["orphan_gateway_notifications"] = [
            e.event_id for e in session.scalars(
                select(InboundEvent).where(InboundEvent.outcome == "unknown_payment"))]

    report["clean"] = not (
        report["needs_review"] or report["callbacks"]["dead"] or report["ledger_exceptions"]
        or report["orphan_gateway_notifications"]
        or (settlement and (settlement["amount_mismatch"] or settlement["status_mismatch"]
                            or settlement["missing_locally"] or settlement["missing_in_settlement"])))

    with service.Session.begin() as session:
        run = ReconRun(actor=actor, report=report)
        session.add(run)
        session.flush()
        report["run_id"] = run.id
    return report

"""Payment orchestration: the one place where a payment changes state.

Rules enforced here:
  * every status change goes through _transition(), which checks the state
    machine, writes the audit trail and queues the I-STEM callback in the same
    database transaction (transactional outbox);
  * a payment is reported as SUCCESS only on verified evidence: a signed
    gateway notification or gateway status enquiry with a matching amount, an
    authorised ledger debit, or a checker's approval of an offline instrument;
  * at most one live payment exists per FBR."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import ledger
from .config import Settings
from .db import (FbrRecord, IdempotencyKey, InboundEvent, OfflineInstrument, OutboxCallback,
                 Payment, PaymentEvent)
from .errors import (Conflict, Forbidden, InsufficientFunds, IstemUnavailable, NotFound,
                     PayBridgeError, ValidationFailed)
from .fbr import FbrCheck, validate_fbr
from .gateways.base import GatewayAdapter
from .istem_client import IstemClient
from .mapping import ModeMapper
from .models import ACTIVE, ALLOWED_TRANSITIONS, ISTEM_STATUS, TERMINAL, Channel, OfflineMethod, Status
from .util import money, money_str, parse_local, to_local_str, utcnow

log = logging.getLogger("paybridge.service")

REFUNDABLE_FLAGS = {"LATE_SUCCESS", "AMOUNT_MISMATCH"}


class PaymentService:
    def __init__(self, settings: Settings, session_factory, istem: IstemClient,
                 gateway: GatewayAdapter, mapper: ModeMapper):
        self.s = settings
        self.Session = session_factory
        self.istem = istem
        self.gateway = gateway
        self.mapper = mapper

    # ------------------------------------------------------------------ views
    def view(self, p: Payment) -> dict:
        tz = self.s.timezone
        return {
            "trans_ref_id": p.trans_ref_id, "fbr_number": p.fbr_number,
            "booking_ref": p.booking_ref, "channel": p.channel, "method": p.method,
            "istem_payment_mode": p.istem_mode, "istem_payment_method": p.istem_method,
            "amount": p.amount, "currency": p.currency, "status": p.status,
            "status_reason": p.status_reason, "status_updated_by": p.status_updated_by,
            "status_updated_at": to_local_str(p.status_updated_at, tz),
            "gateway_order_id": p.gateway_order_id, "redirect_url": p.redirect_url,
            "fund_ref_no": p.fund_ref_no,
            "transaction_date": to_local_str(p.transaction_date, tz) or None,
            "account_id": p.account_id, "maker": p.maker, "checker": p.checker,
            "authorised_by": p.authorised_by, "review_flag": p.review_flag,
            "refund_status": p.refund_status, "refunded_amount": p.refunded_amount,
            "refund_ref": p.refund_ref, "remarks": p.remarks,
            "created_by": p.created_by, "created_at": to_local_str(p.created_at, tz),
            "expires_at": to_local_str(p.expires_at, tz) or None,
        }

    def _load(self, session: Session, trans_ref_id: str) -> Payment:
        p = session.scalar(select(Payment).where(Payment.trans_ref_id == trans_ref_id))
        if p is None:
            raise NotFound(f"no payment {trans_ref_id}")
        return p

    def get(self, trans_ref_id: str) -> dict:
        with self.Session() as session:
            return self.view(self._load(session, trans_ref_id))

    def list(self, fbr_number: str | None = None, status: str | None = None,
             limit: int = 100) -> list[dict]:
        with self.Session() as session:
            q = select(Payment).order_by(Payment.id.desc()).limit(min(limit, 500))
            if fbr_number:
                q = q.where(Payment.fbr_number == fbr_number)
            if status:
                q = q.where(Payment.status == status)
            return [self.view(p) for p in session.scalars(q)]

    def history(self, trans_ref_id: str) -> list[dict]:
        with self.Session() as session:
            self._load(session, trans_ref_id)
            rows = session.scalars(select(PaymentEvent)
                                   .where(PaymentEvent.trans_ref_id == trans_ref_id)
                                   .order_by(PaymentEvent.id))
            return [{"at": to_local_str(e.at, self.s.timezone), "actor": e.actor,
                     "action": e.action, "from_status": e.from_status,
                     "to_status": e.to_status, "detail": e.detail} for e in rows]

    # ------------------------------------------------------- state machine
    def _event(self, session: Session, p: Payment, actor: str, action: str,
               from_status: str | None = None, to_status: str | None = None,
               detail: dict | None = None) -> None:
        session.add(PaymentEvent(trans_ref_id=p.trans_ref_id, actor=actor, action=action,
                                 from_status=from_status, to_status=to_status, detail=detail))

    def _transition(self, session: Session, p: Payment, to: Status, actor: str,
                    reason: str | None = None, detail: dict | None = None) -> None:
        current = Status(p.status)
        if to not in ALLOWED_TRANSITIONS[current]:
            raise Conflict(f"payment {p.trans_ref_id} is {current.value}; cannot move to {to.value}",
                           trans_ref_id=p.trans_ref_id, status=current.value)
        p.status = to.value
        p.status_reason = reason
        p.status_updated_by = actor
        p.status_updated_at = utcnow()
        p.active_key = p.fbr_number if to in ACTIVE else None
        self._event(session, p, actor, "STATUS_CHANGE", current.value, to.value,
                    {"reason": reason, **(detail or {})} if (reason or detail) else None)
        if p.istem_registered and to in ISTEM_STATUS:
            self._enqueue_callback(session, p, to)
        log.info("payment %s: %s -> %s by %s", p.trans_ref_id, current.value, to.value, actor)

    def _enqueue_callback(self, session: Session, p: Payment, status: Status) -> None:
        stat_pmt = ISTEM_STATUS[status]
        tz = self.s.timezone
        if stat_pmt == "SUCCESS" or stat_pmt == "PENDING_VERIFICATION":
            amount_paid = p.amount
        else:
            amount_paid = "0.00"
        remarks = p.remarks or ""
        if status is Status.EXPIRED:
            remarks = (remarks + " timed out").strip()
        elif p.status_reason and stat_pmt in ("FAILED", "CANCELLED"):
            remarks = (remarks + " " + p.status_reason).strip()
        payload = {
            "trans_ref_id": p.trans_ref_id,
            "stat_pmt": stat_pmt,
            "amount_paid": amount_paid,
            "currency": p.currency,
            "booking_ref": p.booking_ref,
            # callback_time is stamped by the dispatcher at the moment of sending
            "status_updated_by": p.status_updated_by,
            "status_updated_at": to_local_str(p.status_updated_at, tz),
            "transaction_date": to_local_str(p.transaction_date or p.status_updated_at, tz),
            "fund_ref_no": p.fund_ref_no or p.gateway_order_id or "NA",
            "fbr_number": p.fbr_number,
        }
        if p.inv_number:
            payload["inv_number"] = p.inv_number
        if remarks:
            payload["remarks"] = remarks[:255]
        session.add(OutboxCallback(event_id=f"{p.trans_ref_id}:{stat_pmt}",
                                   trans_ref_id=p.trans_ref_id, stat_pmt=stat_pmt,
                                   payload=payload))

    # ---------------------------------------------------------------- FBR
    def _store_fbr(self, payload: dict, expected: str | None) -> FbrCheck:
        check = validate_fbr(payload, expected_fbr_number=expected,
                             institution_id=self.s.institution_id,
                             payable_stages=self.s.payable_stages)
        data = json.loads(check.fbr.model_dump_json())
        for attempt in (1, 2):
            try:
                with self.Session.begin() as session:
                    rec = session.get(FbrRecord, check.fbr.fbr_number)
                    if rec is None:
                        session.add(FbrRecord(fbr_number=check.fbr.fbr_number, payload=data,
                                              total_payable=money_str(check.fbr.total_payable)))
                    else:
                        rec.payload, rec.total_payable, rec.fetched_at = (
                            data, money_str(check.fbr.total_payable), utcnow())
                break
            except IntegrityError:
                # Another request cached the same FBR first; update it instead.
                if attempt == 2:
                    raise
        return check

    def fetch_fbr(self, fbr_number: str) -> FbrCheck:
        """Retrieve the FBR from I-STEM, validate it and cache the validated copy."""
        return self._store_fbr(self.istem.get_fbr(fbr_number), fbr_number)

    # ---------------------------------------------------------- initiation
    def initiate(self, *, fbr_number: str, channel: str, actor: str, method: str | None = None,
                 account_id: str | None = None, idempotency_key: str | None = None,
                 remarks: str | None = None) -> dict:
        try:
            ch = Channel(channel)
            meth = OfflineMethod(method) if method else None
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        mapping = self.mapper.resolve(ch, meth)

        request_hash = hashlib.sha256(json.dumps(
            [fbr_number, ch.value, meth.value if meth else None, account_id]).encode()).hexdigest()
        if idempotency_key:
            with self.Session() as session:
                seen = session.get(IdempotencyKey, idempotency_key)
                if seen is not None:
                    if seen.request_hash != request_hash:
                        raise Conflict("Idempotency-Key was already used for a different request")
                    return self.view(self._load(session, seen.trans_ref_id))

        check = self.fetch_fbr(fbr_number)
        fbr = check.fbr
        amount = fbr.total_payable
        zero = Decimal("0.00")
        if ch is Channel.ZERO_PAYMENT and amount != zero:
            raise ValidationFailed(f"ZERO_PAYMENT requested but total_payable is {amount}")
        if ch is not Channel.ZERO_PAYMENT and amount == zero:
            raise ValidationFailed("total_payable is 0.00; use ZERO_PAYMENT")
        if ch in (Channel.WALLET, Channel.GRANT):
            if not account_id:
                raise ValidationFailed(f"account_id is required for {ch.value} payments")
            with self.Session() as session:
                acct = ledger.get_account(session, account_id, ch.value)
                ledger.check_funds(acct, amount, self.s.currency)
        elif account_id:
            raise ValidationFailed("account_id applies to WALLET and GRANT payments only")

        # 1. Create the local record. The unique active_key refuses a second
        #    live payment for this FBR even under concurrent requests.
        try:
            with self.Session.begin() as session:
                live = session.scalar(select(Payment).where(Payment.active_key == fbr.fbr_number))
                if live is not None:
                    raise Conflict(
                        f"FBR {fbr.fbr_number} already has payment {live.trans_ref_id} ({live.status})",
                        trans_ref_id=live.trans_ref_id, status=live.status)
                p = Payment(fbr_number=fbr.fbr_number, booking_ref=fbr.booking_ref,
                            active_key=fbr.fbr_number, channel=ch.value,
                            method=meth.value if meth else None, istem_mode=mapping.istem_mode,
                            istem_method=mapping.istem_method, amount=money_str(amount),
                            currency=self.s.currency, status=Status.CREATED.value,
                            status_updated_by=actor, account_id=account_id, remarks=remarks,
                            created_by=actor)
                session.add(p)
                session.flush()
                p.trans_ref_id = f"{self.s.trans_ref_prefix}{p.id:011d}"
                if idempotency_key:
                    session.add(IdempotencyKey(key=idempotency_key, request_hash=request_hash,
                                               trans_ref_id=p.trans_ref_id))
                self._event(session, p, actor, "CREATED", None, Status.CREATED.value,
                            {"fbr_warnings": check.warnings} if check.warnings else None)
                trans_ref_id = p.trans_ref_id
        except IntegrityError as exc:
            raise Conflict(f"FBR {fbr.fbr_number} already has a live payment or the "
                           "Idempotency-Key is in use") from exc

        # 2. Register the payment with I-STEM before any money can move.
        fields = {"trans_ref_id": trans_ref_id, "booking_ref": fbr.booking_ref,
                  "fbr_number": fbr.fbr_number, "payment_mode": mapping.istem_mode,
                  "amount": money_str(amount), "currency": self.s.currency}
        if mapping.istem_method:
            fields["payment_method"] = mapping.istem_method
        try:
            self.istem.save_payment_details(fields)
        except PayBridgeError as exc:
            with self.Session.begin() as session:
                p = self._load(session, trans_ref_id)
                if isinstance(exc, IstemUnavailable):
                    # The request may have reached I-STEM; a person must confirm.
                    p.review_flag = "ISTEM_REGISTRATION_UNCONFIRMED"
                self._transition(session, p, Status.FAILED, "system",
                                 "ISTEM_REGISTRATION_FAILED", {"error": exc.message})
                if idempotency_key:  # let the caller retry with the same key
                    key = session.get(IdempotencyKey, idempotency_key)
                    if key is not None:
                        session.delete(key)
            raise

        # 3. Channel-specific first step.
        order = None
        order_error = None
        if ch is Channel.GATEWAY:
            try:
                order = self.gateway.create_order(trans_ref_id, amount, self.s.currency,
                                                  fbr.fbr_number)
            except Exception as exc:  # any gateway failure fails the payment cleanly
                order_error = f"{type(exc).__name__}: {exc}"

        with self.Session.begin() as session:
            p = self._load(session, trans_ref_id)
            p.istem_registered = True
            if order_error:
                self._transition(session, p, Status.FAILED, "system", "GATEWAY_ORDER_FAILED",
                                 {"error": order_error})
            else:
                if order is not None:
                    p.gateway_order_id = order.order_id
                    p.redirect_url = order.redirect_url
                    p.expires_at = utcnow() + timedelta(minutes=self.s.gateway_pending_timeout_min)
                self._transition(session, p, Status.INITIATED, actor)
                if ch is Channel.ZERO_PAYMENT:
                    p.fund_ref_no = f"ZERO-{trans_ref_id}"
                    p.transaction_date = utcnow()
                    self._transition(session, p, Status.SUCCESS, actor, "ZERO_PAYMENT")
            return self.view(p)

    # -------------------------------------------------------------- gateway
    def handle_gateway_webhook(self, headers: dict[str, str], body: bytes) -> dict:
        event = self.gateway.parse_webhook(headers, body)  # raises SignatureInvalid
        source = self.gateway.name
        try:
            with self.Session.begin() as session:
                if session.get(InboundEvent, (source, event.event_id)) is not None:
                    return {"outcome": "duplicate_event", "event_id": event.event_id}
                q = select(Payment).where(Payment.channel == Channel.GATEWAY.value)
                if event.order_id:
                    q = q.where(Payment.gateway_order_id == event.order_id)
                elif event.trans_ref_id:
                    q = q.where(Payment.trans_ref_id == event.trans_ref_id)
                else:
                    q = q.where(Payment.id == -1)
                p = session.scalar(q)
                if p is None or (event.trans_ref_id and p.trans_ref_id != event.trans_ref_id):
                    outcome, ref = "unknown_payment", None
                else:
                    outcome = self._apply_gateway_result(
                        session, p, event.status, event.amount, event.currency, event.bank_ref,
                        event.paid_at, "system:gateway-webhook", event.reason)
                    ref = p.trans_ref_id
                session.add(InboundEvent(source=source, event_id=event.event_id,
                                         trans_ref_id=ref, outcome=outcome))
        except IntegrityError:
            # Two deliveries of the same event raced; the other one won.
            return {"outcome": "duplicate_event", "event_id": event.event_id}
        return {"outcome": outcome, "event_id": event.event_id, "trans_ref_id": ref}

    def _apply_gateway_result(self, session: Session, p: Payment, result: str,
                              amount: Decimal | None, currency: str | None,
                              bank_ref: str | None, paid_at: datetime | None,
                              actor: str, reason: str | None = None) -> str:
        current = Status(p.status)
        if result == "PENDING":
            if current is Status.INITIATED:
                self._transition(session, p, Status.PENDING_VERIFICATION, actor, "GATEWAY_PENDING")
                return "pending"
            return "ignored"
        target = {"SUCCESS": Status.SUCCESS, "FAILED": Status.FAILED,
                  "CANCELLED": Status.CANCELLED}.get(result)
        if target is None:
            return "ignored"

        if current in TERMINAL:
            if current is target:
                return "duplicate_notification"
            if target is Status.SUCCESS:
                # Money arrived for a payment already closed. Never silently
                # flip it; flag it so a person refunds or re-books.
                p.review_flag = "LATE_SUCCESS"
                p.fund_ref_no = p.fund_ref_no or bank_ref
                self._event(session, p, actor, "LATE_SUCCESS_FLAGGED", current.value, None,
                            {"amount": money_str(amount) if amount is not None else None,
                             "bank_ref": bank_ref})
                return "late_success_flagged"
            if current is Status.SUCCESS:
                p.review_flag = "CONFLICTING_NOTIFICATION"
                self._event(session, p, actor, "CONFLICT_FLAGGED", current.value, None,
                            {"gateway_status": result})
                return "conflict_flagged"
            return "ignored_after_terminal"

        if target is Status.SUCCESS:
            if amount is None or amount != money(p.amount) or (currency or "") != p.currency:
                p.review_flag = "AMOUNT_MISMATCH"
                p.fund_ref_no = bank_ref
                detail = {"expected": p.amount, "received": money_str(amount) if amount is not None else None,
                          "currency": currency, "bank_ref": bank_ref}
                if current is Status.INITIATED:
                    self._transition(session, p, Status.PENDING_VERIFICATION, actor,
                                     "AMOUNT_MISMATCH", detail)
                else:
                    self._event(session, p, actor, "AMOUNT_MISMATCH_FLAGGED", current.value, None, detail)
                return "amount_mismatch_flagged"
            p.fund_ref_no = bank_ref or p.gateway_order_id
            p.transaction_date = paid_at or utcnow()
            self._transition(session, p, Status.SUCCESS, actor)
            return "success"

        self._transition(session, p, target, actor, reason or f"GATEWAY_{result}")
        return result.lower()

    def expire_stale(self, now: datetime | None = None, actor: str = "system:reconciler") -> dict:
        """Resolve gateway payments past their deadline by asking the gateway."""
        now = now or utcnow()
        summary = {"checked": 0, "resolved": 0, "expired": 0, "enquiry_errors": 0}
        with self.Session() as session:
            refs = list(session.scalars(
                select(Payment.trans_ref_id).where(
                    Payment.channel == Channel.GATEWAY.value,
                    Payment.status.in_([Status.INITIATED.value, Status.PENDING_VERIFICATION.value]),
                    Payment.expires_at.is_not(None), Payment.expires_at < now)))
        for ref in refs:
            summary["checked"] += 1
            with self.Session.begin() as session:
                p = self._load(session, ref)
                if Status(p.status) in TERMINAL or p.review_flag == "AMOUNT_MISMATCH":
                    continue
                try:
                    gs = self.gateway.fetch_status(p.gateway_order_id)
                except Exception as exc:
                    summary["enquiry_errors"] += 1
                    log.warning("status enquiry failed for %s: %s", ref, type(exc).__name__)
                    continue
                if gs.status in ("SUCCESS", "FAILED", "CANCELLED"):
                    self._apply_gateway_result(session, p, gs.status, gs.amount, gs.currency,
                                               gs.bank_ref, gs.paid_at, actor, "STATUS_ENQUIRY")
                    summary["resolved"] += 1
                else:
                    self._transition(session, p, Status.EXPIRED, actor, "TIMED_OUT")
                    summary["expired"] += 1
        return summary

    # ------------------------------------------------------- wallet / grant
    def authorise(self, trans_ref_id: str, approver: str) -> dict:
        insufficient: InsufficientFunds | None = None
        with self.Session.begin() as session:
            p = self._load(session, trans_ref_id)
            if p.channel not in (Channel.WALLET.value, Channel.GRANT.value):
                raise ValidationFailed("only WALLET and GRANT payments are authorised this way")
            if p.status == Status.SUCCESS.value:
                return self.view(p)  # idempotent repeat
            if p.status != Status.INITIATED.value:
                raise Conflict(f"payment {trans_ref_id} is {p.status}", status=p.status)
            if approver == p.created_by:
                raise Forbidden("the person who initiated a debit cannot authorise it")
            try:
                entry = ledger.debit(session, p.account_id, p.channel, money(p.amount),
                                     p.currency, trans_ref_id, approver)
            except InsufficientFunds as exc:
                insufficient = exc
                self._transition(session, p, Status.FAILED, approver, "INSUFFICIENT_FUNDS")
            else:
                p.authorised_by = approver
                p.fund_ref_no = f"LEDGER-{entry.id:08d}"
                p.transaction_date = utcnow()
                self._transition(session, p, Status.SUCCESS, approver)
                return self.view(p)
        raise insufficient

    # -------------------------------------------------------------- offline
    def submit_offline(self, trans_ref_id: str, maker: str, reference: str, amount,
                       instrument_date: str | None = None, remarks: str | None = None) -> dict:
        reference = (reference or "").strip().upper()
        if not reference:
            raise ValidationFailed("the UTR / instrument reference is required")
        try:
            paid = money(amount)
        except ValueError as exc:
            raise ValidationFailed(str(exc)) from exc
        try:
            with self.Session.begin() as session:
                p = self._load(session, trans_ref_id)
                if p.channel != Channel.OFFLINE.value:
                    raise ValidationFailed("not an OFFLINE payment")
                if p.status == Status.PENDING_VERIFICATION.value and p.fund_ref_no == reference:
                    return self.view(p)  # idempotent repeat
                if p.status != Status.INITIATED.value:
                    raise Conflict(f"payment {trans_ref_id} is {p.status}", status=p.status)
                if paid != money(p.amount):
                    raise ValidationFailed(
                        f"instrument amount {paid} differs from the amount payable {p.amount}")
                used = session.get(OfflineInstrument, (p.method, reference))
                if used is not None and not used.released:
                    raise Conflict(f"{p.method} reference {reference} is already recorded "
                                   f"against {used.trans_ref_id}", trans_ref_id=used.trans_ref_id)
                if used is None:
                    session.add(OfflineInstrument(method=p.method, reference=reference,
                                                  trans_ref_id=trans_ref_id))
                else:
                    used.trans_ref_id, used.released = trans_ref_id, False
                p.maker = maker
                p.fund_ref_no = reference
                p.transaction_date = (parse_local(instrument_date, self.s.timezone)
                                      if instrument_date else utcnow())
                if remarks:
                    p.remarks = remarks
                self._transition(session, p, Status.PENDING_VERIFICATION, maker, "AWAITING_CHECKER")
                return self.view(p)
        except IntegrityError as exc:
            raise Conflict(f"reference {reference} was recorded concurrently") from exc

    def verify_offline(self, trans_ref_id: str, checker: str, approve: bool,
                       remarks: str | None = None) -> dict:
        with self.Session.begin() as session:
            p = self._load(session, trans_ref_id)
            if p.channel != Channel.OFFLINE.value:
                raise ValidationFailed("not an OFFLINE payment")
            if approve and p.status == Status.SUCCESS.value and p.checker == checker:
                return self.view(p)  # idempotent repeat
            if p.status != Status.PENDING_VERIFICATION.value:
                raise Conflict(f"payment {trans_ref_id} is {p.status}", status=p.status)
            if checker == p.maker:
                raise Forbidden("maker-checker: the maker cannot verify their own entry")
            p.checker = checker
            if approve:
                self._transition(session, p, Status.SUCCESS, checker, None,
                                 {"checker_remarks": remarks} if remarks else None)
            else:
                inst = session.get(OfflineInstrument, (p.method, p.fund_ref_no))
                if inst is not None:
                    inst.released = True
                self._transition(session, p, Status.FAILED, checker,
                                 ("REJECTED_BY_CHECKER: " + (remarks or "")).strip(": "))
            return self.view(p)

    # ------------------------------------------------------ cancel / refund
    def cancel(self, trans_ref_id: str, actor: str, reason: str | None = None) -> dict:
        with self.Session.begin() as session:
            p = self._load(session, trans_ref_id)
            if p.status == Status.CANCELLED.value:
                return self.view(p)
            if p.channel == Channel.GATEWAY.value and p.gateway_order_id:
                # Never cancel an order the gateway has already collected on.
                try:
                    gs = self.gateway.fetch_status(p.gateway_order_id)
                except Exception:
                    gs = None
                if gs is not None and gs.status == "SUCCESS":
                    outcome = self._apply_gateway_result(session, p, "SUCCESS", gs.amount,
                                                         gs.currency, gs.bank_ref, gs.paid_at,
                                                         "system:status-enquiry")
                    result = self.view(p)
                    result["cancel_refused"] = f"gateway reports the order as paid ({outcome})"
                    return result
            if p.channel == Channel.OFFLINE.value and p.fund_ref_no:
                inst = session.get(OfflineInstrument, (p.method, p.fund_ref_no))
                if inst is not None:
                    inst.released = True
            self._transition(session, p, Status.CANCELLED, actor, reason or "CANCELLED_BY_OPERATOR")
            return self.view(p)

    def refund(self, trans_ref_id: str, actor: str, reason: str, amount=None,
               reference: str | None = None) -> dict:
        with self.Session.begin() as session:
            p = self._load(session, trans_ref_id)
            if p.refund_status == "REFUNDED":
                return self.view(p)
            paid = p.status == Status.SUCCESS.value
            if not paid and p.review_flag not in REFUNDABLE_FLAGS:
                raise Conflict(f"payment {trans_ref_id} is {p.status}; nothing was collected to refund")
            if amount is None:
                if not paid:
                    raise ValidationFailed("amount is required: the sum received differs from the amount payable")
                amt = money(p.amount)
            else:
                amt = money(amount)
            if amt <= 0 or (paid and amt > money(p.amount)):
                raise ValidationFailed("refund amount must be positive and no more than the amount paid")

            if p.channel == Channel.GATEWAY.value:
                ref = self.gateway.refund(p.gateway_order_id, amt, reason)
            elif p.channel in (Channel.WALLET.value, Channel.GRANT.value):
                ref = f"LEDGER-{ledger.reverse(session, p.account_id, amt, trans_ref_id, actor).id:08d}"
            elif p.channel == Channel.OFFLINE.value:
                if not reference:
                    raise ValidationFailed("reference of the outgoing refund is required for OFFLINE payments")
                ref = reference.strip().upper()
            else:
                raise ValidationFailed("a zero payment has nothing to refund")

            if p.status == Status.PENDING_VERIFICATION.value:  # AMOUNT_MISMATCH held for review
                self._transition(session, p, Status.FAILED, actor, "AMOUNT_MISMATCH_REFUNDED")
            p.refund_status = "REFUNDED" if (not paid or amt == money(p.amount)) else "PARTIAL"
            p.refunded_amount = money_str(amt)
            p.refund_ref = ref
            if p.review_flag in REFUNDABLE_FLAGS:
                p.review_flag = None
            self._event(session, p, actor, "REFUND", None, None,
                        {"amount": money_str(amt), "reason": reason, "refund_ref": ref})
            return self.view(p)

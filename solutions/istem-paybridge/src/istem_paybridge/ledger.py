"""Institutional wallet and project-grant ledger.

A debit is authorised by a named approver of the account, checks the balance,
and is idempotent on the payment reference. The balance update is a
compare-and-swap on a version counter, so two concurrent debits cannot both
spend the same funds on any supported database."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .db import LedgerAccount, LedgerEntry
from .errors import Conflict, Forbidden, InsufficientFunds, NotFound, ValidationFailed
from .util import money, money_str


def get_account(session: Session, account_id: str, kind: str) -> LedgerAccount:
    acct = session.get(LedgerAccount, account_id)
    if acct is None or acct.kind != kind:
        raise NotFound(f"no {kind.lower()} account {account_id!r}")
    if not acct.active:
        raise ValidationFailed(f"account {account_id} is inactive")
    return acct


def check_funds(acct: LedgerAccount, amount: Decimal, currency: str) -> None:
    if acct.currency != currency:
        raise ValidationFailed(f"account currency {acct.currency} differs from {currency}")
    if money(acct.balance) < amount:
        raise InsufficientFunds(
            f"account {acct.account_id} has insufficient balance",
            available=acct.balance, required=money_str(amount),
        )


def debit(session: Session, account_id: str, kind: str, amount: Decimal, currency: str,
          ref: str, approver: str) -> LedgerEntry:
    existing = session.scalar(select(LedgerEntry).where(
        LedgerEntry.account_id == account_id, LedgerEntry.ref == ref,
        LedgerEntry.entry_type == "DEBIT"))
    if existing is not None:
        return existing  # idempotent: this payment was already debited
    for _ in range(5):
        acct = get_account(session, account_id, kind)
        if approver not in (acct.approvers or []):
            raise Forbidden(f"{approver} is not an approver of account {account_id}")
        check_funds(acct, amount, currency)
        new_balance = money_str(money(acct.balance) - amount)
        result = session.execute(
            update(LedgerAccount)
            .where(LedgerAccount.account_id == account_id, LedgerAccount.version == acct.version)
            .values(balance=new_balance, version=acct.version + 1)
        )
        if result.rowcount == 1:
            entry = LedgerEntry(account_id=account_id, ref=ref, entry_type="DEBIT",
                                amount=money_str(amount), authorised_by=approver)
            session.add(entry)
            session.flush()
            return entry
        session.expire(acct)  # lost the race; reload and try again
    raise Conflict(f"account {account_id} is busy; retry the authorisation")


def reverse(session: Session, account_id: str, amount: Decimal, ref: str, actor: str) -> LedgerEntry:
    existing = session.scalar(select(LedgerEntry).where(
        LedgerEntry.account_id == account_id, LedgerEntry.ref == ref,
        LedgerEntry.entry_type == "REVERSAL"))
    if existing is not None:
        return existing
    for _ in range(5):
        acct = session.get(LedgerAccount, account_id)
        if acct is None:
            raise NotFound(f"no account {account_id!r}")
        result = session.execute(
            update(LedgerAccount)
            .where(LedgerAccount.account_id == account_id, LedgerAccount.version == acct.version)
            .values(balance=money_str(money(acct.balance) + amount), version=acct.version + 1)
        )
        if result.rowcount == 1:
            entry = LedgerEntry(account_id=account_id, ref=ref, entry_type="REVERSAL",
                                amount=money_str(amount), authorised_by=actor)
            session.add(entry)
            session.flush()
            return entry
        session.expire(acct)
    raise Conflict(f"account {account_id} is busy; retry the reversal")

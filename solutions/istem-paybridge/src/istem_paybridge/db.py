"""Persistence. SQLAlchemy keeps the module portable across SQLite (sandbox),
PostgreSQL and MySQL/MariaDB. Monetary values are stored as fixed two-decimal
strings so no backend can introduce floating-point drift."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (JSON, Boolean, DateTime, ForeignKey, Integer, String, Text,
                        UniqueConstraint, create_engine, event)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from .util import utcnow


class Base(DeclarativeBase):
    pass


class FbrRecord(Base):
    __tablename__ = "fbr_records"
    fbr_number: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON)
    total_payable: Mapped[str] = mapped_column(String(20))
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trans_ref_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    fbr_number: Mapped[str] = mapped_column(String(32), index=True)
    booking_ref: Mapped[str] = mapped_column(String(32))
    # Equals fbr_number while the payment blocks a second one, NULL otherwise.
    # The unique constraint makes "one live payment per FBR" a database guarantee.
    active_key: Mapped[str | None] = mapped_column(String(32), unique=True)
    channel: Mapped[str] = mapped_column(String(16))
    method: Mapped[str | None] = mapped_column(String(24))
    istem_mode: Mapped[str] = mapped_column(String(16))
    istem_method: Mapped[str | None] = mapped_column(String(24))
    amount: Mapped[str] = mapped_column(String(20))
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(String(24), index=True)
    status_reason: Mapped[str | None] = mapped_column(String(255))
    status_updated_by: Mapped[str] = mapped_column(String(64))
    status_updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    istem_registered: Mapped[bool] = mapped_column(Boolean, default=False)
    gateway_order_id: Mapped[str | None] = mapped_column(String(64), index=True)
    redirect_url: Mapped[str | None] = mapped_column(String(512))
    fund_ref_no: Mapped[str | None] = mapped_column(String(64))
    transaction_date: Mapped[datetime | None] = mapped_column(DateTime)
    account_id: Mapped[str | None] = mapped_column(String(64))
    maker: Mapped[str | None] = mapped_column(String(64))
    checker: Mapped[str | None] = mapped_column(String(64))
    authorised_by: Mapped[str | None] = mapped_column(String(64))
    inv_number: Mapped[str | None] = mapped_column(String(64))
    remarks: Mapped[str | None] = mapped_column(String(255))
    review_flag: Mapped[str | None] = mapped_column(String(64), index=True)
    refund_status: Mapped[str] = mapped_column(String(16), default="NONE")
    refunded_amount: Mapped[str] = mapped_column(String(20), default="0.00")
    refund_ref: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime)


class PaymentEvent(Base):
    """Append-only audit trail of every status change and notable action."""

    __tablename__ = "payment_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    trans_ref_id: Mapped[str] = mapped_column(String(40), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(48))
    from_status: Mapped[str | None] = mapped_column(String(24))
    to_status: Mapped[str | None] = mapped_column(String(24))
    detail: Mapped[dict | None] = mapped_column(JSON)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    trans_ref_id: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InboundEvent(Base):
    """Gateway notifications already processed; the primary key rejects replays."""

    __tablename__ = "inbound_events"
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    trans_ref_id: Mapped[str | None] = mapped_column(String(40))
    outcome: Mapped[str] = mapped_column(String(48))
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OutboxCallback(Base):
    """Status callbacks owed to I-STEM. Written in the same transaction as the
    status change, delivered by the dispatcher with retries."""

    __tablename__ = "outbox_callbacks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(96), unique=True)
    trans_ref_id: Mapped[str] = mapped_column(String(40), index=True)
    stat_pmt: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(12), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text)
    response_code: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)


class LedgerAccount(Base):
    """An institutional wallet or a project grant ledger."""

    __tablename__ = "ledger_accounts"
    account_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))  # WALLET | GRANT
    name: Mapped[str] = mapped_column(String(128))
    balance: Mapped[str] = mapped_column(String(20))
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    approvers: Mapped[list] = mapped_column(JSON, default=list)
    version: Mapped[int] = mapped_column(Integer, default=0)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (UniqueConstraint("account_id", "ref", "entry_type"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("ledger_accounts.account_id"))
    ref: Mapped[str] = mapped_column(String(40))
    entry_type: Mapped[str] = mapped_column(String(10))  # DEBIT | REVERSAL
    amount: Mapped[str] = mapped_column(String(20))
    authorised_by: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OfflineInstrument(Base):
    """One row per UTR / DD / PO / credit-note number; blocks reuse of an instrument."""

    __tablename__ = "offline_instruments"
    method: Mapped[str] = mapped_column(String(24), primary_key=True)
    reference: Mapped[str] = mapped_column(String(64), primary_key=True)
    trans_ref_id: Mapped[str] = mapped_column(String(40))
    released: Mapped[bool] = mapped_column(Boolean, default=False)


class ReconRun(Base):
    __tablename__ = "recon_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    actor: Mapped[str] = mapped_column(String(64))
    report: Mapped[dict] = mapped_column(JSON)


def make_engine(database_url: str):
    kwargs = {}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in database_url or database_url.rstrip("/") == "sqlite:":
            from sqlalchemy.pool import StaticPool

            kwargs["poolclass"] = StaticPool
    engine = create_engine(database_url, future=True, **kwargs)
    if database_url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()
    return engine


def make_session_factory(engine):
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False, future=True)

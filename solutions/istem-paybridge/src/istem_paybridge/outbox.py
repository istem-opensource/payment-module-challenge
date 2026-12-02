"""Delivery of status callbacks to I-STEM with retry, back-off and dead-lettering.

Callbacks for one payment are delivered in the order they were produced: a
later status is never sent while an earlier one is still waiting."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from .config import Settings
from .db import OutboxCallback
from .errors import IstemAuthError, IstemRejected, IstemUnavailable, NotFound
from .istem_client import IstemClient
from .util import to_local_str, utcnow

log = logging.getLogger("paybridge.outbox")


class CallbackDispatcher:
    def __init__(self, settings: Settings, session_factory, istem: IstemClient):
        self.s = settings
        self.Session = session_factory
        self.istem = istem

    def _backoff(self, attempts: int) -> timedelta:
        seconds = min(self.s.callback_backoff_cap_s,
                      self.s.callback_backoff_base_s * (2 ** max(attempts - 1, 0)))
        return timedelta(seconds=seconds)

    def dispatch_due(self, now: datetime | None = None, limit: int = 200) -> dict:
        now = now or utcnow()
        summary = {"delivered": 0, "retry_scheduled": 0, "dead": 0, "held_for_order": 0}
        with self.Session() as session:
            ids = list(session.scalars(
                select(OutboxCallback.id)
                .where(OutboxCallback.state == "PENDING", OutboxCallback.next_attempt_at <= now)
                .order_by(OutboxCallback.id).limit(limit)))
        for row_id in ids:
            with self.Session.begin() as session:
                row = session.get(OutboxCallback, row_id)
                if row is None or row.state != "PENDING":
                    continue
                earlier = session.scalar(
                    select(OutboxCallback.id).where(
                        OutboxCallback.trans_ref_id == row.trans_ref_id,
                        OutboxCallback.state == "PENDING", OutboxCallback.id < row.id))
                if earlier is not None:
                    summary["held_for_order"] += 1
                    continue
                payload = dict(row.payload)
                payload["callback_time"] = to_local_str(now, self.s.timezone)
                row.attempts += 1
                try:
                    row.response_code = self.istem.send_callback(payload)
                except (IstemUnavailable, IstemAuthError) as exc:
                    row.last_error = exc.message
                    row.response_code = exc.details.get("status_code")
                    if row.attempts >= self.s.callback_max_attempts:
                        row.state = "DEAD"
                        summary["dead"] += 1
                        log.error("callback %s abandoned after %d attempts", row.event_id, row.attempts)
                    else:
                        row.next_attempt_at = now + self._backoff(row.attempts)
                        summary["retry_scheduled"] += 1
                except IstemRejected as exc:
                    # A 4xx will not improve with repetition: park it for a person.
                    row.last_error = f"{exc.message}: {exc.details.get('body', '')}"[:1000]
                    row.response_code = exc.details.get("status_code")
                    row.state = "DEAD"
                    summary["dead"] += 1
                    log.error("callback %s rejected by I-STEM (HTTP %s)", row.event_id, row.response_code)
                else:
                    row.state = "DELIVERED"
                    row.delivered_at = utcnow()
                    row.last_error = None
                    summary["delivered"] += 1
        return summary

    def requeue(self, event_id: str) -> dict:
        """Put a dead-lettered callback back in the queue after the cause is fixed."""
        with self.Session.begin() as session:
            row = session.scalar(select(OutboxCallback).where(OutboxCallback.event_id == event_id))
            if row is None:
                raise NotFound(f"no callback {event_id}")
            if row.state == "DEAD":
                row.state, row.attempts, row.next_attempt_at = "PENDING", 0, utcnow()
            return self.view(row)

    def view(self, row: OutboxCallback) -> dict:
        tz = self.s.timezone
        return {"event_id": row.event_id, "trans_ref_id": row.trans_ref_id,
                "stat_pmt": row.stat_pmt, "state": row.state, "attempts": row.attempts,
                "response_code": row.response_code, "last_error": row.last_error,
                "next_attempt_at": to_local_str(row.next_attempt_at, tz),
                "delivered_at": to_local_str(row.delivered_at, tz) or None}

    def list(self, state: str | None = None, trans_ref_id: str | None = None) -> list[dict]:
        with self.Session() as session:
            q = select(OutboxCallback).order_by(OutboxCallback.id.desc()).limit(500)
            if state:
                q = q.where(OutboxCallback.state == state)
            if trans_ref_id:
                q = q.where(OutboxCallback.trans_ref_id == trans_ref_id)
            return [self.view(r) for r in session.scalars(q)]

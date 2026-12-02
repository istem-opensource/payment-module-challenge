"""Money and time helpers shared across the package."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

TWO_PLACES = Decimal("0.01")
ISTEM_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def money(value) -> Decimal:
    """Parse a monetary value into a Decimal with exactly two decimal places."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"not a monetary amount: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"not a monetary amount: {value!r}")
    return d.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def money_str(value) -> str:
    return f"{money(value):.2f}"


def utcnow() -> datetime:
    """Naive UTC timestamp; this is what the database stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_local_str(dt: datetime | None, tz_name: str) -> str:
    """Format a stored (naive UTC) timestamp in the I-STEM format and local zone."""
    if dt is None:
        return ""
    return dt.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz_name)).strftime(ISTEM_TIME_FORMAT)


def parse_local(value: str, tz_name: str) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM:SS' (or ISO 8601) in the local zone to naive UTC."""
    value = value.strip()
    try:
        dt = datetime.strptime(value, ISTEM_TIME_FORMAT)
    except ValueError:
        dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz_name))
    return dt.astimezone(timezone.utc).replace(tzinfo=None)

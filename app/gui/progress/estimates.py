from datetime import datetime, timedelta
from math import ceil

from app.i18n import tr
lazy from app.wplace.progress import PaintResources

UNKNOWN = "—"


def countdown(deadline: float | None, now: float) -> str:
    if deadline is None:
        return UNKNOWN
    minutes, seconds = divmod(max(0, ceil(deadline - now)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def local_time(value: datetime | None) -> str:
    if value is None:
        return UNKNOWN
    try:
        return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except OverflowError, OSError, ValueError:
        # A cached timestamp may be outside the platform's local time range.
        return UNKNOWN


def amount(value: float) -> str:
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def estimate(resources: PaintResources | None, minimum: int | None, now: datetime) -> tuple[str, str, str]:
    """Return the projected balance and local threshold/full times, never a task deadline."""
    if not resources or resources.pending:
        return UNKNOWN, UNKNOWN, UNKNOWN
    observation = resources.observation
    charges = observation.charges
    elapsed = max(0.0, (now - observation.observed_at).total_seconds())
    balance = charges.count
    if balance < charges.max:
        balance = min(charges.max, balance + elapsed * 1000 / charges.cooldown_ms) if charges.cooldown_ms else None

    def eta(target: int | None) -> str:
        if target is None:
            return UNKNOWN
        if charges.count >= target or (balance is not None and balance >= target):
            return tr("progress.reached")
        if target > charges.max:
            return tr("progress.unreachable")
        if balance is None:
            return UNKNOWN
        try:
            due = observation.observed_at + timedelta(seconds=charges.secs_until(target))
            if due.microsecond:
                due = due.replace(microsecond=0) + timedelta(seconds=1)
        except OverflowError:
            return UNKNOWN
        return local_time(due)

    return amount(balance) if balance is not None else UNKNOWN, eta(minimum), eta(charges.max)

import math
import re
import time
from dataclasses import dataclass
lazy from email.utils import parsedate_to_datetime

from app.exception import ResolveTemporarilyUnavailable

RESOLVE_RETRY_DELAY = 60
MIN_RETRY_DELAY = 1


@dataclass(frozen=True, slots=True)
class ResolveCooldown:
    resource: str
    retry_at: float
    status: int | None

    def error(self) -> ResolveTemporarilyUnavailable:
        return ResolveTemporarilyUnavailable(self.resource, retry_at=self.retry_at, status=self.status)


def retry_at(retry_after: str | None) -> float:
    delay = float(RESOLVE_RETRY_DELAY)
    if retry_after is not None:
        value = retry_after.strip()
        try:
            if re.fullmatch(r"[0-9]+", value):
                delay = float(value)
            else:
                date = parsedate_to_datetime(value)
                if date.tzinfo is not None:
                    delay = date.timestamp() - time.time()
        except ValueError, OverflowError:
            pass
    if not math.isfinite(delay):
        delay = float(RESOLVE_RETRY_DELAY)
    return time.monotonic() + max(MIN_RETRY_DELAY, delay)


def temporarily_unavailable(
    resource: str, *, status: int | None = None, retry_after: str | None = None
) -> ResolveTemporarilyUnavailable:
    return ResolveTemporarilyUnavailable(resource, retry_at=retry_at(retry_after), status=status)

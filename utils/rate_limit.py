"""Share a provider's HTTP 429 cooldown between accounts in one run."""

import math
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

cooldowns: ContextVar[dict[str, float] | None] = ContextVar('provider_cooldowns', default=None)


class CheckinDeferred(Exception):
	"""The current run must stop retrying this operation."""


def retry_after_seconds(value: str | None) -> int:
	value = (value or '').strip()
	if value.isascii() and value.isdecimal() and len(value) < 12:
		return max(1, int(value))
	try:
		when = parsedate_to_datetime(value)
		return max(1, math.ceil((when - datetime.now(timezone.utc)).total_seconds()))
	except (ValueError, TypeError, OverflowError):
		return 60


def note_limit(domain: str, seconds: int) -> str:
	limits = cooldowns.get()
	if limits is not None:
		deadline = time.monotonic() + seconds
		limits[domain] = max(deadline, limits.get(domain, 0))
		seconds = max(1, math.ceil(limits[domain] - time.monotonic()))
	return f'官网限流（HTTP 429），请至少等待 {seconds} 秒再试。'


def remaining_limit(domain: str) -> str | None:
	seconds = math.ceil((cooldowns.get() or {}).get(domain, 0) - time.monotonic())
	if seconds > 0:
		return f'官网限流（HTTP 429），请至少等待 {seconds} 秒再试。'
	return None

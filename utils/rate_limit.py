"""Share a provider's HTTP 429 cooldown between accounts in one run."""

import math
from asyncio import Lock, sleep
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic


@dataclass
class ProviderPause:
	deadline: float
	source: str
	gate: Lock = field(default_factory=Lock)

	@property
	def seconds_left(self) -> int:
		return max(0, math.ceil(self.deadline - monotonic()))


cooldowns: ContextVar[dict[str, ProviderPause] | None] = ContextVar('provider_cooldowns', default=None)


class CheckinDeferred(Exception):
	"""The operation could not be confirmed."""


class ProviderRateLimited(CheckinDeferred):
	def __init__(self, pause: ProviderPause):
		self.pause = pause
		super().__init__(f'{pause.source}限流（HTTP 429），{pause.seconds_left} 秒后可重试。')


async def after_cooldown(domain, operation, on_wait, *, max_retries=2, max_wait=180):
	"""Honor Retry-After and let this provider resume one operation at a time."""
	pause = (cooldowns.get() or {}).get(domain)
	waited = 0
	for attempt in range(max_retries + 1):
		async with pause.gate if pause else nullcontext():
			while pause and (seconds := pause.seconds_left):
				if waited + seconds > max_wait:
					raise ProviderRateLimited(pause)
				on_wait(pause.source, seconds)
				await sleep(seconds)
				waited += seconds
			try:
				return await operation()
			except ProviderRateLimited as exc:
				if attempt == max_retries:
					raise
				pause = exc.pause


def retry_after_seconds(value: str | None) -> int:
	value = (value or '').strip()
	if value.isascii() and value.isdecimal() and len(value) < 12:
		return max(1, int(value))
	try:
		when = parsedate_to_datetime(value)
		return max(1, math.ceil((when - datetime.now(timezone.utc)).total_seconds()))
	except (ValueError, TypeError, OverflowError):
		return 60


def note_limit(domain: str, seconds: int, source: str) -> ProviderRateLimited:
	deadline = monotonic() + seconds
	limits = cooldowns.get()
	pause = limits.get(domain) if limits is not None else None
	if pause is None:
		pause = ProviderPause(deadline, source)
		if limits is not None:
			limits[domain] = pause
	elif deadline > pause.deadline:
		pause.deadline, pause.source = deadline, source
	return ProviderRateLimited(pause)


def remaining_limit(domain: str) -> ProviderRateLimited | None:
	pause = (cooldowns.get() or {}).get(domain)
	if pause and pause.seconds_left:
		return ProviderRateLimited(pause)
	return None

"""Reconcile the signed-in user's AgentRouter activity with a confirmed wallet balance."""

import re
import time
import unicodedata
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

import httpx

from utils.rate_limit import retry_after_seconds

PAGE_SIZE = 50
MAX_PAGES = 4
QUOTA_PER_DOLLAR = Decimal(500_000)
CHECKIN_CREDIT = re.compile(r'每日签到成功[,，]\s*增加额度\s*\$\s*([0-9]{1,12}(?:\.[0-9]{1,6})?)\s*额度')


class Entry(NamedTuple):
	timestamp: int
	id: int
	kind: int
	quota: int
	content: str

	@property
	def reward(self):
		if self.kind == 4:
			match = CHECKIN_CREDIT.fullmatch(unicodedata.normalize('NFKC', self.content).strip())
			if match:
				return Decimal(match.group(1))
		return None


class IncompleteLedger(ValueError):
	pass


def _page(response, user, page):
	if response.status_code != 200:
		raise IncompleteLedger
	payload = response.json()
	if not isinstance(payload, dict) or payload.get('success') is not True:
		raise IncompleteLedger
	data = payload.get('data')
	if not isinstance(data, dict) or data.get('page') != page or data.get('page_size') != PAGE_SIZE:
		raise IncompleteLedger
	total, rows = data.get('total'), data.get('items')
	if type(total) is not int or total < 0 or not isinstance(rows, list):
		raise IncompleteLedger
	if len(rows) != min(PAGE_SIZE, max(0, total - (page - 1) * PAGE_SIZE)):
		raise IncompleteLedger
	entries = []
	for row in rows:
		if not isinstance(row, dict) or str(row.get('user_id')) != str(user):
			raise IncompleteLedger
		values = [row.get(key) for key in ('created_at', 'id', 'type', 'quota')]
		if any(type(value) is not int for value in values) or min(values[:2]) <= 0 or not isinstance(row.get('content'), str):
			raise IncompleteLedger
		entries.append(Entry(*values, row['content']))
	return total, entries


def _reconcile(anchor, boundary, entries):
	# The direct reading and an event timestamped in the same second have unknown order.
	if any(e.timestamp == boundary for e in entries):
		return None
	balance = Decimal(str(anchor['quota']))
	used = Decimal(str(anchor['used_quota']))
	debits = credits = Decimal(0)
	for entry in entries:
		if entry.timestamp <= boundary:
			break
		if entry.kind == 2 and entry.quota >= 0:
			debits += Decimal(entry.quota) / QUOTA_PER_DOLLAR
		elif (reward := entry.reward) is not None:
			credits += reward
		else:
			return None  # An adjustment, refund or unknown event needs a fresh wallet reading.
	if not anchor.get('exact') and (credits - debits) % Decimal('0.01'):
		return None  # A legacy anchor rounded to cents cannot resolve a sub-cent adjustment.
	balance += credits - debits
	if balance < 0:
		return None
	return {'success': True, 'quota': float(balance), 'used_quota': float(used + debits),
		'balance_source': 'ledger', '_ledger_balance': True}


def read_account_ledger(client, domain, headers, user, wallet, anchor, *, include_receipts=False):
	"""Return the original wallet when the official ledger cannot corroborate a reading."""
	boundary = int(datetime.fromisoformat(anchor['observed_at']).timestamp()) if anchor else 0
	entries, seen = [], set()
	coverage = None
	initial_total = None
	deadline = time.monotonic() + 8
	try:
		for page in range(1, MAX_PAGES + 1):
			remaining = deadline - time.monotonic()
			if remaining <= 0:
				break
			response = client.get(
				domain + '/api/log/self', headers={**headers, 'Cache-Control': 'no-cache'},
				params={'p': page, 'page_size': PAGE_SIZE}, timeout=min(remaining, 4),
			)
			if response.status_code == 429:
				return {**wallet, 'retryable': False, 'retry_after': retry_after_seconds(response.headers.get('retry-after'))}
			total, rows = _page(response, user, page)
			if initial_total is None:
				initial_total = total
			if total != initial_total:
				raise IncompleteLedger
			for row in rows:
				key = (row.timestamp, row.id)
				if key in seen or (entries and row.timestamp > entries[-1].timestamp):
					raise IncompleteLedger
				seen.add(key)
				entries.append(row)
			if len(entries) == total:
				coverage = 0
				break
			coverage = rows[-1].timestamp  # Only events strictly newer are known to be complete.
			if wallet.get('success') or not anchor or coverage < boundary:
				break
	except (httpx.HTTPError, ValueError):
		return wallet
	if coverage is None or not entries:
		return wallet
	result = wallet
	if anchor and not wallet.get('success') and coverage < boundary:
		result = _reconcile(anchor, boundary, entries) or wallet
	if not include_receipts:
		return result
	credits = [(e.timestamp, e.id, float(reward)) for e in entries if (reward := e.reward) is not None]
	return {**result, '_ledger_coverage': coverage, '_checkin_credits': credits, '_account_id': str(user)}


def checkin_credit(before, after, started):
	"""Attribute only new official check-in receipts in this run's time window."""
	if not after or after.get('_ledger_coverage', started) >= started:
		return None
	previous = set()
	if before and before.get('_account_id') == after.get('_account_id'):
		previous.update((t, i) for t, i, _ in before.get('_checkin_credits', ()))
	receipts = after['_checkin_credits']
	# Silence alone isn't proof of a duplicate: a successful check-in may post later.
	# Today's earlier receipt or two wallet readings can confirm a zero increment.
	if not any(t >= started for t, _, _ in receipts):
		run_day = datetime.fromtimestamp(started).date()
		if not any(datetime.fromtimestamp(t).date() == run_day for t, _, _ in receipts):
			return None
	if any(t == started and (t, i) not in previous for t, i, _ in receipts):
		known_before = before and before.get('_account_id') == after.get('_account_id') and before.get('_ledger_coverage', started) < started
		if not known_before:
			return None
	return round(sum(value for t, i, value in receipts if t >= started and (t, i) not in previous), 2)


def confirms_prior_checkin(reading, session, *, at: int) -> bool:
	"""Require a fresh, identity-matched receipt as well as today's saved successful session."""
	if not reading or not session or not session.get('api_user') or reading.get('_account_id') != session['api_user']:
		return False
	day = datetime.fromtimestamp(at).date()
	if session.get('checkin_date') != day.isoformat():
		return False
	midnight = int(datetime.combine(day, datetime.min.time()).timestamp())
	return any(midnight <= timestamp <= at and amount > 0 for timestamp, _, amount in reading.get('_checkin_credits', ()))

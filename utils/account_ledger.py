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
		'balance_source': 'ledger', '_ledger_balance': True, '_wallet_exact': bool(anchor.get('exact'))}


def read_account_ledger(client, domain, headers, user, wallet, anchor, *, include_receipts=False, receipts_since=None):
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
				key = (row.timestamp, row.id)  # The provider reuses IDs at different timestamps.
				if key in seen or (entries and row.timestamp > entries[-1].timestamp):
					raise IncompleteLedger
				seen.add(key)
				entries.append(row)
			if len(entries) == total:
				coverage = 0
				break
			coverage = rows[-1].timestamp  # Only events strictly newer are known to be complete.
			need_wallet = anchor and not wallet.get('success') and coverage >= boundary
			need_receipts = include_receipts and receipts_since is not None and coverage >= receipts_since
			if not (need_wallet or need_receipts):
				break
	except (httpx.HTTPError, ValueError):
		return wallet
	if coverage is None:
		return wallet
	result = wallet
	if entries and anchor and not wallet.get('success') and coverage < boundary:
		result = _reconcile(anchor, boundary, entries) or wallet
	if not include_receipts:
		return result
	credits = []
	last_adjustment = 0
	for entry in entries:
		if (reward := entry.reward) is not None:
			credits.append((entry.timestamp, entry.id, reward))
		elif entry.kind != 2 or entry.quota < 0:
			last_adjustment = max(last_adjustment, entry.timestamp)
	return {**result, '_ledger_coverage': coverage, '_checkin_credits': credits, '_account_id': str(user),
		'_last_adjustment': last_adjustment}


def wallet_change(before, after):
	"""Change in total funds across two exact readings of the same account."""
	if not (before and after and before.get('success') and after.get('success')
		and before.get('_account_id') and before['_account_id'] == after.get('_account_id')
		and before.get('_wallet_exact') and after.get('_wallet_exact')):
		return None

	def total(wallet):
		return Decimal(str(wallet['quota'])) + Decimal(str(wallet['used_quota']))

	return total(after) - total(before)


def checkin_credit(before, after, started, *, confirm_unchanged=False):
	"""Price this attempt from its receipt, or corroborate zero on a fresh, independent wallet read."""
	before = before or {}
	if not after or not after.get('_account_id') or after.get('_ledger_coverage', started) >= started:
		return None
	user = after['_account_id']
	if before.get('_account_id') not in (None, user):
		return None
	same_user = before.get('_account_id') == user
	previous = {(t, i) for t, i, _ in before.get('_checkin_credits', ())} if same_user else set()
	new = [(t, value) for t, i, value in after['_checkin_credits'] if t >= started and (t, i) not in previous]
	if new:
		# With two check-ins in the same window we cannot assign either receipt to this invocation.
		if len(new) != 1:
			return None
		stamp, value = new[0]
		if stamp > int(time.time()):
			return None
		if stamp == started and not (same_user and before.get('_ledger_coverage', started) < started):
			return None
		return value
	if (confirm_unchanged and after.get('_last_adjustment', started) < started and after.get('_live_balance')
		and wallet_change(before, after) == 0):
		return Decimal(0)
	return None

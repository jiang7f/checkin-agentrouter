from datetime import datetime, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

import checkin
from utils import account_ledger, balance_history
from utils.config import AccountConfig, AppConfig, ProviderConfig

ORIGIN = 'https://agentrouter.example'
START = int(datetime(2026, 5, 15, 12, tzinfo=timezone.utc).timestamp())
ANCHOR = {'quota': 10.123456, 'used_quota': 3.5, 'exact': True,
	'observed_at': datetime.fromtimestamp(START - 5, timezone.utc).isoformat()}
BLOCKED = {'success': False, 'verification_required': True, 'retryable': False}


def transaction(ts, kind=4, quota=0, content='每日签到成功，增加额度 ＄25.000000 额度', **extra):
	return {'user_id': 17, 'created_at': ts, 'id': ts, 'type': kind, 'quota': quota, 'content': content, **extra}


def lookup(rows, *, anchor=ANCHOR, wallet=BLOCKED, pages=None, include_receipts=True):
	requests = []
	def handle(request):
		page = int(request.url.params['p'])
		requests.append(page)
		assert request.url.path == '/api/log/self' and request.headers['new-api-user'] == '17'
		step = account_ledger.PAGE_SIZE
		data = {'page': page, 'page_size': step, 'total': len(rows), 'items': rows[(page-1)*step:page*step]}
		if pages:
			response = pages(page, data)
			if response:
				return response
		return httpx.Response(200, json={'success': True, 'data': data})

	with httpx.Client(transport=httpx.MockTransport(handle)) as client:
		result = account_ledger.read_account_ledger(client, ORIGIN, {'new-api-user':'17'}, '17', wallet,
			anchor, include_receipts=include_receipts)
	return result, requests


def test_reconcile_exact_wallet_debits_and_distinguish_this_run_from_earlier_receipt():
	earlier = transaction(START-100)
	before, _ = lookup([earlier])
	after, _ = lookup([transaction(START+2, 2, 123456, 'API consumption'), transaction(START+1), earlier])
	assert after['quota'] == pytest.approx(10.123456 + 25 - 123456/500000)
	assert after['used_quota'] == pytest.approx(3.5 + 123456/500000)
	assert after['balance_source'] == 'ledger'
	assert account_ledger.checkin_credit(before, after, START) == 25
	assert account_ledger.checkin_credit(after, after, START+10) == 0
	assert account_ledger.checkin_credit(None, after, START+1) is None
	assert account_ledger.checkin_credit(before, after, START+1) == 25


@pytest.mark.parametrize('rows,anchor', [
	([transaction(START, user_id=18)], ANCHOR),
	([transaction(START), transaction(START+1)], ANCHOR),
	([transaction(START), transaction(START)], ANCHOR),
	([transaction(START-5)], ANCHOR),  # same second as the direct wallet
	([transaction(START, 1, 0, 'manual top up')], ANCHOR),
	([transaction(START, 4, 0, 'unknown adjustment')], ANCHOR),
	([transaction(START, 2, 1, 'API use')], {**ANCHOR, 'exact': False}),
	([transaction(START)], None),
	([], ANCHOR),
])
def test_no_reconciled_balance_if_identity_order_adjustment_or_precision_is_unknown(rows, anchor):
	result, _ = lookup(rows, anchor=anchor)
	assert not result['success'] and 'quota' not in result


def test_paginated_log_requires_continuity_and_has_a_budget(monkeypatch):
	monkeypatch.setattr(account_ledger, 'PAGE_SIZE', 2)
	rows = [transaction(START+i, 2, 5000, 'API consumption') for i in (2, 1, -7, -8)]
	result, requests = lookup(rows)
	assert requests == [1, 2] and result['quota'] == pytest.approx(ANCHOR['quota'] - 0.02)
	def moving(page, data):
		if page == 2:
			return httpx.Response(200, json={'success': True, 'data': {**data, 'total': data['total']+1}})
	result, _ = lookup(rows, pages=moving)
	assert not result['success']
	monkeypatch.setattr(account_ledger, 'MAX_PAGES', 1)
	result, requests = lookup(rows)
	assert requests == [1] and not result['success']


def test_optional_ledger_failure_preserves_wallet_and_rate_limit():
	wallet = {'success': True, 'quota': 1, 'used_quota': 5, '_live_balance': True}
	result, requests = lookup([], wallet=wallet, pages=lambda *_: httpx.Response(429, headers={'Retry-After':'30'}))
	assert requests == [1] and result['quota'] == 1 and result['retry_after'] == 30
	result, _ = lookup([], wallet=wallet, pages=lambda *_: httpx.Response(200, html='Access denied'))
	assert result == wallet
	result, _ = lookup([transaction(START-86400)])
	assert account_ledger.checkin_credit(None, result, START) is None  # yesterday's receipt doesn't prove a duplicate


async def test_balance_and_post_oauth_use_the_ledger_without_saving_a_derived_wallet(monkeypatch, capsys):
	provider = ProviderConfig(name='agentrouter', domain=ORIGIN)
	account = AccountConfig(name='chosen', cookies=None, provider='agentrouter', github_browser=True)
	at = datetime.fromisoformat(ANCHOR['observed_at'])
	balance_history.remember(ORIGIN, '17', {'_live_balance':True, '_wallet_exact':True,
		'quota':ANCHOR['quota'], 'used_quota':ANCHOR['used_quota']}, observed_at=at)
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: [account])
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: AppConfig({'agentrouter':provider}))
	monkeypatch.setattr(checkin, 'read_profile_marker', lambda *a, **kw: {'api_user':'17'})
	monkeypatch.setattr(checkin, 'load_last_session', lambda _: {'cookies':{'session':'scoped'}, 'api_user':'17'})
	monkeypatch.setattr(checkin, '_read_session_wallet', AsyncMock(return_value=BLOCKED))
	requests = []
	def handle(r):
		assert r.headers['cookie'] == 'session=scoped' and r.headers['new-api-user'] == '17'
		assert r.url.host == 'agentrouter.example' and r.url.path == '/api/log/self'
		requests.append(r)
		return httpx.Response(200, json={'success':True, 'data':{'items':[transaction(START+1)], 'total':1,
			'page':1, 'page_size':account_ledger.PAGE_SIZE}})
	monkeypatch.setattr(checkin, 'make_http_client_kwargs', lambda *a, **k: {'transport':httpx.MockTransport(handle)})
	assert await checkin.show_balances('chosen') == 0
	report = capsys.readouterr().out
	assert '余额 $35.12' in report and '流水核算' not in report and '本次签到' not in report
	login = checkin.BrowserLoginResult({'session':'scoped'}, '17', balance_error=BLOCKED)
	result = await checkin.query_post_login_balance(account, 'chosen', provider, login)
	assert result['quota'] == pytest.approx(35.123456)
	assert account_ledger.checkin_credit(None, result, START) == 25
	assert len(requests) == 2
	assert balance_history.last_reading(ORIGIN, '17')['quota'] == ANCHOR['quota']


def test_old_interactive_flag_exits_without_launching_a_window(monkeypatch, capsys):
	monkeypatch.setattr(checkin.sys, 'argv', ['checkin-agentrouter', 'balance', 'chosen', '--verify'])
	with pytest.raises(SystemExit) as result:
		checkin.run_main()
	assert result.value.code == 2 and '--verify' not in capsys.readouterr().out


@pytest.mark.parametrize('scenario', ['verified', 'unknown_adjustment', 'foreign_account', 'limited'])
async def test_opening_balance_reads_activity_once_and_only_opens_wallet_when_needed(monkeypatch, scenario):
	account = AccountConfig(name='chosen', cookies=None, provider='agentrouter', github_browser=True)
	provider = ProviderConfig(name='agentrouter', domain=ORIGIN)
	balance_history.remember(ORIGIN, '17', {'_live_balance': True, '_wallet_exact': True, 'quota': 10, 'used_quota': 5},
		observed_at=datetime.fromisoformat(ANCHOR['observed_at']))
	wallet = AsyncMock(return_value={'_live_balance': True, 'success': True, 'quota': 43, 'used_quota': 5})
	monkeypatch.setattr(checkin, '_read_session_wallet', wallet)
	requests = []

	def activity(request):
		requests.append(request.url.path)
		assert request.headers['new-api-user'] == '17' and request.headers['cookie'] == 'session=example'
		if scenario == 'limited':
			return httpx.Response(429, headers={'Retry-After': '60'})
		rows = [transaction(START + 1)]
		if scenario == 'foreign_account':
			rows[0]['user_id'] = 99
		if scenario == 'unknown_adjustment':
			rows.insert(0, transaction(START + 2, kind=1, content='refund'))
		return httpx.Response(200, json={'success': True, 'data': {'total': len(rows), 'page': 1,
			'page_size': account_ledger.PAGE_SIZE, 'items': rows}})

	monkeypatch.setattr(checkin, 'make_http_client_kwargs', lambda *a, **k: {'transport': httpx.MockTransport(activity)})
	result = await checkin.query_session_user_info(account, 'chosen', provider, {'session': 'example'}, '17',
		before_checkin=True, include_receipts=True)
	assert requests == ['/api/log/self']
	if scenario == 'verified':
		wallet.assert_not_awaited()
		assert result['quota'] == 35 and result['_checkin_credits'] == [(START + 1, START + 1, 25)]
		assert balance_history.last_reading(ORIGIN, '17')['quota'] == 10
	elif scenario == 'limited':
		wallet.assert_not_awaited()
		assert result['retryable'] is False and result['retry_after'] == 60
	else:
		wallet.assert_awaited_once()
		assert result['quota'] == 43
		assert bool(result.get('_checkin_credits')) == (scenario == 'unknown_adjustment')

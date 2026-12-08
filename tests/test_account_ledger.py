from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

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


def lookup(rows, *, anchor=ANCHOR, wallet=BLOCKED, pages=None, include_receipts=True, receipts_since=None):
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
			anchor, include_receipts=include_receipts, receipts_since=receipts_since)
	return result, requests


def test_reconcile_exact_wallet_debits_and_distinguish_this_run_from_earlier_receipt():
	earlier = transaction(START-100)
	before, _ = lookup([earlier])
	after, _ = lookup([transaction(START+2, 2, 123456, 'API consumption'), transaction(START+1), earlier])
	assert after['quota'] == pytest.approx(10.123456 + 25 - 123456/500000)
	assert after['used_quota'] == pytest.approx(3.5 + 123456/500000)
	assert after['balance_source'] == 'ledger'
	assert account_ledger.checkin_credit(before, after, START) == 25
	assert account_ledger.checkin_credit(after, after, START+10, confirm_unchanged=True) is None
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


def test_reward_on_second_page_with_a_reused_id_and_boundary_receipt(monkeypatch):
	monkeypatch.setattr(account_ledger, 'PAGE_SIZE', 2)
	old = transaction(START - 100, id=17)
	before, _ = lookup([old])
	rows = [transaction(START + 2, 2, 10, 'usage'), transaction(START + 1, 2, 10, 'usage'),
		transaction(START, id=17), old]
	wallet = {'success': True, '_live_balance': True, 'quota': 35, 'used_quota': 1}
	after, pages = lookup(rows, wallet=wallet, receipts_since=START)
	assert pages == [1, 2]
	assert account_ledger.checkin_credit(before, after, START) == 25
	assert account_ledger.checkin_credit(None, after, START) is None
	assert account_ledger.checkin_credit({**before, '_account_id': '99'}, after, START) is None
	limited, _ = lookup(rows, wallet=wallet)
	assert account_ledger.checkin_credit(before, limited, START, confirm_unchanged=True) is None


@pytest.mark.parametrize(('scenario', 'label', 'balance', 'reads'), [
	('credit_and_usage', '本次签到+25', '122.00', 0),
	('delayed_credit', '本次签到+1.25', '101.25', 1),
	('delayed_wallet', '本次签到+25', '125.00', 1),
	('wallet_still_behind', '本次签到+25', None, 1),
	('tiny_credit', '本次签到+0.0004', '100.00', 0),
	('zero_receipt', '本次签到+0', '100.00', 0),
	('unchanged_total_with_usage', '本次签到+0', '97.00', 1),
	('old_receipt_only', '本次奖励待核实', '100.00', 1),
	('unrelated_topup', '本次奖励待核实', '125.00', 1),
	('multiple_receipts', '本次奖励待核实', '150.00', 1),
])
async def test_run_submits_once_and_reports_only_its_reward(monkeypatch, capsys, scenario, label, balance, reads):
	clock = [START]
	monkeypatch.setattr(checkin.time, 'time', lambda: clock[0])
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	old = transaction(START - 100)
	usage = transaction(START + 2, 2, 1_500_000, 'usage')

	def snapshot(events, quota, used=10):
		wallet = checkin.parse_live_balance({'success': True, 'data': {'id': 17,
			'quota': round(quota * 500_000), 'used_quota': used * 500_000}}, '17')
		return lookup([*events, old], wallet=wallet)[0]

	before = snapshot([], 100)
	fresh = before.copy()
	if scenario == 'credit_and_usage':
		fresh = snapshot([usage, transaction(START + 1)], 122, 13)
	elif scenario == 'delayed_credit':
		fresh = snapshot([transaction(START + 1, content='每日签到成功，增加额度 $1.25 额度')], 101.25)
	elif scenario == 'delayed_wallet':
		fresh = snapshot([transaction(START + 1)], 125)
	elif scenario == 'wallet_still_behind':
		fresh = snapshot([transaction(START + 1)], 100)
	elif scenario in ('tiny_credit', 'zero_receipt'):
		reward = 0.0004 if scenario == 'tiny_credit' else 0
		fresh = snapshot([transaction(START + 1, content=f'每日签到成功，增加额度 ${reward} 额度')], 100 + reward)
	elif scenario == 'unchanged_total_with_usage':
		fresh = snapshot([usage], 97, 13)
	elif scenario == 'old_receipt_only':
		fresh = lookup([old], anchor={**ANCHOR, 'quota': 100, 'used_quota': 10})[0]
	elif scenario == 'unrelated_topup':
		fresh = snapshot([transaction(START + 1, 1, 0, 'top-up')], 125)
	elif scenario == 'multiple_receipts':
		fresh = snapshot([transaction(START + 2), transaction(START + 1)], 150)

	steps = []
	account = AccountConfig(name='chosen', cookies=None, provider='agentrouter', github_browser=True)
	config = AppConfig({'agentrouter': ProviderConfig(name='agentrouter', domain=ORIGIN)})
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: config)
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: [account])
	monkeypatch.setattr(checkin, 'load_last_session', lambda *_: {'api_user': '17', 'checkin_date': datetime.fromtimestamp(START).date().isoformat()})
	monkeypatch.setattr(checkin, 'get_profile_status', lambda *a, **k: 'valid')
	monkeypatch.setattr(checkin, 'save_last_session', Mock())
	monkeypatch.setattr(checkin, 'save_balance_hash', Mock())
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: None)
	monkeypatch.setenv('ALWAYS_NOTIFY', 'true')
	push = Mock()
	monkeypatch.setattr(checkin.notify, 'push_message', push)

	async def opening(*a, **kw):
		steps.append('opening')
		return before

	async def submit(*a, **kw):
		steps.append('submit')
		clock[0] += 2
		return checkin.BrowserLoginResult({'session': 'test'}, '17')

	async def closing(*a, **kw):
		steps.append('closing')
		if scenario == 'delayed_wallet':
			return snapshot([transaction(START + 1)], 100)
		return before.copy() if scenario in ('delayed_credit', 'wallet_still_behind') else fresh

	monkeypatch.setattr(checkin, 'query_previous_session_balance', opening)
	monkeypatch.setattr(checkin, 'login_with_github_browser', submit)
	monkeypatch.setattr(checkin, 'query_post_login_balance', closing)
	reread = AsyncMock(return_value=fresh)
	monkeypatch.setattr(checkin, 'query_session_user_info', reread)
	with pytest.raises(SystemExit) as result:
		await checkin.main()
	assert result.value.code == 0 and steps == ['opening', 'submit', 'closing']
	assert reread.await_count == reads
	message = push.call_args.args[1][0]['content']
	terminal = capsys.readouterr().out
	if balance is None:
		assert f'⚠️ chosen  余额获取失败  （{label}）' in message
		assert '奖励已到账，钱包余额待更新' in terminal
	else:
		assert f'✅ chosen  ${balance}  （{label}）' in message
		assert f'余额 ${balance}' in terminal
	if label == '本次奖励待核实':
		assert label in terminal and '本次签到 +$0' not in terminal
	else:
		amount = label.split('+')[1]
		assert f'本次签到 +${amount}' in terminal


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

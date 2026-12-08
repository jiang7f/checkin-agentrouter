import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

import checkin
from utils import account_ledger, rate_limit
from utils.config import AccountConfig, AppConfig, ProviderConfig

DOMAIN = 'https://agentrouter.example'


@pytest.fixture
def timer(monkeypatch):
	now = [1000]
	waits = []
	monkeypatch.setattr(rate_limit, 'monotonic', lambda: now[0])

	async def sleep(seconds):
		waits.append(seconds)
		now[0] += seconds
		await asyncio.sleep(0)

	monkeypatch.setattr(rate_limit, 'sleep', sleep)
	token = rate_limit.cooldowns.set({})
	try:
		yield now, waits
	finally:
		rate_limit.cooldowns.reset(token)


async def test_pending_accounts_share_an_extended_pause_and_resume_one_at_a_time(timer):
	now, waits = timer
	rate_limit.note_limit(DOMAIN, 60, '授权入口')
	active = 0
	starts = []

	def on_wait(stage, seconds):
		if not waits:
			rate_limit.note_limit(DOMAIN, 75, '账户流水')

	async def perform(name):
		nonlocal active
		assert not active
		active += 1
		starts.append((name, now[0]))
		await asyncio.sleep(0)
		active -= 1
		return name

	async def recover(name):
		return await rate_limit.after_cooldown(DOMAIN, lambda: perform(name), on_wait)

	assert await asyncio.gather(recover('jqfff'), recover('llj')) == ['jqfff', 'llj']
	assert waits == [60, 15]
	assert starts == [('jqfff', 1075), ('llj', 1075)]


@pytest.mark.parametrize(('delay', 'expected_waits', 'expected_calls'), [(3600, [], 1), (60, [60, 60], 3)])
async def test_persistent_limits_stop_without_early_retry(timer, delay, expected_waits, expected_calls):
	async def busy():
		raise rate_limit.note_limit(DOMAIN, delay, '授权入口')

	operation = AsyncMock(side_effect=busy)
	with pytest.raises(rate_limit.ProviderRateLimited, match='授权入口限流'):
		await rate_limit.after_cooldown(DOMAIN, operation, lambda *_: None)
	assert timer[1] == expected_waits and operation.await_count == expected_calls


@pytest.mark.parametrize('stage', ['opening', 'login', 'balance', 'receipt'])
async def test_daily_run_waits_for_only_the_unfinished_step(monkeypatch, timer, stage):
	account = AccountConfig(name='chosen', provider='agentrouter', cookies=None, github_browser=True)
	config = AppConfig({'agentrouter': ProviderConfig(name='agentrouter', domain=DOMAIN)})
	at = int(datetime.now().timestamp())
	before = {'success': True, 'quota': 50, 'used_quota': 1, '_account_id': '17'}
	after = {'success': True, 'quota': 75, 'used_quota': 1, '_account_id': '17'}
	session = {'api_user': '17', 'checkin_date': datetime.fromtimestamp(at).date().isoformat()}
	if stage in ('opening', 'receipt'):
		before['_checkin_credits'] = [(at, 1, 25)]
	monkeypatch.setattr(checkin, 'load_last_session', lambda *_: session)
	monkeypatch.setattr(checkin, 'get_profile_status', lambda *a, **kw: 'valid')
	saved = Mock()
	monkeypatch.setattr(checkin, 'save_last_session', saved)

	def busy(source):
		limit = rate_limit.note_limit(DOMAIN, 60, source)
		return {'success': False, 'error': str(limit), 'retry_after': 60, 'retryable': False}

	async def opening(*args, **kwargs):
		return busy('账户流水') if stage == 'opening' and previous.await_count == 1 else before

	async def oauth(*args, **kwargs):
		if stage == 'login' and login.await_count == 1:
			raise rate_limit.note_limit(DOMAIN, 60, '授权入口')
		return checkin.BrowserLoginResult(cookies={'session': 'example'}, api_user='17')

	async def closing(*args, **kwargs):
		return busy('钱包') if stage == 'balance' else after

	previous, login, close, read = AsyncMock(side_effect=opening), AsyncMock(side_effect=oauth), AsyncMock(side_effect=closing), AsyncMock(return_value=after)
	monkeypatch.setattr(checkin, 'query_previous_session_balance', previous)
	monkeypatch.setattr(checkin, 'login_with_github_browser', login)
	monkeypatch.setattr(checkin, 'query_post_login_balance', close)
	monkeypatch.setattr(checkin, 'query_session_user_info', read)

	success, _, result = await checkin.check_in_account_with_retries(account, 0, config)
	assert success
	assert timer[1] == ([] if stage == 'receipt' else [60])
	if stage in ('opening', 'receipt'):
		assert result['quota'] == 50 and result['_run_credit'] == 0
		assert previous.await_count == (2 if stage == 'opening' else 1)
		login.assert_not_awaited()
		saved.assert_not_called()
	else:
		assert result == after
		assert login.await_count == (2 if stage == 'login' else 1)
		close.assert_awaited_once()
		assert read.await_count == (1 if stage == 'balance' else 0)
		saved.assert_called_once()


def test_duplicate_check_requires_matching_identity_and_a_current_official_receipt():
	now = datetime(2026, 12, 8, 10)
	today = int(now.timestamp())
	yesterday = int((now - timedelta(days=1)).timestamp())
	reading = {'_account_id': '17', '_checkin_credits': [(today - 1, 123, 25)]}
	session = {'api_user': '17', 'checkin_date': '2026-12-08'}
	assert account_ledger.confirms_prior_checkin(reading, session, at=today)
	for bad_session in ({**session, 'api_user': '99'}, {**session, 'checkin_date': '2026-12-07'}, None):
		assert not account_ledger.confirms_prior_checkin(reading, bad_session, at=today)
	for receipts in ([], [(yesterday, 123, 25)], [(today + 1, 123, 25)], [(today - 1, 123, 0)]):
		assert not account_ledger.confirms_prior_checkin({**reading, '_checkin_credits': receipts}, session, at=today)

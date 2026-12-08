import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest

import checkin
from utils.browser import BrowserLoginSettings, verify_browser_login
from utils.config import AccountConfig, AppConfig, ProviderConfig

URL = 'https://agentrouter.org/api/user/self'


@pytest.mark.parametrize('status,body', [(200, '<html>Sign in</html>'), (403, 'Forbidden'), (401, 'Expired')])
def test_unavailable_http_balance_uses_the_account_dashboard(status, body):
	with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(status, text=body))) as client:
		result = checkin.get_user_info(client, {}, URL, '1')
	assert not result['success'] and result['use_dashboard']


@pytest.mark.parametrize('profile', [
	{'id': 2, 'quota': 500000, 'used_quota': 0},
	{'id': 1, 'quota': 'NaN', 'used_quota': 0},
	{'id': 1, 'quota': 'Infinity', 'used_quota': 0},
	{'id': 1, 'quota': -1, 'used_quota': 0},
	{'id': 1, 'quota': 500000},
	{'id': 1, 'quota': True, 'used_quota': 0},
])
def test_direct_api_rejects_wrong_account_or_invalid_balance(profile):
	payload = {'success': True, 'data': profile}
	with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))) as client:
		assert not checkin.get_user_info(client, {}, URL, '1')['success']


def test_live_zero_balance_is_valid_but_cached_zero_is_not_a_reading():
	profile = {'id': 1, 'quota': 0, 'used_quota': 0}
	assert checkin.user_info_has_balance(checkin.parse_live_balance({'success': True, 'data': profile}, '1'))
	assert not checkin.user_info_has_balance({'success': True, 'quota': 0, 'used_quota': 0})


async def test_dashboard_fallback_is_per_account_and_uses_its_own_saved_profile(monkeypatch):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	def http(cookies, *args, **kwargs):
		if cookies['session'] == 'a':
			return {'success': False, 'error': 'HTML', 'use_dashboard': True}
		return {'success': True, 'quota': 12}
	dashboard = AsyncMock(return_value={'success': True, 'quota': 5})
	monkeypatch.setattr(checkin, 'run_user_info_request', http)
	monkeypatch.setattr(checkin, 'read_saved_dashboard_balance', dashboard)
	for name, user, expected in [('a', '1', 5), ('b', '2', 12)]:
		account = AccountConfig(name=name, cookies=None, github_browser=True, browser_profile=name+'-profile')
		result = await checkin.query_session_user_info(account, name, provider, {'session': name}, user)
		assert result['quota'] == expected
	dashboard.assert_awaited_once_with('a', provider, 'a-profile', '1')


async def test_dashboard_failure_closes_only_its_context(monkeypatch, tmp_path):
	page, context = MagicMock(), AsyncMock()
	page.goto = AsyncMock(side_effect=TimeoutError('must-not-be-logged'))
	page.expect_response.return_value = MagicMock()
	context.new_page.return_value = page
	settings = BrowserLoginSettings(True, False, 1000, tmp_path, None, True, 'test')
	monkeypatch.setattr(checkin, 'load_browser_login_settings', lambda *args, **kwargs: settings)
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	result = await checkin.read_saved_dashboard_balance('test', provider, 'test', '1')
	assert not result['success'] and '等待时间' in result['error']
	assert 'must-not-be-logged' not in result['error']
	context.close.assert_awaited_once()


async def test_login_captures_delayed_live_balance_and_ignores_cached_and_foreign_data(monkeypatch):
	page = MagicMock()
	listeners = {}
	page.on.side_effect = listeners.__setitem__
	def response(url, data, method='GET'):
		return SimpleNamespace(url=url, request=SimpleNamespace(method=method), status=200,
			json=AsyncMock(return_value={'success': True, 'data': data}))
	cached = {'id': 5, 'quota': 99999999, 'used_quota': 1}
	live = {'id': 5, 'quota': 0, 'used_quota': 0}
	deliveries = []
	async def deliver():
		await asyncio.sleep(0)
		for url, method in [('https://wrong.example/api/user/self', 'GET'), (URL+'/extra', 'GET'), (URL, 'POST')]:
			await listeners['response'](response(url, cached, method))
		await listeners['response'](response(URL, live))
	async def navigate(*args, **kwargs):
		deliveries.append(asyncio.create_task(deliver()))
	page.goto = AsyncMock(side_effect=navigate)
	page.evaluate = AsyncMock(return_value=cached)
	observed = []
	def collect(profile):
		observed.append(profile)
		return True
	assert await verify_browser_login(page, 'https://agentrouter.org/console', 1500, on_live_profile=collect) == live
	await asyncio.gather(*deliveries)
	assert observed == [live]
	balance = checkin.parse_live_balance({'success': True, 'data': observed[0]}, '5')
	login = checkin.BrowserLoginResult({'session': 'x'}, '5', live_balance=balance)
	query = AsyncMock()
	monkeypatch.setattr(checkin, 'query_session_user_info', query)
	assert await checkin.query_post_login_balance(None, 'test', None, login) == balance
	query.assert_not_awaited()


async def test_balance_command_does_not_run_oauth_or_read_an_old_bound_identity(monkeypatch, capsys):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	a = AccountConfig(name='chosen', cookies=None, provider='agentrouter', github_browser=True)
	b = AccountConfig(name='other', cookies=None, provider='agentrouter', github_browser=True)
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: AppConfig({'agentrouter': provider}))
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: [a, b])
	monkeypatch.setattr(checkin, 'read_profile_marker', lambda *a, **kw: {'api_user': '2'})
	monkeypatch.setattr(checkin, 'load_last_session', lambda n: {'cookies': {'session': 'old'}, 'api_user': '1'})
	query = AsyncMock(return_value={'success': True, 'quota': 1, 'used_quota': 9})
	monkeypatch.setattr(checkin, 'query_session_user_info', query)
	assert await checkin.show_balances('chosen') == 0
	query.assert_awaited_once_with(a, 'chosen', provider, None, '2')
	assert '余额 $1.00' in capsys.readouterr().out


async def test_dashboard_redirect_to_login_finishes_without_waiting_for_balance(monkeypatch, tmp_path):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	page, context, listeners = MagicMock(), AsyncMock(), {}
	page.on.side_effect = listeners.__setitem__
	async def redirect(*args, **kwargs):
		page.main_frame.url = provider.domain + '/login'
		listeners['framenavigated'](page.main_frame)
		return SimpleNamespace(status=200)
	page.goto = AsyncMock(side_effect=redirect)
	context.new_page.return_value = page
	settings = BrowserLoginSettings(True, False, 1000, tmp_path, None, True, 'chosen')
	monkeypatch.setattr(checkin, 'load_browser_login_settings', lambda *a, **kw: settings)
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	result = await asyncio.wait_for(checkin.read_saved_dashboard_balance('chosen', provider, 'chosen', '9'), 1)
	assert result['retryable'] is False and '登录页' in result['error']
	context.close.assert_awaited_once()


@pytest.mark.parametrize('body,live', [
	({'success': True, 'data': {'id': 9, 'quota': 2000000, 'used_quota': 500000}}, True),
	({'success': True, 'data': {'id': 7, 'quota': 2000000, 'used_quota': 500000}}, False),
	('<html>human verification</html>', False),
])
async def test_bound_account_reads_its_wallet_and_never_records_a_placeholder(monkeypatch, tmp_path, body, live):
	from utils import balance_history
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	account = AccountConfig(name='local', provider='agentrouter', cookies=None, github_browser=True, browser_profile='bound')
	profile = tmp_path / 'agentrouter' / 'bound'
	profile.mkdir(parents=True)
	(profile / '.anyrouter-profile.json').write_text('{"api_user":"9"}')
	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(tmp_path))
	page, context, listeners = MagicMock(), AsyncMock(), {}
	page.on.side_effect = listeners.__setitem__
	page.is_closed.return_value = False
	page.close = AsyncMock()
	context.new_page.return_value = page
	launch = AsyncMock(return_value=context)
	monkeypatch.setattr(checkin, 'launch_login_context', launch)
	direct = Mock(side_effect=AssertionError('duplicate balance request'))
	monkeypatch.setattr(checkin, 'run_user_info_request', direct)
	async def visit(url, **kwargs):
		assert url == provider.domain + '/console/topup'
		official = SimpleNamespace(url=URL, status=200, request=SimpleNamespace(method='GET'),
			json=AsyncMock(return_value=body), text=AsyncMock(return_value=body))
		if isinstance(body, str):
			official.json.side_effect = ValueError('html')
		await listeners['response'](SimpleNamespace(url='https://other.example/api/user/self', status=200,
			request=SimpleNamespace(method='GET')))
		await listeners['response'](official)
		return SimpleNamespace(status=200)
	page.goto = AsyncMock(side_effect=visit)
	result = await checkin.query_session_user_info(account, 'local', provider, {'session':'test-only'}, '9')
	assert checkin.user_info_has_balance(result) == live
	reading = balance_history.last_reading(provider.domain, '9')
	if live:
		assert (reading['quota'], reading['used_quota']) == (4, 1)
	else:
		assert reading is None and result['retryable'] is False
		if isinstance(body, str):
			assert '网页验证' in result['error']
	assert launch.await_args.args[0].profile_dir == profile
	page.close.assert_awaited_once()
	context.close.assert_awaited_once()
	direct.assert_not_called()


@pytest.mark.parametrize('outcome', ['confirmed', 'confirmed_on_redirect', 'closed', 'limited'])
async def test_wallet_verification_observes_human_refresh_or_close_without_automatic_retry(outcome):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	page, context, listeners = MagicMock(), AsyncMock(), {}
	page.on.side_effect = page.once.side_effect = listeners.__setitem__
	page.is_closed.return_value = False
	page.close = AsyncMock()
	context.new_page.return_value = page
	awaited_response = asyncio.Event()
	async def emit(*, html=False, limited=False, document=False, user_id=9):
		reply = SimpleNamespace(url=URL, request=SimpleNamespace(method='GET', resource_type='document' if document else 'xhr'),
			status=429 if limited else 200, headers={'retry-after':'90'},
			json=AsyncMock(return_value={'success':True,'data':{'id':user_id,'quota':0,'used_quota':0}}),
			text=AsyncMock(return_value='<html>Human verification</html>'))
		if html:
			reply.json.side_effect = ValueError('html')
		await listeners['response'](reply)
	async def navigate(*_args, **_kwargs):
		await emit(html=True)
		awaited_response.set()
		return SimpleNamespace(status=200)
	page.goto = AsyncMock(side_effect=navigate)
	task = asyncio.create_task(checkin.read_wallet_in_context(context, provider, '9', interactive=True))
	await asyncio.wait_for(awaited_response.wait(), 1)
	await emit(document=True, user_id=1)  # A redirect cannot supply another account's balance.
	assert not task.done() and page.close.await_count == 0
	if outcome == 'closed':
		listeners['close']()
	else:
		await emit(limited=outcome == 'limited', document=outcome == 'confirmed_on_redirect')
	result = await asyncio.wait_for(task, 1)
	if outcome in ('confirmed', 'confirmed_on_redirect'):
		assert result['_live_balance'] and result['quota'] == 0
	else:
		assert result['retryable'] is False and ('关闭' if outcome == 'closed' else '429') in result['error']
	page.goto.assert_awaited_once()
	page.close.assert_awaited_once()


async def test_interactive_balance_command_uses_only_selected_profile_and_saves_official_balance(monkeypatch, capsys):
	from utils import balance_history
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	accounts = [AccountConfig(name=n, provider='agentrouter', cookies=None, github_browser=True, browser_profile=n+'-profile')
		for n in ('first', 'second')]
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: accounts)
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: AppConfig({'agentrouter':provider}))
	monkeypatch.setattr(checkin, 'read_profile_marker', lambda p,n,**k: {'api_user':'9' if n == 'second-profile' else '1'})
	monkeypatch.setattr(checkin, 'load_last_session', lambda *args: None)
	wallet = AsyncMock(return_value=checkin.parse_live_balance({'success':True,'data':{'id':9,'quota':1000000,'used_quota':0}}, '9'))
	monkeypatch.setattr(checkin, 'read_saved_dashboard_balance', wallet)
	assert await checkin.show_balances(None, interactive=True) == 2
	wallet.assert_not_awaited()
	assert await checkin.show_balances('second', interactive=True) == 0
	wallet.assert_awaited_once_with('second', provider, 'second-profile', '9', interactive=True)
	assert '[OK] second  余额 $2.00' in capsys.readouterr().out
	assert balance_history.last_reading(provider.domain, '9')['quota'] == 2
	assert balance_history.last_reading(provider.domain, '1') is None


async def test_http_rate_limit_stops_other_accounts_and_does_not_open_browser(monkeypatch):
	provider = ProviderConfig(name='test', domain='https://example.org')
	account = AccountConfig(name='a', cookies=None, github_browser=True)
	def limited(*args, **kwargs):
		with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={'Retry-After': '90'}))) as client:
			return checkin.get_user_info(client, {}, provider.domain + provider.user_info_path, '3')
	dashboard = AsyncMock()
	call = Mock(side_effect=limited)
	monkeypatch.setattr(checkin, 'run_user_info_request', call)
	monkeypatch.setattr(checkin, 'read_saved_dashboard_balance', dashboard)
	token = checkin.cooldowns.set({})
	try:
		for name in ('first', 'second'):
			result = await checkin.query_session_user_info(account, name, provider, {'session': 'x'}, '3')
			assert not result['retryable'] and '429' in result['error']
		assert call.call_count == 1
		settings = BrowserLoginSettings(True, False, 1000, None, None, False, 'second')
		with pytest.raises(checkin.CheckinDeferred, match='90 秒'):
			await checkin.perform_github_browser_login('second', provider, provider.name, settings)
	finally:
		checkin.cooldowns.reset(token)
	dashboard.assert_not_awaited()


async def test_cached_balance_is_timestamped_scoped_and_never_counted_as_live(monkeypatch, capsys):
	from datetime import datetime, timezone

	from utils import balance_history
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	account = AccountConfig(name='chosen', provider='agentrouter', cookies=None, github_browser=True)
	new = datetime(2026, 1, 5, tzinfo=timezone.utc)
	old = datetime(2026, 1, 4, tzinfo=timezone.utc)
	def reading(amount):
		return {'_live_balance': True, 'quota': amount, 'used_quota': 7}
	balance_history.remember(provider.domain, '99', reading(45), observed_at=new)
	balance_history.remember(provider.domain, '99', reading(20), observed_at=old)
	balance_history.remember(provider.domain, '12', reading(300), observed_at=new)
	monkeypatch.setattr(checkin.AppConfig, 'load_from_env', lambda: AppConfig({'agentrouter': provider}))
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: [account])
	monkeypatch.setattr(checkin, 'read_profile_marker', lambda *a, **k: {'api_user': '99'})
	monkeypatch.setattr(checkin, 'load_last_session', lambda *a: None)
	monkeypatch.setattr(checkin, 'query_session_user_info', AsyncMock(return_value={'success': False, 'error': '验证网页'}))
	assert await checkin.show_balances() == 1
	output = capsys.readouterr().out
	assert '上次核实 $45.00' in output and '2026-01-' in output and '300' not in output and '[OK]' not in output
	balance_history.forget(provider.domain, '99')
	assert balance_history.last_reading(provider.domain, '99') is None
	assert balance_history.last_reading(provider.domain, '12')['quota'] == 300


def test_retry_after_supports_http_date_and_invalid_header():
	from datetime import datetime, timedelta, timezone
	from email.utils import format_datetime

	from utils.rate_limit import retry_after_seconds
	header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True)
	assert 119 <= retry_after_seconds(header) <= 120
	assert retry_after_seconds('not-a-date') == 60


@pytest.mark.parametrize('status', [200, 403])
def test_balance_verification_document_does_not_start_another_dashboard(status):
	with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, html='<title>Human verification</title>'))) as client:
		result = checkin.get_user_info(client, {}, URL, '5')
	assert not result.get('use_dashboard') and not result['retryable'] and '网页验证' in result['error']

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import checkin
from utils.browser import BrowserLoginSettings
from utils.config import AccountConfig, AppConfig, ProviderConfig
from utils.profiles import is_profile_expired, read_profile_marker


@pytest.mark.parametrize(
	('url', 'title', 'expected'),
	[
		('https://github.com/login?return_to=%2Flogin%2Foauth', 'Sign in to GitHub', 'expired'),
		(
			'https://github.com/login/oauth/authorize?state=opaque',
			'Verify two-factor authentication',
			'verification_required',
		),
		('https://github.com/login/oauth/authorize', 'Authorize AgentRouter', None),
		('https://agentrouter.org/login', 'Sign in', None),
	],
)
async def test_classifies_the_actual_oauth_page(url, title, expected):
	page = SimpleNamespace(url=url, is_closed=lambda: False, title=AsyncMock(return_value=title))
	assert await checkin._github_required_action(page) == expected


@pytest.mark.asyncio
async def test_check_in_account_uses_github_browser_before_cookie_auth(monkeypatch):
	account = AccountConfig(
		name='github-account',
		provider='agentrouter',
		cookies={'session': 'old-session'},
		api_user='old-api-user',
		github_browser=True,
	)
	provider = ProviderConfig(
		name='agentrouter',
		domain='https://agentrouter.org',
		use_proxy=True,
	)
	app_config = AppConfig(providers={'agentrouter': provider})
	calls = {}

	async def fake_login_with_github_browser(account_arg, account_name, provider_config, provider_name):
		calls['github_browser'] = (account_arg, account_name, provider_config.name, provider_name)
		return checkin.BrowserLoginResult(
			cookies={'session': 'new-session'},
			api_user='new-api-user',
			user_profile={'id': 123456, 'quota': 17_500_000, 'used_quota': 0},
		)

	def fake_run_user_info_request(cookies, account_arg, account_name, provider_config, **kwargs):
		calls['check_in'] = {
			'cookies': cookies,
			'account': account_arg,
			'account_name': account_name,
			'provider': provider_config.name,
			'api_user_override': kwargs.get('api_user_override'),
			'use_proxy': kwargs.get('use_proxy'),
		}
		return {'success': True, 'quota': 35.0, 'used_quota': 0.0}

	monkeypatch.setattr(checkin, 'login_with_github_browser', fake_login_with_github_browser)
	monkeypatch.setattr(checkin, 'run_user_info_request', fake_run_user_info_request)
	monkeypatch.setattr(checkin, 'load_last_session', lambda account_name: None)
	monkeypatch.setattr(checkin, 'save_last_session', lambda account_name, cookies, api_user: None)

	result = await checkin.check_in_account(account, 0, app_config)

	assert result[0] is True
	assert result[1] is None
	assert result[2] == {
		'success': True,
		'quota': 35.0,
		'used_quota': 0.0,
		'display': ':money: Current balance: $35.0, Used: $0.0',
	}
	assert calls['github_browser'] == (account, 'github-account', 'agentrouter', 'agentrouter')
	assert calls['check_in']['cookies'] == {'session': 'new-session'}
	assert calls['check_in']['api_user_override'] == 'new-api-user'
	assert calls['check_in']['use_proxy'] is True


@pytest.mark.parametrize('flow', ['popup', 'same_page', 'wallet', 'wallet_blocked', 'no_receipt', 'wrong_user', 'limited'])
async def test_scheduled_auth_requires_official_receipt_and_matching_account(monkeypatch, tmp_path, flow):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	settings = BrowserLoginSettings(True, False, 300, tmp_path, None, True, 'chosen')
	page, context = MagicMock(), MagicMock()
	page.url = 'about:blank'
	page.add_init_script = AsyncMock()
	page.is_closed.return_value = False
	context.pages = [page]
	context.close = AsyncMock()
	context.new_page = AsyncMock(return_value=page)
	context.cookies = AsyncMock(return_value=[{'name': 'session', 'value': 'new'}])
	listeners = {}
	context.on.side_effect = context.once.side_effect = listeners.__setitem__
	async def goto(url, **kwargs):
		page.url = url
	page.goto = AsyncMock(side_effect=goto)
	async def emit(path, data, status=200):
		await listeners['response'](SimpleNamespace(url=provider.domain+path, status=status, headers={'retry-after': '9'},
			request=SimpleNamespace(method='GET'), json=AsyncMock(return_value=data)))
	self_data = {'success': True, 'data': {'id': 42, 'quota': 0, 'used_quota': 0}}
	async def entry(*args, **kwargs):
		if flow == 'limited':
			await emit('/api/oauth/state', {}, 429)
		else:
			await emit(provider.user_info_path, self_data)  # Old identity cannot stand in for a callback.
			if flow == 'popup':
				popup = MagicMock()
				listeners['page'](popup)
				popup.once.call_args.args[1]()
			if flow != 'no_receipt':
				await emit(provider.github_auth_path, {'success': True, 'data': {'id': 17 if flow == 'wrong_user' else 42}})
				if flow not in ('wallet', 'wallet_blocked'):
					await emit(provider.user_info_path, self_data)
		return True
	monkeypatch.setattr(checkin, 'fresh_provider_session', lambda *args: nullcontext())
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'launch_login_context', AsyncMock(return_value=context))
	monkeypatch.setattr(checkin, 'click_github_login_entry', AsyncMock(side_effect=entry))
	monkeypatch.setattr(checkin, 'read_profile_marker', lambda *a, **kw: {'api_user': '42'})
	monkeypatch.setattr(checkin, 'wait_for_session_cookie', AsyncMock(return_value=True))
	wallet_result = (checkin.balance_document_error('human verification') if flow == 'wallet_blocked'
		else checkin.parse_live_balance(self_data, '42'))
	wallet = AsyncMock(return_value=wallet_result)
	monkeypatch.setattr(checkin, 'read_wallet_in_context', wallet)
	if flow in ('no_receipt', 'wrong_user', 'limited'):
		expected = {'no_receipt':'未收到', 'wrong_user':'不同的账号', 'limited':'429'}[flow]
		with pytest.raises(checkin.CheckinDeferred, match=expected):
			await checkin.perform_github_browser_login('chosen', provider, 'agentrouter', settings)
	else:
		result = await checkin.perform_github_browser_login('chosen', provider, 'agentrouter', settings)
		assert result.api_user == '42'
		if flow == 'wallet_blocked':
			assert result.balance_error == wallet_result and result.live_balance is None
			query = AsyncMock(return_value={'quota': 5, 'success': True})
			monkeypatch.setattr(checkin, 'query_session_user_info', query)
			assert (await checkin.query_post_login_balance(None, 'chosen', provider, result))['quota'] == 5
			query.assert_awaited_once_with(None, 'chosen', provider, result.cookies, '42', wallet=wallet_result, include_receipts=True)
		else:
			assert result.live_balance['quota'] == 0
	if flow in ('wallet', 'wallet_blocked'):
		wallet.assert_awaited_once_with(context, provider, '42')
	else:
		wallet.assert_not_awaited()
	assert [c.args[0] for c in page.goto.await_args_list] == [provider.domain+'/login']
	context.close.assert_awaited_once()


async def test_failed_oauth_restores_only_provider_session_and_user(monkeypatch):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	page, context = MagicMock(), AsyncMock()
	page.is_closed.return_value = False
	page.evaluate = AsyncMock(side_effect=['previous-user', None, None])
	previous = {'name': 'session', 'domain': 'agentrouter.org', 'path': '/', 'value': 'original'}
	context.cookies.return_value = [previous, {'name': 'unrelated', 'value': 'keep'}]
	monkeypatch.setattr(checkin, '_open_storage_document', AsyncMock())
	with pytest.raises(checkin.CheckinDeferred):
		async with checkin.fresh_provider_session(context, page, provider):
			raise checkin.CheckinDeferred('429')
	context.cookies.assert_awaited_once_with(provider.domain)
	context.clear_cookies.assert_awaited_once_with(name='session', domain='agentrouter.org', path='/')
	context.add_cookies.assert_awaited_once_with([previous])
	assert page.evaluate.await_args.args[1] == 'previous-user'


@pytest.mark.asyncio
async def test_login_with_github_browser_rejects_unverified_profile(monkeypatch, tmp_path):
	profile_dir = tmp_path / 'unverified-profile'
	profile_dir.mkdir()
	calls = {}

	def fake_load_browser_login_settings(
		account_name,
		provider_name,
		*,
		persist_profile,
		browser_profile=None,
		reset_profile=False,
	):
		return BrowserLoginSettings(
			headless=True,
			humanize=True,
			wait_timeout_ms=60_000,
			profile_dir=profile_dir,
			cloakbrowser_binary_path=None,
			persist_profile=True,
			browser_profile=browser_profile,
		)

	async def fake_perform_github_browser_login(*args, **kwargs):
		calls['login'] = True
		return checkin.BrowserLoginResult(cookies={'session': 'new-session'}, api_user='123456')

	monkeypatch.setattr(checkin, 'load_browser_login_settings', fake_load_browser_login_settings)
	monkeypatch.setattr(checkin, 'perform_github_browser_login', fake_perform_github_browser_login)
	account = AccountConfig(
		name='profile_main',
		provider='agentrouter',
		cookies=None,
		api_user=None,
		github_browser=True,
		browser_profile='profile_main',
	)
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')

	result = await checkin.login_with_github_browser(account, 'profile_main', provider, 'agentrouter')

	assert result is None
	assert 'login' not in calls


@pytest.mark.asyncio
async def test_login_with_github_browser_keeps_profile_valid_after_single_failure(monkeypatch, tmp_path):
	profile_root = tmp_path / 'profiles'
	profile_dir = profile_root / 'agentrouter' / 'profile_main'
	profile_dir.mkdir(parents=True)
	(profile_dir / '.anyrouter-profile.json').write_text('{"status":"valid"}')

	def fake_load_browser_login_settings(
		account_name,
		provider_name,
		*,
		persist_profile,
		browser_profile=None,
		reset_profile=False,
	):
		return BrowserLoginSettings(
			headless=True,
			humanize=True,
			wait_timeout_ms=60_000,
			profile_dir=profile_dir,
			cloakbrowser_binary_path=None,
			persist_profile=True,
			browser_profile=browser_profile,
		)

	async def fake_perform_github_browser_login(*args, **kwargs):
		return None

	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(profile_root))
	monkeypatch.setattr(checkin, 'load_browser_login_settings', fake_load_browser_login_settings)
	monkeypatch.setattr(checkin, 'perform_github_browser_login', fake_perform_github_browser_login)
	account = AccountConfig(
		name='profile_main',
		provider='agentrouter',
		cookies=None,
		api_user=None,
		github_browser=True,
		browser_profile='profile_main',
	)
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')

	result = await checkin.login_with_github_browser(account, 'profile_main', provider, 'agentrouter')

	assert result is None
	assert not is_profile_expired('agentrouter', 'profile_main', profile_root=profile_root)


@pytest.mark.asyncio
async def test_login_with_github_browser_restores_expired_profile_after_success(monkeypatch, tmp_path):
	profile_root = tmp_path / 'profiles'
	profile_dir = profile_root / 'agentrouter' / 'profile_main'
	profile_dir.mkdir(parents=True)
	marker = {
		'provider': 'agentrouter',
		'profile': 'profile_main',
		'api_user': '123456',
		'verified_at': '2026-07-09 13:40:07',
		'status': 'expired',
	}
	(profile_dir / '.anyrouter-profile.json').write_text(json.dumps(marker))

	def fake_load_browser_login_settings(
		account_name,
		provider_name,
		*,
		persist_profile,
		browser_profile=None,
		reset_profile=False,
	):
		return BrowserLoginSettings(
			headless=True,
			humanize=True,
			wait_timeout_ms=60_000,
			profile_dir=profile_dir,
			cloakbrowser_binary_path=None,
			persist_profile=True,
			browser_profile=browser_profile,
		)

	async def fake_perform_github_browser_login(*args, **kwargs):
		return checkin.BrowserLoginResult(cookies={'session': 'new-session'}, api_user='123456')

	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(profile_root))
	monkeypatch.setattr(checkin, 'load_browser_login_settings', fake_load_browser_login_settings)
	monkeypatch.setattr(checkin, 'perform_github_browser_login', fake_perform_github_browser_login)
	account = AccountConfig(
		name='profile_main',
		provider='agentrouter',
		cookies=None,
		api_user=None,
		github_browser=True,
		browser_profile='profile_main',
	)
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')

	result = await checkin.login_with_github_browser(account, 'profile_main', provider, 'agentrouter')

	assert result == checkin.BrowserLoginResult(cookies={'session': 'new-session'}, api_user='123456')
	assert read_profile_marker('agentrouter', 'profile_main', profile_root=profile_root) == {
		**marker,
		'status': 'valid',
	}


@pytest.mark.asyncio
async def test_check_in_account_does_not_expire_profile_on_transient_login_failure(monkeypatch, tmp_path):
	profile_root = tmp_path / 'profiles'
	profile_dir = profile_root / 'agentrouter' / 'profile_main'
	profile_dir.mkdir(parents=True)
	(profile_dir / '.anyrouter-profile.json').write_text('{"status":"valid"}')
	account = AccountConfig(
		name='profile_main',
		provider='agentrouter',
		cookies=None,
		api_user=None,
		github_browser=True,
		browser_profile='profile_main',
	)
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	app_config = AppConfig(providers={'agentrouter': provider})

	async def fake_login_with_github_browser(*args, **kwargs):
		return None

	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(profile_root))
	monkeypatch.setattr(checkin, 'login_with_github_browser', fake_login_with_github_browser)

	result = await checkin.check_in_account(
		account,
		0,
		app_config,
		query_previous_balance=False,
	)

	assert result == (False, None, None)
	assert not is_profile_expired('agentrouter', 'profile_main', profile_root=profile_root)


@pytest.mark.parametrize('flow', ['remembered', 'existing_popup', 'approval', 'two_factor', 'retry', 'cancel', 'no_session'])
async def test_add_waits_for_agentrouter_identity_and_closes_its_context(monkeypatch, tmp_path, flow):
	provider = ProviderConfig(name='agentrouter', domain='https://agentrouter.org')
	callback = provider.domain + provider.github_auth_path
	self_url = provider.domain + provider.user_info_path
	listeners, tab_listeners, tab_events = {}, {}, {}
	page, context = MagicMock(), MagicMock()
	context.pages = [page]
	page.url = 'about:blank'
	page.add_init_script = AsyncMock()
	page.on.side_effect = tab_events.__setitem__
	page.once.side_effect = tab_listeners.__setitem__
	context.on.side_effect = context.once.side_effect = listeners.__setitem__
	context.close = AsyncMock()
	context.new_page = AsyncMock(return_value=page)
	launched = asyncio.Event()
	settings = BrowserLoginSettings(False, False, 1000, tmp_path, None, True, 'llj')

	async def respond(url, payload):
		await listeners['response'](SimpleNamespace(url=url, status=200, request=SimpleNamespace(method='GET'), json=AsyncMock(return_value=payload)))

	identity = {'success': True, 'data': {'id': 42, 'access_token': 'not-for-storage'}}

	async def navigate(url, **kwargs):
		page.url = url
		if flow == 'remembered':
			await respond(callback, identity)
			page.url = provider.domain + '/console'
		if flow == 'existing_popup':
			popup = MagicMock()
			popup.url = 'https://github.com/login'
			await tab_events['popup'](popup)  # Opener is still on the provider login page.
		launched.set()

	page.goto = AsyncMock(side_effect=navigate)
	entry_started = asyncio.Event()

	async def select_github(*args, **kwargs):
		entry_started.set()
		if flow == 'cancel':
			# Closing the window while the login-entry search is still running
			# must also return control to the CLI immediately.
			await asyncio.Event().wait()
		return True

	click = AsyncMock(side_effect=select_github)
	launch = AsyncMock(return_value=context)
	monkeypatch.setattr(checkin, 'launch_login_context', launch)
	monkeypatch.setattr(checkin, 'prepare_browser_page', AsyncMock())
	monkeypatch.setattr(checkin, 'fresh_provider_session', lambda *args: nullcontext())
	monkeypatch.setattr(checkin, 'click_github_login_entry', click)
	monkeypatch.setattr(checkin, 'wait_for_session_cookie', AsyncMock(return_value=flow != 'no_session'))
	task = asyncio.create_task(checkin.perform_github_browser_login('llj', provider, 'agentrouter', settings, interactive=True))
	await asyncio.wait_for(launched.wait(), 1)
	if flow == 'existing_popup':
		assert not task.done()
		click.assert_not_awaited()
		await respond(callback, identity)
	elif flow != 'remembered':
		await asyncio.wait_for(entry_started.wait(), 1)
		click.assert_awaited_once()
		# Navigation, a pre-existing self response, and closing the GitHub popup are insufficient.
		popup, popup_listeners = MagicMock(), {}
		popup.once.side_effect = popup_listeners.__setitem__
		listeners['page'](popup)
		await respond('https://github.com/login/oauth/authorize', identity)
		await respond(self_url, identity)
		await respond('https://wrong.example/api/oauth/github', identity)
		popup_listeners['close']()
		assert not task.done()
		context.close.assert_not_awaited()
		if flow == 'cancel':
			tab_listeners['close']()
		else:
			if flow == 'retry':
				await respond(callback, {'success': False})
				await respond(self_url, identity)
				assert not task.done()
			if flow == 'two_factor':
				await respond(callback, {'success': True, 'data': {}})
				assert not task.done()
				await respond(self_url, identity)
			else:
				await respond(callback, identity)
	else:
		click.assert_not_awaited()
	result = await asyncio.wait_for(task, 1)
	launch.assert_awaited_once_with(settings, use_proxy=provider.use_proxy, require_sandbox=True)
	context.new_page.assert_not_awaited()  # Reuse the initial blank tab.
	context.close.assert_awaited_once()
	if flow in ('cancel', 'no_session'):
		assert result is None
	else:
		assert result.api_user == '42'
		assert result.user_profile == {'id': 42}

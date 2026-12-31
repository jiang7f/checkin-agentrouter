import asyncio
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Locator, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeout

from utils.browser import (
	click_github_login_entry,
	launch_login_context,
	load_browser_login_settings,
	watch_github_login_start,
)


async def test_does_not_click_again_if_the_click_result_is_lost():
	page = MagicMock()
	page.evaluate = AsyncMock(side_effect=['ready', True])
	entry = page.get_by_role.return_value.or_.return_value.first
	entry.wait_for = AsyncMock()
	entry.click = AsyncMock(side_effect=PlaywrightTimeout('result lost after dispatch'))
	assert await click_github_login_entry(page, 500, started=asyncio.Event())
	entry.click.assert_awaited_once()
	assert not entry.click.await_args.kwargs.get('force')


@pytest.fixture
async def context(tmp_path, monkeypatch):
	binary = os.getenv('CHECKIN_TEST_CHROMIUM')
	if not binary:
		async with async_playwright() as playwright:
			binary = playwright.chromium.executable_path
		if not Path(binary).is_file():
			pytest.skip('Set CHECKIN_TEST_CHROMIUM to run the offline Chromium login tests')
	monkeypatch.setenv('CLOAKBROWSER_BINARY_PATH', binary)
	monkeypatch.setenv('CLOAKBROWSER_AUTO_UPDATE', 'false')
	monkeypatch.setenv('CHECKIN_BROWSER_PROFILE_DIR', str(tmp_path))
	settings = replace(load_browser_login_settings('binding', 'agentrouter'), headless=True, humanize=False)
	binding = await launch_login_context(settings, require_sandbox=True)
	try:
		yield binding
	finally:
		await binding.close()


async def test_binding_browser_does_not_disable_sandbox(context):
	page = context.pages[0]
	await page.goto('chrome://version')
	args = (await page.locator('#command_line').inner_text()).split()
	assert any(arg.startswith('--user-data-dir=') for arg in args)
	assert '--no-sandbox' not in args


@pytest.mark.parametrize('flow', [
	'first', 'manual_popup', 'delayed_rerender', 'overlap', 'same_tab', 'site_popup', 'site_during_click', 'manual_retry',
])
async def test_one_github_tab_per_binding(context, flow, monkeypatch):
	"""Real windows and events; all requests, including GitHub, are served locally."""
	login = 'https://agentrouter.test/login'
	github = 'https://github.com/login'
	requests = []
	html = """<button id="entry"><span>Continue with GitHub</span></button><script>
		window.clicks = 0;
		document.addEventListener('click', async e => {
			if (!e.target.closest('#entry')) return;
			window.clicks++;
			if (MODE === 'delayed_rerender') {
				entry.replaceWith(entry.cloneNode(true));
				await new Promise(resolve => {window.resumeLogin = resolve});
			}
			if (!(await (await fetch('/api/oauth/state')).json()).success) {
				document.body.dataset.state = 'retry';
				return;
			}
			if (MODE === 'same_tab') location.assign('https://github.com/login');
			else window.open('https://github.com/login');
		});
		</script>""".replace('MODE', repr(flow))
	async def serve(route):
		url = urlsplit(route.request.url)
		if route.request.url == login:
			await route.fulfill(content_type='text/html', body=html)
		elif url.netloc == 'agentrouter.test' and url.path == '/api/oauth/state':
			requests.append('state')
			await route.fulfill(json={'success': flow != 'manual_retry' or requests != ['state'], 'data': 'test'})
		elif route.request.url == github:
			requests.append('github')
			await route.fulfill(content_type='text/html', body='<title>Test GitHub sign-in</title>')
		else:
			await route.abort()
	await context.route('**/*', serve)
	old_tab = await context.new_page()
	await old_tab.goto(github)
	requests.clear()
	page = await context.new_page()
	popup_opened = asyncio.get_running_loop().create_future()
	page.once('popup', lambda popup: popup_opened.set_result(popup))
	started, tabs = await watch_github_login_start(page, login)
	await page.goto(login)
	if flow == 'site_popup':
		async with page.expect_popup() as popup:
			await page.evaluate("window.open('about:blank')")
		await (await popup.value).goto(github)
	elif flow in ('overlap', 'site_during_click'):
		native_click = Locator.click
		async def concurrent_click(locator, **kwargs):
			if flow == 'overlap':
				await native_click(page.locator('#entry span'))
			else:
				await page.evaluate("window.open('https://github.com/login')")
				await asyncio.wait_for(started.wait(), 2)
			await native_click(locator, **kwargs)
		monkeypatch.setattr(Locator, 'click', concurrent_click)
	elif flow not in ('first', 'manual_retry'):
		await page.locator('#entry span').click()
	if flow in ('manual_popup', 'same_tab', 'site_popup'):
		await asyncio.wait_for(started.wait(), 2)
	elif flow == 'delayed_rerender':
		assert not started.is_set() and not requests
	assert await click_github_login_entry(page, 2000, started=started)
	if flow == 'delayed_rerender':
		await page.evaluate('window.resumeLogin()')
	if flow == 'manual_retry':
		await page.locator('body[data-state="retry"]').wait_for(state='attached')
		await page.locator('#entry span').click()
	if flow != 'same_tab':
		clicks = {'site_popup': 0, 'site_during_click': 0, 'manual_retry': 2}.get(flow, 1)
		assert await page.evaluate('window.clicks') == clicks
	await asyncio.wait_for(started.wait(), 2)
	destination = page if flow == 'same_tab' else await asyncio.wait_for(popup_opened, 3)
	await destination.wait_for_url(github, timeout=3000)
	assert destination in tabs
	assert old_tab not in tabs and not old_tab.is_closed()
	states = {'site_popup': 0, 'site_during_click': 0, 'manual_retry': 2}.get(flow, 1)
	assert requests == ['state'] * states + ['github']
	assert len(tabs) == (1 if flow == 'same_tab' else 2)

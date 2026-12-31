#!/usr/bin/env python3
"""
AgentRouter 本地每日签到脚本
"""

import asyncio
import contextvars
import hashlib
import json
import math
import os
import sys
import threading
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from shlex import quote
from urllib.parse import urlparse

from rich.console import Console
from rich.markup import escape
from rich.progress import BarColumn, Progress, TaskID, TextColumn, TimeElapsedColumn

if hasattr(sys.stdout, 'reconfigure'):
	sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, 'reconfigure'):
	sys.stderr.reconfigure(line_buffering=True)

# 并发签到按输出环境选择展示方式。交互终端使用 Rich 固定显示每个账号的进度，账号日志先缓冲。
# 非交互日志实时输出账号前缀，并用心跳报告长时间运行的步骤。contextvars 会随 asyncio.to_thread
# 进入浏览器和 HTTP 线程，因此 utils/browser.py 等模块里的 print 仍能归属到正确账号。
_real_stdout = sys.stdout
_stdout_lock = threading.Lock()
_current_log: contextvars.ContextVar = contextvars.ContextVar('checkin_current_log', default=None)
_oauth_gate: contextvars.ContextVar[asyncio.Semaphore | None] = contextvars.ContextVar(
	'checkin_oauth_gate', default=None
)


class _BalanceQueryGate:
	"""串行余额查询，并让签到后查询优先于尚未开始的签到前查询。"""

	def __init__(self) -> None:
		self._condition = asyncio.Condition()
		self._locked = False
		self._post_waiters = 0

	@asynccontextmanager
	async def hold(self, *, post_login: bool):
		async with self._condition:
			if post_login:
				self._post_waiters += 1
			try:
				await self._condition.wait_for(
					lambda: not self._locked and (post_login or self._post_waiters == 0)
				)
				self._locked = True
			finally:
				if post_login:
					self._post_waiters -= 1
		try:
			yield
		finally:
			async with self._condition:
				self._locked = False
				self._condition.notify_all()


_balance_query_gate: contextvars.ContextVar[_BalanceQueryGate | None] = contextvars.ContextVar(
	'checkin_balance_query_gate', default=None
)
_PREFIX_COLORS = (36, 32, 33, 35, 34, 31)  # cyan / green / yellow / magenta / blue / red


class _AccountLog:
	"""保存单个账号的输出缓冲、进度状态和非 TTY 行前缀。"""

	__slots__ = (
		'name',
		'prefix',
		'partial',
		'last_line',
		'start',
		'lines',
		'emit_lines',
		'task_id',
		'step',
		'message',
		'attempt',
		'max_attempts',
		'display',
	)

	def __init__(self, name: str, prefix: str, *, emit_lines: bool = True):
		self.name = name
		self.prefix = prefix
		self.partial = ''
		self.last_line = ''
		self.start: float | None = None
		self.lines: list[str] = []
		self.emit_lines = emit_lines
		self.task_id: TaskID | None = None
		self.step = 0
		self.message = '等待'
		self.attempt = 1
		self.max_attempts = 1
		self.display = None


class _ContextStdout:
	"""按当前账号 context 缓冲输出，或在非 TTY 模式下实时写出完整行。"""

	def write(self, data):
		log = _current_log.get()
		if log is None:
			return _real_stdout.write(data)
		log.partial += data
		lines = []
		while '\n' in log.partial:
			line, log.partial = log.partial.split('\n', 1)
			log.lines.append(line)
			if line.strip():
				log.last_line = line.strip()
			if log.emit_lines:
				lines.append(f'{log.prefix}{line}\n')
		if lines:
			with _stdout_lock:
				_real_stdout.write(''.join(lines))
				_real_stdout.flush()
		return len(data)

	def flush(self):
		if _current_log.get() is None:
			_real_stdout.flush()

	def __getattr__(self, name):
		return getattr(_real_stdout, name)


sys.stdout = _ContextStdout()


class _AccountProgressDisplay:
	"""管理多账号 Rich 进度行，并协调进度运行期间的标准输出。"""

	def __init__(self, logs: list[_AccountLog], *, console: Console | None = None, auto_refresh: bool = True):
		self.console = console or Console(file=_real_stdout)
		self.progress = Progress(
			TextColumn('{task.description}'),
			BarColumn(bar_width=18),
			TextColumn('步骤 {task.completed:.0f}/{task.total:.0f}'),
			TextColumn('{task.fields[attempt]}'),
			TextColumn('{task.fields[message]}'),
			TimeElapsedColumn(),
			console=self.console,
			auto_refresh=auto_refresh,
			transient=False,
			redirect_stdout=False,
			# CloakBrowser 等依赖会写 stderr，必须交给 Live 协调，否则终端会残留旧进度行。
			redirect_stderr=True,
		)
		self._original_stdout = None
		width = max((len(log.name) for log in logs), default=0)
		for index, log in enumerate(logs):
			color = ('cyan', 'green', 'yellow', 'magenta', 'blue', 'red')[index % 6]
			log.task_id = self.progress.add_task(
				f'[{color}]{escape(log.name.ljust(width))}[/{color}]',
				total=4,
				completed=0,
				attempt='',
				message='等待',
				start=False,
			)
			log.display = self

	def start(self) -> None:
		if self._original_stdout is None:
			self._original_stdout = sys.stdout
			sys.stdout = _ContextStdout()
		try:
			self.progress.start()
		except BaseException:
			try:
				self.progress.stop()
			except BaseException:
				pass
			finally:
				sys.stdout = self._original_stdout
				self._original_stdout = None
			raise

	def stop(self) -> None:
		try:
			self.progress.stop()
		finally:
			if self._original_stdout is not None:
				sys.stdout = self._original_stdout
				self._original_stdout = None

	def refresh(self) -> None:
		self.progress.refresh()

	def start_account(self, log: _AccountLog) -> None:
		if log.task_id is None:
			raise RuntimeError(f'Progress task is not initialized for {log.name}')
		if log.start is not None:
			return
		log.start = time.monotonic()
		self.progress.start_task(log.task_id)

	def update(self, log: _AccountLog, *, step: int, message: str, attempt: int, max_attempts: int) -> None:
		if log.task_id is None:
			raise RuntimeError(f'Progress task is not initialized for {log.name}')
		log.step = step
		log.message = message
		log.attempt = attempt
		log.max_attempts = max_attempts
		self.progress.update(
			log.task_id,
			completed=step,
			attempt=f'第 {attempt}/{max_attempts} 次' if attempt > 1 else '',
			message=message,
		)

	def finish(self, log: _AccountLog, message: str) -> None:
		self.update(log, step=4, message=message, attempt=log.attempt, max_attempts=log.max_attempts)

	def fail(self, log: _AccountLog) -> None:
		self.update(log, step=log.step, message='[red]失败[/red]', attempt=log.attempt, max_attempts=log.max_attempts)

	def interrupt(self, log: _AccountLog) -> None:
		self.update(log, step=log.step, message='[yellow]中断[/yellow]', attempt=log.attempt, max_attempts=log.max_attempts)


def _set_account_step(step: int, message: str) -> None:
	log = _current_log.get()
	if log is None:
		return
	log.step = step
	log.message = message
	if log.display is not None:
		log.display.update(log, step=step, message=message, attempt=log.attempt, max_attempts=log.max_attempts)


def _set_account_attempt(attempt: int, max_attempts: int) -> None:
	log = _current_log.get()
	if log is None:
		return
	log.attempt = attempt
	log.max_attempts = max_attempts
	if log.display is not None:
		log.display.update(log, step=log.step, message=log.message, attempt=attempt, max_attempts=max_attempts)


def _format_progress_result(result: dict) -> str:
	if not result['success']:
		return '失败'
	detail = result['daily_detail']
	parts = ['已签到']
	quota = detail.get('after_quota')
	reward = detail.get('check_in_reward')
	if quota is None:
		return f'已签到 · 本次签到 +${reward_amount(reward)}' if reward is not None else '已签到 · 余额未取得'
	parts.append(f'余额 ${quota:.2f}')
	if reward is not None:
		parts.append(f'(+${reward_amount(reward)})')
	return ' '.join(parts)


def _make_line_prefix(name: str, width: int, index: int) -> str:
	"""生成账号行前缀；在真实终端下按账号上色，日志文件里则用纯文本。"""
	sep = f'{name.ljust(width)} │ '
	if _real_stdout.isatty():
		color = _PREFIX_COLORS[index % len(_PREFIX_COLORS)]
		return f'\x1b[{color}m{sep}\x1b[0m'
	return sep


def _flush_log_partial(log: _AccountLog) -> None:
	"""账号结束时，把没有换行结尾的残余内容补一个前缀后输出。"""
	if not log.partial:
		return
	log.lines.append(log.partial)
	if log.emit_lines:
		with _stdout_lock:
			_real_stdout.write(f'{log.prefix}{log.partial}\n')
			_real_stdout.flush()
	log.partial = ''


async def _heartbeat(active_logs: dict, interval: float = 5.0) -> None:
	"""定时汇报仍在运行的账号已耗时和当前步骤，让长阻塞步骤不至于看起来卡死。"""
	try:
		while True:
			await asyncio.sleep(interval)
			with _stdout_lock:
				parts = []
				for log in active_logs.values():
					elapsed = int(time.monotonic() - log.start) if log.start is not None else 0
					step = log.last_line[:48] if log.last_line else 'working'
					parts.append(f'{log.name} {elapsed}s（{step}）')
				if parts:
					_real_stdout.write('··· 进行中: ' + ' | '.join(parts) + '\n')
					_real_stdout.flush()
	except asyncio.CancelledError:
		pass


def _should_use_progress(concurrency: int, account_count: int) -> bool:
	return concurrency > 1 and account_count > 1 and _real_stdout.isatty()


def _print_buffered_account_logs(
	logs: list[_AccountLog],
	results: list[dict],
	*,
	include_success: bool,
) -> None:
	for log, result in zip(logs, results, strict=True):
		if (result['success'] and not include_success) or not log.lines:
			continue
		heading = '调试详情' if result['success'] else '失败详情'
		with _stdout_lock:
			_real_stdout.write(f'\n[{log.name}] {heading}\n')
			for line in log.lines:
				_real_stdout.write(f'{log.prefix}{line}\n')
			_real_stdout.flush()


def _print_exceptional_account_logs(
	logs: list[_AccountLog],
	tasks: list[asyncio.Task],
	*,
	include_success: bool,
) -> None:
	for log, task in zip(logs, tasks, strict=True):
		if not log.lines:
			continue
		if task.cancelled() or task.exception() is not None:
			heading = '中断详情'
		else:
			result = task.result()
			if result['success'] and not include_success:
				continue
			heading = '调试详情' if result['success'] else '失败详情'
		with _stdout_lock:
			_real_stdout.write(f'\n[{log.name}] {heading}\n')
			for line in log.lines:
				_real_stdout.write(f'{log.prefix}{line}\n')
			_real_stdout.flush()


import httpx
from cloakbrowser import launch_async
from dotenv import load_dotenv

load_dotenv(Path.cwd() / '.env')

from utils import account_ledger, balance_history
from utils.browser import (
	BrowserLoginResult,
	click_github_login_entry,
	confirm_github_oauth,
	has_session_cookie,
	is_logged_in,
	is_user_info_response,
	launch_login_context,
	load_browser_login_settings,
	login_with_email_form,
	navigate_login_page,
	prepare_browser_page,
	save_login_screenshot,
	take_pending_screenshots,
	verify_browser_login,
	wait_for_session_cookie,
	wait_for_waf_ready,
	watch_github_login_start,
)
from utils.config import AccountConfig, AppConfig, load_accounts_config, load_agentrouter_profile_accounts
from utils.debug import debug_print, is_debug_enabled
from utils.macos_browser import configure_macos_background_browser
from utils.notify import notify
from utils.profiles import (
	delete_profile,
	get_profile_status,
	is_profile_dir_verified,
	list_profile_names,
	mark_profile_dir_valid,
	mark_profile_verified,
	read_profile_marker,
	set_profile_status,
	validate_profile_name,
)
from utils.proxy import get_playwright_proxy, get_proxy_server
from utils.rate_limit import (
	CheckinDeferred,
	ProviderRateLimited,
	after_cooldown,
	cooldowns,
	note_limit,
	remaining_limit,
	retry_after_seconds,
)
from utils.report import format_account_report, format_daily_notification, reward_amount

BALANCE_HASH_FILE = 'balance_hash.txt'
LAST_SESSIONS_FILE = 'last_sessions.json'
DEFAULT_PROFILE_PROVIDER = 'agentrouter'
CLI_COMMAND = 'checkin-agentrouter'
NOTIFICATION_TITLE = 'AgentRouter 每日签到'


def load_balance_hash():
	"""加载余额hash"""
	try:
		if os.path.exists(BALANCE_HASH_FILE):
			with open(BALANCE_HASH_FILE, 'r', encoding='utf-8') as f:
				return f.read().strip()
	except Exception:  # nosec B110
		pass
	return None


def save_balance_hash(balance_hash):
	"""保存余额hash"""
	try:
		with open(BALANCE_HASH_FILE, 'w', encoding='utf-8') as f:
			f.write(balance_hash)
	except Exception as e:
		print(f'Warning: Failed to save balance hash: {e}')


def generate_balance_hash(balances):
	"""生成余额数据的hash"""
	simple_balances = (
		{k: {'quota': v.get('quota'), 'used': v.get('used')} for k, v in balances.items()} if balances else {}
	)
	balance_json = json.dumps(simple_balances, sort_keys=True, separators=(',', ':'))
	return hashlib.sha256(balance_json.encode('utf-8')).hexdigest()[:16]


def _total_user_info(user_info: dict | None) -> float | None:
	if not user_info or not user_info.get('success'):
		return None
	try:
		return float(user_info['quota']) + float(user_info['used_quota'])
	except (KeyError, TypeError, ValueError):
		return None


def calculate_check_in_reward(user_info_before: dict | None, user_info_after: dict | None) -> float | None:
	before_total = _total_user_info(user_info_before)
	after_total = _total_user_info(user_info_after)
	if before_total is None or after_total is None:
		return None
	increment = round(after_total - before_total, 2)
	return max(0.0, increment) if increment >= 0 else None


def get_profile_root() -> Path:
	return Path(os.getenv('CHECKIN_BROWSER_PROFILE_DIR', '.browser_profiles'))


def get_env_file_path() -> Path:
	return Path(os.getenv('CHECKIN_ENV_FILE', '.env'))


def get_last_sessions_file_path() -> Path:
	return Path(os.getenv('CHECKIN_LAST_SESSIONS_FILE', LAST_SESSIONS_FILE))


def load_last_sessions() -> dict:
	session_file = get_last_sessions_file_path()
	if not session_file.exists():
		return {}
	try:
		data = json.loads(session_file.read_text(encoding='utf-8'))
	except Exception:  # nosec B110
		return {}
	return data if isinstance(data, dict) else {}


def save_last_sessions(sessions: dict) -> None:
	session_file = get_last_sessions_file_path()
	session_file.parent.mkdir(parents=True, exist_ok=True)
	session_file.write_text(
		json.dumps(sessions, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n',
		encoding='utf-8',
	)


def load_last_session(account_name: str) -> dict | None:
	session = load_last_sessions().get(account_name)
	if not isinstance(session, dict):
		return None
	cookies = session.get('cookies')
	api_user = session.get('api_user')
	if not isinstance(cookies, dict) or not cookies.get('session'):
		return None
	checkin_date = session.get('checkin_date')
	return {
		'cookies': cookies,
		'api_user': api_user if isinstance(api_user, str) else None,
		'checkin_date': checkin_date if isinstance(checkin_date, str) else None,
	}


def save_last_session(account_name: str, cookies: dict, api_user: str | None) -> None:
	session_cookie = cookies.get('session') if isinstance(cookies, dict) else None
	if not session_cookie:
		return
	sessions = load_last_sessions()
	sessions[account_name] = {
		'cookies': {'session': session_cookie},
		'api_user': api_user,
		'checkin_date': datetime.now().date().isoformat(),
	}
	save_last_sessions(sessions)


def delete_last_session(account_name: str) -> None:
	sessions = load_last_sessions()
	if account_name not in sessions:
		return
	del sessions[account_name]
	save_last_sessions(sessions)


def load_agentrouter_profile_names_from_env_file() -> list[str]:
	"""从 .env 文件读取 AGENTROUTER_ACCOUNTS 名单。"""
	env_file = get_env_file_path()
	if not env_file.exists():
		return []
	for line in env_file.read_text(encoding='utf-8').splitlines():
		if not line.startswith('AGENTROUTER_ACCOUNTS='):
			continue
		raw = line.split('=', 1)[1].strip()
		try:
			data = json.loads(raw)
		except json.JSONDecodeError:
			return []
		if not isinstance(data, list):
			return []
		names = []
		for item in data:
			if isinstance(item, str):
				names.append(validate_profile_name(item))
		return names
	return []


def save_agentrouter_profile_names_to_env_file(names: list[str]) -> None:
	"""把 AGENTROUTER_ACCOUNTS 写回 .env 文件。"""
	env_file = get_env_file_path()
	env_file.parent.mkdir(parents=True, exist_ok=True)
	unique_names = sorted({validate_profile_name(name) for name in names})
	replacement = f'AGENTROUTER_ACCOUNTS={json.dumps(unique_names, ensure_ascii=False, separators=(",", ":"))}'

	lines = env_file.read_text(encoding='utf-8').splitlines() if env_file.exists() else []
	written = False
	for index, line in enumerate(lines):
		if line.startswith('AGENTROUTER_ACCOUNTS='):
			lines[index] = replacement
			written = True
			break
	if not written:
		lines.append(replacement)
	env_file.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def add_agentrouter_profile_name_to_env_file(profile_name: str) -> None:
	names = load_agentrouter_profile_names_from_env_file()
	profile_name = validate_profile_name(profile_name)
	if profile_name not in names:
		names.append(profile_name)
	save_agentrouter_profile_names_to_env_file(names)


def remove_agentrouter_profile_name_from_env_file(profile_name: str) -> None:
	profile_name = validate_profile_name(profile_name)
	names = [name for name in load_agentrouter_profile_names_from_env_file() if name != profile_name]
	save_agentrouter_profile_names_to_env_file(names)


def parse_cookies(cookies_data):
	"""解析 cookies 数据"""
	if isinstance(cookies_data, dict):
		return cookies_data

	if isinstance(cookies_data, str):
		cookies_dict = {}
		for cookie in cookies_data.split(';'):
			if '=' in cookie:
				key, value = cookie.strip().split('=', 1)
				cookies_dict[key] = value
		return cookies_dict
	return {}


async def get_waf_cookies_with_browser(
	account_name: str,
	login_url: str,
	required_cookies: list[str],
	*,
	use_proxy: bool = False,
):
	"""使用浏览器获取 WAF cookies"""
	print(f'[PROCESSING] {account_name}: Starting browser to get WAF cookies...')

	launch_kwargs: dict = {'headless': True}
	proxy = get_playwright_proxy(use_proxy=use_proxy)
	if proxy:
		launch_kwargs['proxy'] = proxy
	browser = await launch_async(**launch_kwargs)

	try:
		page = await browser.new_page()
		await prepare_browser_page(page)
		print(f'[PROCESSING] {account_name}: Access login page to get initial cookies...')

		await page.goto(login_url, wait_until='domcontentloaded')
		await wait_for_waf_ready(page)

		cookies = await page.context.cookies()

		waf_cookies = {}
		for cookie in cookies:
			cookie_name = cookie.get('name')
			cookie_value = cookie.get('value')
			if cookie_name in required_cookies and cookie_value is not None:
				waf_cookies[cookie_name] = cookie_value

		print(f'[INFO] {account_name}: Got {len(waf_cookies)} WAF cookies')

		missing_cookies = [c for c in required_cookies if c not in waf_cookies]

		if missing_cookies:
			print(f'[FAILED] {account_name}: Missing WAF cookies: {missing_cookies}')
			await browser.close()
			return None

		print(f'[SUCCESS] {account_name}: Successfully got all WAF cookies')
		await browser.close()
		return waf_cookies

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred while getting WAF cookies: {e}')
		await browser.close()
		return None


async def login_with_credentials(
	account_name: str,
	provider_config,
	provider_name: str,
	email: str,
	password: str,
) -> BrowserLoginResult | None:
	"""使用邮箱密码通过浏览器登录，返回 cookies 与拦截到的 api user id。"""
	print(f'[PROCESSING] {account_name}: Logging in with email/password...')

	login_url = f'{provider_config.domain}{provider_config.login_path}'
	settings = load_browser_login_settings(
		account_name,
		provider_name,
		persist_profile=provider_config.persist_profile,
	)
	timeout_ms = settings.wait_timeout_ms

	debug_print(
		f'[INFO] {account_name}: Browser profile={settings.profile_dir}, '
		f'persist={settings.persist_profile}, headless={settings.headless}, '
		f'humanize={settings.humanize}, timeout={timeout_ms}ms'
	)

	print(
		f'[INFO] {account_name}: Provider proxy={"enabled" if provider_config.use_proxy else "disabled"} '
		f'({provider_name})'
	)

	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy)
	except Exception as e:
		print(f'[FAILED] {account_name}: Browser launch failed: {e}')
		return None

	page = None
	try:
		page = await context.new_page()
		await prepare_browser_page(page)
		await navigate_login_page(
			page,
			login_url,
			timeout_ms,
			provider=provider_name,
			account_name=account_name,
		)

		if not await is_logged_in(page):
			if await has_session_cookie(page):
				print(f'[WARN] {account_name}: Stale session cookie on login page, forcing email login')
			await save_login_screenshot(page, provider_name, account_name, 'before-email-login')
			await login_with_email_form(
				page,
				email,
				password,
				timeout_ms,
				provider=provider_name,
				account_name=account_name,
			)
		else:
			print(f'[INFO] {account_name}: Browser profile already logged in')

		console_url = f'{provider_config.domain}/console'
		user_profile = await verify_browser_login(page, console_url, timeout_ms)
		if not user_profile:
			cookies = await context.cookies()
			cookie_names = [c.get('name') for c in cookies if c.get('name')]
			print(f'[FAILED] {account_name}: Login failed - /api/user/self not verified')
			debug_print(f'[INFO] {account_name}: Current URL: {page.url}')
			debug_print(f'[INFO] {account_name}: Got cookies: {cookie_names}')
			await save_login_screenshot(page, provider_name, account_name, 'not-authenticated')
			await context.close()
			return None

		cookies = await context.cookies()
		all_cookies = {
			cookie.get('name'): cookie.get('value') for cookie in cookies if cookie.get('name') and cookie.get('value')
		}
		api_user = str(user_profile['id']) if user_profile.get('id') is not None else None

		success_msg = f'[SUCCESS] {account_name}: Login successful, got {len(all_cookies)} cookies'
		if is_debug_enabled() and api_user:
			success_msg += f', api_user={api_user}'
		print(success_msg)
		await context.close()
		return BrowserLoginResult(cookies=all_cookies, api_user=api_user)

	except Exception as e:
		print(f'[FAILED] {account_name}: Error during login: {e}')
		if page is not None:
			await save_login_screenshot(page, provider_name, account_name, 'login-error')
		await context.close()
		return None


async def _github_required_action(page) -> str | None:
	if page.is_closed():
		return None
	url = urlparse(page.url)
	if (url.scheme, url.hostname) != ('https', 'github.com'):
		return None
	path = url.path.rstrip('/')
	if path.startswith(('/sessions/two-factor', '/sessions/verified-device')):
		return 'verification_required'
	try:
		title = (await page.title()).casefold().replace('-', ' ')
	except Exception:  # Page may navigate or close while reading its title.
		title = ''
	if 'two factor authentication' in title or 'two factor verification' in title:
		return 'verification_required'
	if path == '/login':
		return 'expired'
	return None


_PROFILE_ACTION_REASONS = {'verification_required': 'GitHub 授权需要双重验证', 'expired': '需要重新登录'}


def _profile_action_hint(status: str, profile_name: str) -> str | None:
	reason = _PROFILE_ACTION_REASONS.get(status)
	return f'{reason}，请运行 {CLI_COMMAND} add {quote(profile_name)}' if reason else None


def _capture_authorized_user(context, binding_page, provider_config, *, balances, balance_ready, interactive) -> asyncio.Future:
	"""Require a successful provider callback and an identity from the same provider."""
	future = asyncio.get_running_loop().create_future()
	origin = urlparse(provider_config.domain)
	callback = provider_config.github_auth_path.rstrip('/')
	user_info = provider_config.user_info_path.rstrip('/')
	stages = {'/api/oauth/state': '授权入口', callback: '授权回调', provider_config.login_path.rstrip('/'): '官网登录页', user_info: '账号信息'}
	callback_confirmed = False

	async def on_response(response):
		nonlocal callback_confirmed
		url = urlparse(response.url)
		path = url.path.rstrip('/')
		if (url.scheme, url.netloc) != (origin.scheme, origin.netloc):
			return
		if response.status == 429 and path in stages:
			seconds = retry_after_seconds(response.headers.get('retry-after'))
			limit = note_limit(provider_config.domain, seconds, stages[path])
			if path == user_info and future.done() and isinstance(future.result(), dict):
				balances.setdefault(str(future.result()['id']), {'success': False, 'error': str(limit), 'retryable': False, 'retry_after': seconds})
				balance_ready.set()
			if not future.done() and (path != user_info or callback_confirmed):
				if callback_confirmed:
					future.set_result(CheckinDeferred(f'官网已接受授权，身份尚未确认。{limit}'))
				else:
					future.set_result(limit)
			return
		if path not in (callback, user_info) or (path == user_info and not callback_confirmed):
			return
		if response.request.method != 'GET':
			return
		if path == user_info and future.done():
			if isinstance(identity := future.result(), dict):
				user = str(identity['id'])
				result = await read_wallet_response(response, user, provider_config)
				if user_info_has_balance(result) or (result.get('retryable') is False and user not in balances):
					balances[user] = result
					balance_ready.set()
			return
		try:
			payload = await response.json()
		except Exception:  # A redirect may precede the site's JSON receipt.
			return
		if not isinstance(payload, dict):
			return
		if response.status != 200 or payload.get('success') is not True:
			if path == callback and not future.done() and 'success' in payload:
				callback_confirmed = False
				if interactive:
					print('[SETUP] AgentRouter 尚未确认绑定。可在窗口内重试，或关闭绑定页取消。')
				else:
					future.set_result(CheckinDeferred('官网未确认本次 OAuth 授权。'))
			return
		if path == callback:
			callback_confirmed = True
		data = payload.get('data')
		user_id = data.get('id') if isinstance(data, dict) else None
		if not callback_confirmed or not str(user_id).isascii() or not str(user_id).isdecimal() or int(user_id) <= 0:
			return
		if path == user_info:
			balance = parse_live_balance(payload, str(user_id))
			if balance is not None:
				balances[str(user_id)] = balance
				balance_ready.set()
		if not future.done():
			future.set_result({'id': user_id})

	context.on('response', on_response)
	def cancel_wait(*_):
		if not future.done():
			future.set_result(None)

	# GitHub can open and close a popup while the original tab handles the reply.
	binding_pages = set()

	def watch_page(tab):
		binding_pages.add(tab)

		def on_close(*_):
			binding_pages.discard(tab)
			if not binding_pages:
				cancel_wait()

		tab.once('close', on_close)

	watch_page(binding_page)
	context.on('page', watch_page)
	context.once('close', cancel_wait)
	return future


async def _finish_interactive_binding(page, account_name, provider_config, timeout_ms, authorized_user, started):
	"""Let GitHub choose which steps to show; wait for the provider across all tabs."""
	print(f'[SETUP] {account_name}: 按页面提示完成登录或授权。如需双重验证，请在窗口内完成。')
	print('[SETUP] AgentRouter 确认后，窗口会自动关闭。')
	current = urlparse(page.url)
	login = urlparse(f'{provider_config.domain}{provider_config.login_path}')
	on_login = (
		current.scheme, current.netloc, current.path.rstrip('/')
	) == (login.scheme, login.netloc, login.path.rstrip('/'))
	entry_task = None
	try:
		if on_login and not started.is_set() and not authorized_user.done():
			entry_task = asyncio.create_task(click_github_login_entry(
				page, min(timeout_ms, 30_000), started=started, provider=provider_config.name, account_name=account_name
			))
			await asyncio.wait((entry_task, authorized_user), return_when=asyncio.FIRST_COMPLETED)
			if not authorized_user.done() and not started.is_set() and (entry_task.exception() or not entry_task.result()):
				print('[SETUP] 如仍在 AgentRouter 登录页，请在该窗口选择 GitHub 登录。')
		# There is no time limit on the user's password, consent or second factor.
		profile = await authorized_user
		if isinstance(profile, CheckinDeferred):
			raise profile
	finally:
		if entry_task is not None:
			entry_task.cancel()
			await asyncio.gather(entry_task, return_exceptions=True)
	if not profile:
		print(f'[FAILED] {account_name}: 授权未完成或窗口已关闭。')
	return profile


async def _finish_scheduled_binding(binding_tabs, page, account_name, provider_config, timeout_ms, authorized_user, started):
	"""Wait across the opener and popup for the site's authenticated OAuth receipt."""
	loop = asyncio.get_running_loop()
	deadline = loop.time() + timeout_ms / 1000
	click = asyncio.create_task(click_github_login_entry(
		page, min(timeout_ms, 30_000), started=started, provider=provider_config.name, account_name=account_name
	))
	confirmations = {}
	try:
		while not authorized_user.done():
			for tab in tuple(binding_tabs):
				if tab.is_closed():
					continue
				status = await _github_required_action(tab)
				if status:
					set_profile_status(provider_config.name, account_name, status, profile_root=get_profile_root())
					raise CheckinDeferred(_profile_action_hint(status, account_name))
				target = urlparse(tab.url)
				if (target.scheme, target.netloc, target.path) == ('https', 'github.com', '/login/oauth/authorize'):
					if tab not in confirmations:
						confirmations[tab] = asyncio.create_task(confirm_github_oauth(tab, min(timeout_ms, 10_000)))
			if click.done() and not click.result() and not confirmations:
				raise CheckinDeferred('官网登录页未出现 GitHub 授权入口。')
			remaining = deadline - loop.time()
			if remaining <= 0:
				# The callback may have been sent. Repeating OAuth here loses its outcome.
				raise CheckinDeferred('在等待时间内未收到官网授权回执，本次签到未确认。')
			await asyncio.wait((authorized_user,), timeout=min(0.35, remaining))
		profile = authorized_user.result()
		if isinstance(profile, CheckinDeferred):
			raise profile
		return profile
	finally:
		tasks = [click, *confirmations.values()]
		for task in tasks:
			task.cancel()
		await asyncio.gather(*tasks, return_exceptions=True)


async def _open_storage_document(page, origin):
	"""Access this provider's localStorage once without contacting the network or running its SPA."""
	url = origin.rstrip('/') + '/.checkin-local-storage'
	await page.route(url, lambda route: route.fulfill(status=200, content_type='text/html', body=''), times=1)
	await page.goto(url, wait_until='domcontentloaded', timeout=5_000)


@asynccontextmanager
async def fresh_provider_session(context, page, provider_config):
	"""Keep the previous dashboard usable if the fresh OAuth attempt fails."""
	origin = provider_config.domain
	previous = [cookie for cookie in await context.cookies(origin) if cookie['name'] == 'session']
	await _open_storage_document(page, origin)
	previous_user = await page.evaluate("() => localStorage.getItem('user')")
	try:
		await page.evaluate("() => localStorage.removeItem('user')")
		for cookie in previous:
			await context.clear_cookies(name='session', domain=cookie['domain'], path=cookie['path'])
		yield
	except BaseException:
		try:
			if previous:
				await context.add_cookies(previous)
			if previous_user is not None:
				restore_page = await context.new_page() if page.is_closed() else page
				await _open_storage_document(restore_page, origin)
				await restore_page.evaluate("user => localStorage.setItem('user', user)", previous_user)
		except Exception as exc:  # The user can close the interactive browser themselves.
			print(f'[WARN] 上次控制台会话无法完整恢复（{type(exc).__name__}）。')
		raise


async def perform_github_browser_login(
	account_name: str, provider_config, provider_name: str, settings, *, interactive: bool = False,
) -> BrowserLoginResult | None:
	timeout_ms = settings.wait_timeout_ms
	if limit := remaining_limit(provider_config.domain):
		raise limit
	try:
		context = await launch_login_context(settings, use_proxy=provider_config.use_proxy, require_sandbox=interactive)
	except Exception as exc:
		print(f'[FAILED] {account_name}: 浏览器启动失败（{type(exc).__name__}）')
		return None
	try:
		pages = context.pages
		page = pages[0] if len(pages) == 1 and pages[0].url == 'about:blank' else await context.new_page()
		async with fresh_provider_session(context, page, provider_config):
			await prepare_browser_page(page)
			balances = {}
			balance_ready = asyncio.Event()
			identity = _capture_authorized_user(
				context, page, provider_config, balances=balances, balance_ready=balance_ready, interactive=interactive
			)
			login_url = provider_config.domain + provider_config.login_path
			started, binding_tabs = await watch_github_login_start(page, login_url)
			await page.goto(login_url, wait_until='domcontentloaded', timeout=min(timeout_ms, 60_000))
			if interactive:
				profile = await _finish_interactive_binding(page, account_name, provider_config, timeout_ms, identity, started)
			else:
				profile = await _finish_scheduled_binding(binding_tabs, page, settings.browser_profile or account_name,
					provider_config, timeout_ms, identity, started)
			if not profile:
				raise CheckinDeferred('账号窗口已关闭，官网授权尚未确认。')
			user = str(profile['id'])
			if not interactive:
				marker = read_profile_marker(provider_name, settings.browser_profile or account_name, profile_root=get_profile_root())
				previous_id = marker.get('api_user') or (load_last_session(account_name) or {}).get('api_user')
				if previous_id and str(previous_id) != user:
					raise CheckinDeferred(f'官网返回了不同的账号，请运行 {CLI_COMMAND} add {settings.browser_profile or account_name}')
			if not await wait_for_session_cookie(page, min(timeout_ms, 8_000), cookie_url=provider_config.domain):
				raise CheckinDeferred('官网已确认身份，但未建立登录会话。')
			# Let the app finish its redirect and persist the authenticated dashboard identity.
			# Only the dashboard response, never the callback's placeholder quota, supplies a balance.
			if user not in balances:
				try:
					await asyncio.wait_for(balance_ready.wait(), min(0.5, timeout_ms / 1000))
				except TimeoutError:
					pass
			balance = balances.get(user)
			if balance is None and not interactive and provider_name == DEFAULT_PROFILE_PROVIDER:
				# The landing page need not request a balance. The wallet does, using this same signed-in session.
				balance = await read_wallet_in_context(context, provider_config, user)
				# A delayed dashboard response can arrive while the wallet is opening.
				if user_info_has_balance(balances.get(user)):
					balance = balances[user]
			live_balance = balance if user_info_has_balance(balance) else None
			cookies = {} if interactive else {
				c['name']: c['value'] for c in await context.cookies(provider_config.domain) if c['name'] == 'session'
			}
			print(f'[SUCCESS] {account_name}: AgentRouter 已确认本次 OAuth 身份')
			return BrowserLoginResult(cookies=cookies, api_user=user, user_profile=profile, live_balance=live_balance,
				balance_error=balance if balance and not live_balance and balance.get('retryable') is False else None)
	except CheckinDeferred as exc:
		if not interactive:
			raise
		print(f'[FAILED] {account_name}: {exc}')
		return None
	except Exception as exc:
		print(f'[FAILED] {account_name}: GitHub OAuth interrupted ({type(exc).__name__})')
		return None
	finally:
		await context.close()


async def login_with_github_browser(
	account: AccountConfig,
	account_name: str,
	provider_config,
	provider_name: str,
) -> BrowserLoginResult | None:
	"""使用已保存的本地浏览器 profile 走 GitHub OAuth 登录。"""
	print(f'[PROCESSING] {account_name}: Logging in with saved GitHub browser profile...')
	profile_name = account.browser_profile or account_name
	settings = load_browser_login_settings(
		account_name,
		provider_name,
		persist_profile=True,
		browser_profile=profile_name,
	)
	if not settings.profile_dir.exists():
		print(f'[FAILED] {account_name}: Browser profile "{profile_name}" not found')
		print(f'[HINT] Run: {CLI_COMMAND} add {profile_name}')
		return None
	if not is_profile_dir_verified(settings.profile_dir):
		print(f'[FAILED] {account_name}: Browser profile "{profile_name}" has not been verified')
		print(f'[HINT] Run: {CLI_COMMAND} add {profile_name}')
		return None

	result = await perform_github_browser_login(account_name, provider_config, provider_name, settings)
	if not result:
		return None
	if not result.api_user:
		return None
	mark_profile_dir_valid(settings.profile_dir, api_user=result.api_user)
	return result


async def setup_github_browser_profile(
	profile_name: str,
	provider_config,
	provider_name: str,
) -> BrowserLoginResult | None:
	"""在可见的账号窗口中完成 GitHub 到 AgentRouter 的授权。"""
	profile_name = validate_profile_name(profile_name)
	settings = load_browser_login_settings(
		profile_name,
		provider_name,
		persist_profile=True,
		browser_profile=profile_name,
	)
	return await perform_github_browser_login(
		profile_name,
		provider_config,
		provider_name,
		replace(settings, headless=False),
		interactive=True,
	)


def _configured_profile_names(provider_name: str) -> set[str]:
	if provider_name == DEFAULT_PROFILE_PROVIDER:
		return set(load_agentrouter_profile_names_from_env_file())
	return set()


def run_profile_list(provider_name: str = DEFAULT_PROFILE_PROVIDER) -> int:
	"""列出已配置和已保存的浏览器 profile。"""
	profile_root = get_profile_root()
	configured = _configured_profile_names(provider_name)
	saved = set(list_profile_names(provider_name, profile_root=profile_root))
	all_names = sorted(configured | saved)

	title = 'AgentRouter' if provider_name == DEFAULT_PROFILE_PROVIDER else provider_name
	print(f'{title} · 本地账号 {len(all_names)} 个')
	if not all_names:
		print(f'添加账号：{CLI_COMMAND} add <名称>')
		return 0

	commands = []
	for name in all_names:
		profile_status = get_profile_status(provider_name, name, profile_root=profile_root)
		if profile_status == 'valid':
			status = '✅'
		elif profile_status == 'expired':
			status = '❌'
		elif name in saved:
			status = '⚠️'
		else:
			status = '❌'
		source = ['已配置' if name in configured else '未配置', '已保存' if name in saved else '未保存']
		if profile_status != 'missing':
			labels = {'valid': '最近验证有效', 'expired': '登录已过期', 'verification_required': '待完成 GitHub 验证'}
			source.append(labels.get(profile_status, '尚未验证'))
		print(f'{status} {name}  {" · ".join(source)}')
		if profile_status in _PROFILE_ACTION_REASONS:
			commands.append(f'{CLI_COMMAND} add {quote(name)}')
	if commands:
		print('\n按账号运行\n' + '\n'.join(commands))
	return 0


def run_profile_delete(provider_name: str, profile_name: str) -> int:
	"""删除指定浏览器 profile。"""
	try:
		profile_name = validate_profile_name(profile_name)
	except ValueError as exc:
		print(f'[FAILED] {exc}')
		return 2

	marker = read_profile_marker(provider_name, profile_name, profile_root=get_profile_root())
	provider = AppConfig.load_from_env().get_provider(provider_name)
	user = marker.get('api_user') or (load_last_session(profile_name) or {}).get('api_user')
	deleted = delete_profile(provider_name, profile_name, profile_root=get_profile_root())
	if provider and user:
		balance_history.forget(provider.domain, user)
	if provider_name == DEFAULT_PROFILE_PROVIDER:
		remove_agentrouter_profile_name_from_env_file(profile_name)
		delete_last_session(profile_name)
	if deleted:
		print(f'✅ {profile_name}  已删除本地账号资料')
	else:
		print(f'{profile_name}  本地没有已保存的账号资料')
	return 0


async def run_profile_add(provider_name: str, profile_name: str) -> int:
	"""添加账号或使用已有 profile 完成 AgentRouter 授权。"""
	try:
		profile_name = validate_profile_name(profile_name)
	except ValueError as exc:
		print(f'[FAILED] {exc}')
		return 2

	app_config = AppConfig.load_from_env()
	provider_config = app_config.get_provider(provider_name)
	if not provider_config:
		print(f'[FAILED] Provider "{provider_name}" not found in configuration')
		return 1

	result = await setup_github_browser_profile(profile_name, provider_config, provider_name)
	if not result or not result.api_user:
		print(f'[FAILED] {profile_name} 的 AgentRouter 授权尚未确认。')
		return 1
	marker = {
		'provider': provider_name,
		'profile': profile_name,
		'api_user': result.api_user,
		'status': 'valid',
		'verified_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
	}
	mark_profile_verified(
		provider_name,
		profile_name,
		json.dumps(marker, ensure_ascii=False, separators=(',', ':')),
		profile_root=get_profile_root(),
	)
	if result.live_balance:
		balance_history.remember(provider_config.domain, result.api_user, result.live_balance)
	if provider_name == DEFAULT_PROFILE_PROVIDER:
		add_agentrouter_profile_name_to_env_file(profile_name)
	print(f'✅ {profile_name}  AgentRouter 授权已确认，账号已保存')
	return 0


def print_usage() -> None:
	print('AgentRouter 命令')
	print(f'  {CLI_COMMAND} [--no-notify]           执行每日签到')
	print(f'  {CLI_COMMAND} balance [名称]         查询账号余额')
	print(f'  {CLI_COMMAND} add <名称>             添加账号或重新授权')
	print(f'  {CLI_COMMAND} list                   查看本地账号')
	print(f'  {CLI_COMMAND} delete <名称>          删除本地账号资料')


def balance_document_error(text: str) -> dict:
	page = text[:32768].lower()
	if any(tag in page for tag in ('acw_sc__v2', 'challenge-platform', 'cf-chl-', 'aliyuncaptcha', 'human verification')):
		return {'success': False, 'error': '官网余额接口要求网页验证，实时余额暂不可用', 'retryable': False, 'verification_required': True}
	return {'success': False, 'error': '余额接口返回网页', 'use_dashboard': True}


def describe_balance_issue(result: dict, account: AccountConfig, name: str) -> dict:
	if result.get('verification_required'):
		return {'balance_hint': '官网钱包需要网页验证，流水未能核实余额'}
	if result.get('login_required'):
		fields = {'balance_hint': '钱包需要重新登录'}
		if account.uses_github_browser():
			fields['action_command'] = f'{CLI_COMMAND} add {quote(account.browser_profile or name)}'
		return fields
	return {'balance_hint': result.get('error') or '实时余额未取得'}


def get_user_info(client, headers, user_info_url: str, api_user: str | None = None):
	"""Read the authenticated account's current balance directly from its provider."""
	try:
		response = client.get(user_info_url, headers=headers, timeout=12)
		if response.status_code == 429:
			seconds = retry_after_seconds(response.headers.get('retry-after'))
			return {'success': False, 'error': f'余额接口 HTTP 429，请至少等待 {seconds} 秒', 'retry_after': seconds, 'retryable': False}
		if response.status_code == 403:
			block = balance_document_error(response.text)
			if block.get('verification_required'):
				return block
		if response.status_code != 200:
			return {
				'success': False, 'error': f'余额接口 HTTP {response.status_code}',
				'use_dashboard': response.status_code in (401, 403),
				'retryable': response.status_code >= 500,
			}
		try:
			payload = response.json()
		except ValueError:
			return balance_document_error(response.text)
		if not isinstance(payload, dict) or payload.get('success') is not True:
			return {'success': False, 'error': '余额接口未确认当前会话', 'use_dashboard': True}
		balance = parse_live_balance(payload, api_user)
		if balance is None:
			return {'success': False, 'error': '余额字段无效或返回的账号不匹配', 'retryable': False}
		return balance
	except httpx.HTTPError as exc:
		return {'success': False, 'error': f'余额接口连接失败（{type(exc).__name__}）', 'use_dashboard': True, 'retryable': True}


def parse_live_balance(payload: object, api_user: str | None) -> dict | None:
	"""Normalize only an official response for the expected identity."""
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return None
	profile = payload.get('data')
	if not isinstance(profile, dict) or not api_user or str(profile.get('id')) != str(api_user):
		return None
	if any(isinstance(profile.get(field), bool) for field in ('quota', 'used_quota')):
		return None
	try:
		quota = float(profile['quota']) / 500_000
		used_quota = float(profile['used_quota']) / 500_000
	except (KeyError, TypeError, ValueError, OverflowError):
		return None
	if not all(math.isfinite(value) and value >= 0 for value in (quota, used_quota)):
		return None
	return {
		'success': True, 'quota': quota, 'used_quota': used_quota, '_live_balance': True,
		'_account_id': str(api_user), '_wallet_exact': True, '_wallet_at': datetime.now().astimezone(),
		'display': f'余额 ${quota:.2f} · 已用 ${used_quota:.2f}',
	}


async def read_wallet_response(response, api_user, provider_config):
	if response.status == 429:
		seconds = retry_after_seconds(response.headers.get('retry-after'))
		limit = note_limit(provider_config.domain, seconds, '钱包')
		return {'success': False, 'error': str(limit), 'retryable': False, 'retry_after': seconds}
	if response.status != 200:
		if response.status == 403:
			try:
				block = balance_document_error(await response.text())
				if block.get('verification_required'):
					return block
			except Exception:
				pass
		return {'success': False, 'error': f'钱包余额未确认（HTTP {response.status}）',
			'login_required': response.status == 401, 'retryable': response.status >= 500}
	try:
		payload = await response.json()
	except Exception:
		try:
			return {**balance_document_error(await response.text()), 'retryable': False}
		except Exception:
			return {'success': False, 'error': '钱包余额响应无法读取'}
	return parse_live_balance(payload, api_user) or {
		'success': False, 'error': '钱包未返回与绑定账号匹配的余额', 'retryable': False}


async def read_wallet_in_context(context, provider_config, api_user):
	"""Open the account's read-only wallet and listen to the request the site makes itself."""
	page = None
	finished = asyncio.get_running_loop().create_future()
	user_url = provider_config.domain + provider_config.user_info_path
	login_url = urlparse(provider_config.domain + provider_config.login_path)

	def closed(*_):
		if not finished.done():
			finished.set_result({'success': False, 'error': '钱包窗口已关闭，未取得实时余额', 'retryable': False})

	def navigated(frame):
		target = urlparse(frame.url)
		if frame == page.main_frame and (target.scheme, target.netloc, target.path.rstrip('/')) == (
			login_url.scheme, login_url.netloc, login_url.path.rstrip('/')
		) and not finished.done():
			finished.set_result({'success': False, 'error': '控制台已返回登录页，当前会话无法读取余额',
				'login_required': True, 'retryable': False})

	async def received(response):
		if not finished.done() and is_user_info_response(response, user_url):
			result = await read_wallet_response(response, api_user, provider_config)
			if not finished.done():
				finished.set_result(result)

	try:
		page = await context.new_page()
		page.on('response', received)
		page.on('framenavigated', navigated)
		page.once('close', closed)
		path = '/console/topup' if provider_config.name == DEFAULT_PROFILE_PROVIDER else '/console'
		navigation = await page.goto(provider_config.domain + path, wait_until='domcontentloaded', timeout=12_000)
		if navigation is not None and navigation.status >= 400:
			return await read_wallet_response(navigation, api_user, provider_config)
		return await asyncio.wait_for(finished, timeout=8)
	except TimeoutError:
		return {'success': False, 'error': '钱包在等待时间内未返回实时余额', 'retryable': True}
	except Exception as exc:
		return {'success': False, 'error': f'控制台余额未返回（{type(exc).__name__}）'}
	finally:
		finished.cancel()
		if page is not None and not page.is_closed():
			try:
				await page.close()
			except Exception:
				pass  # The owning browser context may already have closed.


async def read_saved_dashboard_balance(account_name, provider_config, profile_name, api_user):
	settings = load_browser_login_settings(
		account_name, provider_config.name, persist_profile=True, browser_profile=profile_name
	)
	if not settings.profile_dir.is_dir():
		return {'success': False, 'error': '未找到已保存的账号窗口', 'retryable': False}
	context = None
	try:
		context = await launch_login_context(replace(settings, headless=True, humanize=False), use_proxy=provider_config.use_proxy)
		result = await read_wallet_in_context(context, provider_config, api_user)
		if user_info_has_balance(result):
			debug_print(f'[INFO] {account_name}: 已从该账号的钱包核实余额')
		return result
	except Exception as exc:
		return {'success': False, 'error': f'控制台余额未返回（{type(exc).__name__}）'}
	finally:
		if context is not None:
			await context.close()


async def _read_session_wallet(account, account_name, provider_config, cookies, api_user):
	if limit := remaining_limit(provider_config.domain):
		return {'success': False, 'error': str(limit), 'retryable': False, 'retry_after': limit.pause.seconds_left}
	if not api_user:
		return {'success': False, 'error': '缺少账号身份，无法核实余额', 'retryable': False}
	profile = account.browser_profile or account_name
	wallet_login_problem = None
	has_wallet = (provider_config.name == DEFAULT_PROFILE_PROVIDER and account.uses_github_browser()
		and is_profile_dir_verified(get_profile_root() / provider_config.name / profile))
	if has_wallet:
		result = await read_saved_dashboard_balance(account_name, provider_config, profile, api_user)
		if user_info_has_balance(result):
			return result
		if not cookies or (result.get('retryable') is False and not result.get('login_required')):
			return result
		wallet_login_problem = result if result.get('login_required') else None
	if cookies:
		result = await asyncio.to_thread(
			run_user_info_request, cookies, account, account_name, provider_config,
			api_user_override=api_user, use_proxy=provider_config.use_proxy,
		)
		if result and result.get('retry_after'):
			result['error'] = str(note_limit(provider_config.domain, result['retry_after'], '钱包'))
		if wallet_login_problem and result and result.get('use_dashboard') and result.get('retryable') is not True:
			return wallet_login_problem
		if has_wallet or not result or not result.get('use_dashboard') or not account.uses_github_browser():
			return result
		print(f'[INFO] {account_name}: {result["error"]}，读取已绑定账号的控制台')
	result = await read_saved_dashboard_balance(account_name, provider_config, profile, api_user)
	return result


def _read_account_ledger(account, account_name, provider, cookies, user, wallet, *, anchor, include_receipts, receipts_since=None):
	try:
		with httpx.Client(**make_http_client_kwargs(account_name, use_proxy=provider.use_proxy)) as client:
			client.cookies.update(cookies)
			return account_ledger.read_account_ledger(client, provider.domain, make_request_headers(provider, account, user),
				user, wallet, anchor, include_receipts=include_receipts, receipts_since=receipts_since)
	except (ValueError, httpx.HTTPError):
		return wallet


async def query_session_user_info(
	account, account_name, provider_config, cookies, api_user, *, wallet=None, include_receipts=False, before_checkin=False,
	receipts_since=None,
):
	"""Shared reader for standalone balances and both sides of an OAuth check-in."""
	domain = provider_config.domain
	ledger_available = provider_config.name == DEFAULT_PROFILE_PROVIDER and bool(cookies) and str(api_user).isdecimal()

	async def read_ledger(reading, anchor):
		result = await asyncio.to_thread(
			_read_account_ledger, account, account_name, provider_config, cookies, api_user, reading,
			anchor=anchor, include_receipts=include_receipts, receipts_since=receipts_since,
		)
		if result.get('retry_after'):
			result['error'] = str(note_limit(domain, result['retry_after'], '账户流水'))
		return result

	# Before check-in, the same activity that identifies new rewards can also verify the opening balance.
	activity = None
	if before_checkin and wallet is None and ledger_available and not remaining_limit(domain):
		anchor = balance_history.last_reading(domain, api_user)
		if anchor and anchor['exact'] and datetime.fromisoformat(anchor['observed_at']).timestamp() <= time.time():
			activity = await read_ledger({}, anchor)
			if user_info_has_balance(activity) or activity.get('retry_after'):
				return activity

	if wallet is None:
		wallet = await _read_session_wallet(account, account_name, provider_config, cookies, api_user)
	if not wallet:
		return wallet
	if wallet.get('_live_balance'):
		balance_history.remember(domain, api_user, wallet)
	if (ledger_available and not remaining_limit(domain) and (wallet.get('verification_required')
		or wallet.get('retryable') is True or (include_receipts and wallet.get('_live_balance')))):
		if activity is not None:
			# The first read could not reconcile a balance, but may contain verified reward receipts.
			return {**wallet, **activity}
		return await read_ledger(wallet, balance_history.last_reading(domain, api_user))
	return wallet


def make_request_headers(provider_config, account: AccountConfig, api_user_override: str | None = None) -> dict:
	headers = {
		'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36',
		'Accept': 'application/json, text/plain, */*',
		'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
		'Referer': provider_config.domain,
		'Origin': provider_config.domain,
		'Connection': 'keep-alive',
		'Sec-Fetch-Dest': 'empty',
		'Sec-Fetch-Mode': 'cors',
		'Sec-Fetch-Site': 'same-origin',
	}

	api_user = api_user_override or account.api_user
	if api_user:
		headers[provider_config.api_user_key] = api_user
	return headers


def make_http_client_kwargs(account_name: str, *, use_proxy: bool) -> dict:
	client_kwargs: dict = {'http2': True, 'timeout': 30.0}
	proxy_url = get_proxy_server(use_proxy=use_proxy)
	if proxy_url:
		client_kwargs['proxy'] = proxy_url
		debug_print(f'[INFO] {account_name}: HTTP client proxy enabled')
	elif use_proxy:
		print(f'[WARN] {account_name}: Provider requires proxy but CHECKIN_PROXY_URL is not set')
	return client_kwargs


def run_user_info_request(
	cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	use_proxy: bool = False,
) -> dict | None:
	"""用给定登录态读取用户信息。"""
	try:
		with httpx.Client(**make_http_client_kwargs(account_name, use_proxy=use_proxy)) as client:
			client.cookies.update(cookies)
			headers = make_request_headers(provider_config, account, api_user_override)
			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			return get_user_info(client, headers, user_info_url, api_user_override or account.api_user)
	except (ValueError, httpx.HTTPError) as exc:
		return {'success': False, 'error': f'余额连接失败（{type(exc).__name__}）'}


async def prepare_cookies(account_name: str, provider_config, user_cookies: dict) -> dict | None:
	"""准备请求所需的 cookies（可能包含 WAF cookies）"""
	waf_cookies = {}

	if provider_config.needs_waf_cookies():
		login_url = f'{provider_config.domain}{provider_config.login_path}'
		waf_cookies = await get_waf_cookies_with_browser(
			account_name,
			login_url,
			provider_config.waf_cookie_names,
			use_proxy=provider_config.use_proxy,
		)
		if not waf_cookies:
			print(f'[FAILED] {account_name}: Unable to get WAF cookies')
			return None
	else:
		print(f'[INFO] {account_name}: Bypass WAF not required, using user cookies directly')

	return {**waf_cookies, **user_cookies}


def execute_check_in(client, account_name: str, provider_config, headers: dict):
	"""执行签到请求"""
	print(f'[NETWORK] {account_name}: Executing check-in')

	checkin_headers = headers.copy()
	checkin_headers.update({'Content-Type': 'application/json', 'X-Requested-With': 'XMLHttpRequest'})

	sign_in_url = f'{provider_config.domain}{provider_config.sign_in_path}'
	response = client.post(sign_in_url, headers=checkin_headers, timeout=30)

	print(f'[RESPONSE] {account_name}: Response status code {response.status_code}')

	if response.status_code == 200:
		try:
			result = response.json()
			if result.get('ret') == 1 or result.get('code') == 0 or result.get('success'):
				print(f'[SUCCESS] {account_name}: Check-in successful!')
				return True
			else:
				error_msg = result.get('msg', result.get('message', 'Unknown error'))
				already_checked_keywords = ['已经签到', '已签到', '重复签到', 'already checked', 'already signed']
				if any(keyword in error_msg.lower() for keyword in already_checked_keywords):
					print(f'[SUCCESS] {account_name}: Already checked in today')
					return True
				print(f'[FAILED] {account_name}: Check-in failed - {error_msg}')
				return False
		except (ValueError, AttributeError):
			print(f'[FAILED] {account_name}: Check-in response did not confirm success')
			return False
	else:
		print(f'[FAILED] {account_name}: Check-in failed - HTTP {response.status_code}')
		return False


def should_send_notification(*, need_notify: bool, balance_changed: bool) -> bool:
	"""判断是否需要发送通知。"""
	always_notify = os.getenv('ALWAYS_NOTIFY', '').strip().lower() in {'1', 'true', 'yes', 'on'}
	return always_notify or need_notify or balance_changed


def load_all_accounts() -> list[AccountConfig] | None:
	"""加载所有账号配置，包含通用账号和 AgentRouter profile 账号。"""
	accounts: list[AccountConfig] = []
	if os.getenv('ANYROUTER_ACCOUNTS', '').strip():
		loaded_accounts = load_accounts_config()
		if loaded_accounts is None:
			return None
		accounts.extend(loaded_accounts)
	accounts.extend(load_agentrouter_profile_accounts())
	return accounts


def get_checkin_concurrency() -> int:
	try:
		return max(int(os.getenv('CHECKIN_CONCURRENCY', '3')), 1)
	except ValueError:
		return 3


def get_oauth_concurrency() -> int:
	try:
		return max(int(os.getenv('CHECKIN_OAUTH_CONCURRENCY', '2')), 1)
	except ValueError:
		return 2


async def query_previous_session_balance(
	account: AccountConfig,
	account_index: int,
	app_config: AppConfig,
	*,
	max_attempts: int = 3,
) -> dict | None:
	"""用上一次成功保存的 session 查询签到前余额，失败时独立重试。"""
	account_name = account.get_display_name(account_index)
	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		return None

	_set_account_step(1, '查询签到前余额')
	previous_session = load_last_session(account_name) or {}
	marker = read_profile_marker(account.provider, account.browser_profile or account_name, profile_root=get_profile_root())
	expected_user = marker.get('api_user') or previous_session.get('api_user')
	if not expected_user:
		print(f'[INFO] {account_name}: No verified identity available for a previous balance')
		return None
	if str(expected_user) != str(previous_session.get('api_user')):
		previous_session = {}  # The name may have been rebound to another account.

	async def run_attempts() -> dict | None:
		print(f'[INFO] {account_name}: Reading balance with previous AgentRouter session')
		max_attempt_count = max(max_attempts, 1)
		for attempt in range(1, max_attempt_count + 1):
			_set_account_step(1, f'查询签到前余额 {attempt}/{max_attempt_count}')
			user_info_before = await query_session_user_info(
				account, account_name, provider_config, previous_session.get('cookies'), str(expected_user),
				include_receipts=True, before_checkin=True,
			)
			if user_info_before:
				if user_info_has_balance(user_info_before):
					print(user_info_before.get('display', f'余额 ${user_info_before["quota"]:.2f}'))
					return user_info_before
				error = user_info_before.get('error', '无有效余额')
				print(
					f'[WARN] {account_name}: Previous session balance query failed '
					f'({attempt}/{max_attempt_count}): {error}'
				)
				if user_info_before.get('retryable') is False:
					return user_info_before if '_checkin_credits' in user_info_before or user_info_before.get('retry_after') else None
			else:
				print(
					f'[WARN] {account_name}: No balance returned for previous session '
					f'({attempt}/{max_attempt_count})'
				)

			if attempt < max_attempt_count:
				print(f'[RETRY] {account_name}: retrying previous-session balance query')
				await asyncio.sleep(1)

		print(f'[WARN] {account_name}: Previous-session balance unavailable; check-in increment will be omitted')
		return None

	gate = _balance_query_gate.get()
	if gate is None:
		return await run_attempts()
	_set_account_step(1, '等待查询签到前余额')
	async with gate.hold(post_login=False):
		return await run_attempts()


def _cooldown_status(account_name, step):
	def report(source, seconds):
		message = f'{source}限流，等待 {seconds} 秒'
		_set_account_step(step, message)
		print(f'[WAIT] {account_name}: {message}')
	return report


def user_info_has_balance(user_info: dict | None) -> bool:
	if not user_info or not user_info.get('success'):
		return False
	try:
		quota = float(user_info['quota'])
		used_quota = float(user_info['used_quota'])
	except (KeyError, TypeError, ValueError):
		return False
	return all(math.isfinite(value) and value >= 0 for value in (quota, used_quota)) and (
		quota != 0 or used_quota != 0 or user_info.get('_live_balance') is True or user_info.get('_ledger_balance') is True
	)


def _balance_limited(reading) -> bool:
	return bool(reading and reading.get('retry_after') and not user_info_has_balance(reading))


async def _retry_limited_balance(first, domain, read_again, on_wait):
	async def read():
		reading = await read_again()
		if _balance_limited(reading):
			raise remaining_limit(domain) or note_limit(domain, reading['retry_after'], '余额')
		return reading

	try:
		return await after_cooldown(domain, read, on_wait)
	except ProviderRateLimited as exc:
		return {**first, 'error': str(exc), 'retry_after': exc.pause.seconds_left}


async def query_post_login_balance(
	account: AccountConfig,
	account_name: str,
	provider_config,
	login_result: BrowserLoginResult,
	*,
	max_attempts: int = 3,
) -> dict | None:
	"""OAuth 释放并发槽位后，用新 session 独立重试签到后余额。"""
	wallet = login_result.live_balance or login_result.balance_error
	if provider_config is None:
		return wallet
	if wallet is not None:
		return await query_session_user_info(account, account_name, provider_config, login_result.cookies,
			login_result.api_user, wallet=wallet, include_receipts=True)
	session_cookie = login_result.cookies.get('session')
	if not session_cookie:
		print(f'[WARN] {account_name}: Check-in succeeded but new session cookie is unavailable')
		return None

	async def run_attempts() -> dict | None:
		max_attempt_count = max(max_attempts, 1)
		last_problem = None
		for attempt in range(1, max_attempt_count + 1):
			_set_account_step(3, f'查询签到后余额 {attempt}/{max_attempt_count}')
			user_info = await query_session_user_info(
				account, account_name, provider_config, {'session': session_cookie}, login_result.api_user, include_receipts=True
			)
			if user_info:
				if user_info_has_balance(user_info):
					if not user_info.get('display'):
						user_info = {
							**user_info,
							'display': (
								f':money: Current balance: ${user_info["quota"]}, '
								f'Used: ${user_info["used_quota"]}'
							),
						}
					return user_info
				if '_checkin_credits' in user_info:
					last_problem = user_info
				error = user_info.get('error', 'zero balance placeholder') if user_info else 'No response'
				print(
					f'[WARN] {account_name}: Post-login balance query failed '
					f'({attempt}/{max_attempt_count}): {error}'
				)
				if user_info.get('retryable') is False:
					last_problem = user_info
					break
			else:
				print(
					f'[WARN] {account_name}: No balance returned after login '
					f'({attempt}/{max_attempt_count})'
				)
			if attempt < max_attempt_count:
				await asyncio.sleep(1)
		print(f'[WARN] {account_name}: Check-in succeeded but post-login balance is unavailable')
		return last_problem

	gate = _balance_query_gate.get()
	if gate is None:
		return await run_attempts()
	_set_account_step(3, '等待查询签到后余额')
	async with gate.hold(post_login=True):
		return await run_attempts()


async def settle_checkin_reward(account, name, provider, login, before, after, started):
	"""Use this login's activity. Recheck delayed postings once without submitting another check-in."""
	if not after or not login.api_user or ('_checkin_credits' not in after and not after.get('_live_balance')):
		return after
	if after.get('_account_id') != login.api_user:
		return {'success': False, 'error': '钱包返回的账号与本次登录不符', 'retryable': False}
	def wallet_still_pending(reading, credit):
		return (credit is not None and credit > 0 and reading.get('_live_balance')
			and reading.get('_last_adjustment', started) < started and account_ledger.wallet_change(before, reading) == 0)

	amount = account_ledger.checkin_credit(before, after, started)
	fallback = after
	if amount is not None:
		# A separate wallet response can arrive before the credit is posted.
		if not wallet_still_pending(after, amount):
			return {**after, '_run_credit': amount}
		fallback = {'success': False, 'error': '奖励已到账，钱包余额待更新', '_run_credit': amount}
	if ((before or {}).get('_account_id') not in (None, login.api_user) or not login.cookies.get('session')
		or after.get('retry_after') or remaining_limit(provider.domain)):
		return fallback

	await asyncio.sleep(1)
	gate = _balance_query_gate.get()
	async with gate.hold(post_login=True) if gate is not None else nullcontext():
		if remaining_limit(provider.domain):
			return fallback
		try:
			refreshed = await query_session_user_info(account, name, provider, login.cookies, login.api_user,
				include_receipts=True, receipts_since=started)
		except (httpx.HTTPError, OSError):
			return fallback
	if not refreshed or refreshed.get('_account_id') != login.api_user:
		return fallback
	confirmed = account_ledger.checkin_credit(before, refreshed, started, confirm_unchanged=True)
	if amount is not None and (confirmed is None or confirmed == 0):
		confirmed = amount
	if wallet_still_pending(refreshed, confirmed):
		return {'success': False, 'error': '奖励已到账，钱包余额待更新', '_run_credit': confirmed}
	# If a new credit arrived after the first wallet reading, that reading is no longer current.
	if user_info_has_balance(refreshed) or confirmed is not None:
		return {**refreshed, '_run_credit': confirmed}
	return refreshed if not user_info_has_balance(after) else fallback


async def check_in_account(
	account: AccountConfig,
	account_index: int,
	app_config: AppConfig,
	*,
	user_info_before: dict | None = None,
	query_previous_balance: bool = True,
):
	"""为单个账号执行签到操作"""
	account_name = account.get_display_name(account_index)
	print(f'\n[PROCESSING] Starting to process {account_name}')

	provider_config = app_config.get_provider(account.provider)
	if not provider_config:
		print(f'[FAILED] {account_name}: Provider "{account.provider}" not found in configuration')
		return False, None, None

	print(f'[INFO] {account_name}: Using provider "{account.provider}" ({provider_config.domain})')

	# 邮箱密码优先
	all_cookies = None
	resolved_api_user: str | None = None
	auth_method = None
	if account.uses_github_browser():
		if query_previous_balance:
			user_info_before = await query_previous_session_balance(account, account_index, app_config)

		oauth_gate = _oauth_gate.get()
		async def login():
			if oauth_gate is not None:
				_set_account_step(2, '等待 GitHub 登录')
			async with oauth_gate if oauth_gate is not None else nullcontext():
				if limit := remaining_limit(provider_config.domain):
					raise limit
				started = int(time.time())
				_set_account_step(2, 'GitHub OAuth 登录')
				result = await login_with_github_browser(account, account_name, provider_config, account.provider)
				return started, result

		started, login_result = await after_cooldown(provider_config.domain, login, _cooldown_status(account_name, 2))
		if login_result:
			all_cookies = login_result.cookies
			resolved_api_user = login_result.api_user
			auth_method = 'github browser'
			_set_account_step(3, '查询签到后余额')
			user_info_after = await query_post_login_balance(
				account,
				account_name,
				provider_config,
				login_result,
			)
			if _balance_limited(user_info_after):
				# OAuth already succeeded. Only retry the balance using that authenticated session.
				async def read_balance():
					return await query_session_user_info(account, account_name, provider_config,
						login_result.cookies, resolved_api_user, include_receipts=True)

				user_info_after = await _retry_limited_balance(user_info_after, provider_config.domain,
					read_balance, _cooldown_status(account_name, 3))
			if provider_config.name == DEFAULT_PROFILE_PROVIDER:
				user_info_after = await settle_checkin_reward(
					account, account_name, provider_config, login_result, user_info_before, user_info_after, started,
				)
			if user_info_after and user_info_after.get('success'):
				print(user_info_after.get('display', f'余额 ${user_info_after["quota"]:.2f}'))
			print(f'[INFO] {account_name}: Check-in completed automatically (triggered by GitHub OAuth login)')
			_set_account_step(4, '保存状态')
			if resolved_api_user:
				save_last_session(account_name, all_cookies, resolved_api_user)
			return True, user_info_before, user_info_after
		else:
			print(f'[FAILED] {account_name}: GitHub browser login failed, will not use stale session cookies')
			return False, user_info_before, None
	elif account.has_login_credentials():
		_set_account_step(1, '准备账号')
		print(f'[INFO] {account_name}: Attempting email/password login (priority)...')
		assert account.email is not None and account.password is not None
		_set_account_step(2, '邮箱密码登录')
		login_result = await login_with_credentials(
			account_name,
			provider_config,
			account.provider,
			account.email,
			account.password,
		)
		if login_result:
			all_cookies = login_result.cookies
			resolved_api_user = login_result.api_user
			auth_method = 'email/password'
		else:
			print(f'[FAILED] {account_name}: Email/password login failed, will not use stale session cookies')
			return False, None, None
	else:
		_set_account_step(1, '读取登录态')
		user_cookies = parse_cookies(account.cookies)
		if not user_cookies:
			print(f'[FAILED] {account_name}: Invalid configuration format')
			return False, None, None
		_set_account_step(2, '准备请求凭证')
		all_cookies = await prepare_cookies(account_name, provider_config, user_cookies)
		auth_method = 'session cookies'

	if not all_cookies:
		return False, None, None

	print(f'[AUTH] {account_name}: Using auth method -> {auth_method}')
	_set_account_step(3, '执行签到')

	return await asyncio.to_thread(
		run_check_in_requests,
		all_cookies,
		account,
		account_name,
		provider_config,
		api_user_override=resolved_api_user,
		use_proxy=provider_config.use_proxy,
	)


async def check_in_account_with_retries(
	account: AccountConfig,
	account_index: int,
	app_config: AppConfig,
	*,
	max_retries: int = 5,
) -> tuple[bool, dict | None, dict | None]:
	"""为单个账号执行签到，失败时最多重试 max_retries 次。"""
	last_result: tuple[bool, dict | None, dict | None] = (False, None, None)
	account_name = account.get_display_name(account_index)
	max_attempts = max_retries + 1
	user_info_before = None
	is_github_browser = account.uses_github_browser()

	_set_account_attempt(1, max_attempts)
	if is_github_browser:
		profile_name = getattr(account, 'browser_profile', None) or account_name
		provider_name = getattr(account, 'provider', DEFAULT_PROFILE_PROVIDER)
		status = get_profile_status(provider_name, profile_name, profile_root=get_profile_root())
		if hint := _profile_action_hint(status, profile_name):
			print(f'[FAILED] {account_name}: {hint}')
			return last_result
		user_info_before = await query_previous_session_balance(account, account_index, app_config, max_attempts=3)
		if _balance_limited(user_info_before):
			domain = app_config.get_provider(provider_name).domain

			async def read_opening_balance():
				return await query_previous_session_balance(account, account_index, app_config, max_attempts=1)

			user_info_before = await _retry_limited_balance(user_info_before, domain, read_opening_balance,
				_cooldown_status(account_name, 1))
			if _balance_limited(user_info_before):
				return False, None, user_info_before

	for attempt in range(1, max_attempts + 1):
		if attempt > 1:
			_set_account_attempt(attempt, max_attempts)
			_set_account_step(0, '准备重试')
			print(f'[RETRY] {account_name}: retrying check-in ({attempt - 1}/{max_retries})')

		try:
			if is_github_browser:
				last_result = await check_in_account(
					account,
					account_index,
					app_config,
					user_info_before=user_info_before,
					query_previous_balance=False,
				)
			else:
				last_result = await check_in_account(account, account_index, app_config)
		except CheckinDeferred as exc:
			print(f'[FAILED] {account_name}: {exc}')
			return False, user_info_before, {'success': False, 'error': str(exc)}
		success, _, _ = last_result
		if success:
			return last_result
		if is_github_browser:
			status = get_profile_status(provider_name, profile_name, profile_root=get_profile_root())
			if hint := _profile_action_hint(status, profile_name):
				print(f'[FAILED] {account_name}: {hint}')
				return last_result

		if attempt < max_attempts:
			print(f'[RETRY] {account_name}: attempt {attempt}/{max_attempts} failed')

	print(f'[FAILED] {account_name}: check-in failed after {max_attempts} attempts')
	return last_result


async def show_balances(selected: str | None = None) -> int:
	"""Read fresh balances using the saved identities, independently of daily OAuth."""
	accounts = load_all_accounts() or []
	config = AppConfig.load_from_env()
	entries = [(a.get_display_name(i), a) for i, a in enumerate(accounts)]
	if selected is not None:
		entries = [(name, a) for name, a in entries if name == selected]
	if not entries:
		print('[FAILED] 未找到指定账号，请用 list 查看已配置的名称。')
		return 1
	slots = asyncio.Semaphore(min(get_checkin_concurrency(), 3))

	async def read(name, account):
		async with slots:
			provider = config.get_provider(account.provider)
			if provider is None:
				return {'error': '账号服务未配置'}
			cookies, user = parse_cookies(account.cookies), account.api_user
			if account.uses_github_browser():
				session = load_last_session(name) or {}
				marker = read_profile_marker(account.provider, account.browser_profile or name, profile_root=get_profile_root())
				user = marker.get('api_user') or session.get('api_user')
				cookies = session.get('cookies') if str(user) == str(session.get('api_user')) else None
			if not user:
				return {'error': '缺少已绑定的账号身份'}
			if not cookies and not account.uses_github_browser():
				return {'error': '没有可用的登录会话'}
			try:
				result = await query_session_user_info(account, name, provider, cookies, str(user)) or {'error': '余额接口未返回数据'}
				if not user_info_has_balance(result):
					result['last_reading'] = balance_history.last_reading(provider.domain, user)
				return result
			except Exception as exc:
				return {'error': f'读取失败（{type(exc).__name__}）', 'last_reading': balance_history.last_reading(provider.domain, user)}

	print(f'AgentRouter 正在查询 {len(entries)} 个账号的余额…', flush=True)
	limits_token = cooldowns.set({})
	try:
		results = await asyncio.gather(*(read(name, account) for name, account in entries))
	finally:
		cooldowns.reset(limits_token)
	details = []
	for (name, account), result in zip(entries, results, strict=True):
		if user_info_has_balance(result):
			details.append({'name': name, 'after_quota': result['quota'], 'used_quota': result['used_quota']})
		else:
			details.append({'name': name, 'last_reading': result.get('last_reading'),
				**describe_balance_issue(result, account, name)})
	print(format_account_report(details, reported_at=datetime.now().astimezone()))
	return 0 if all(row.get('after_quota') is not None for row in details) else 1


async def process_account_for_main(
	account: AccountConfig,
	account_index: int,
	app_config: AppConfig,
) -> dict:
	account_key = f'account_{account_index + 1}'
	account_name = account.get_display_name(account_index)
	account_detail = {'name': account_name, 'success': False, 'after_quota': None, 'check_in_reward': None}
	current_balance = None
	need_notify = False

	try:
		success, user_info_before, user_info_after = await check_in_account_with_retries(
			account, account_index, app_config
		)
		account_detail['success'] = success

		if not user_info_has_balance(user_info_after) and user_info_has_balance(user_info_before):
			account_detail['before_quota'] = user_info_before['quota']
		if success and not user_info_has_balance(user_info_after):
			need_notify = True
			if user_info_after and user_info_after.get('error'):
				account_detail.update(describe_balance_issue(user_info_after, account, account_name))

		if not success:
			need_notify = True
			if user_info_after and user_info_after.get('error'):
				account_detail['failure_hint'] = user_info_after['error']
			if account.uses_github_browser():
				profile_name = account.browser_profile or account_name
				status = get_profile_status(
					account.provider,
					profile_name,
					profile_root=get_profile_root(),
				)
				if reason := _PROFILE_ACTION_REASONS.get(status):
					account_detail['failure_hint'] = reason
					account_detail['action_command'] = f'{CLI_COMMAND} add {quote(profile_name)}'

		if user_info_has_balance(user_info_after):
			current_quota = user_info_after['quota']
			current_used = user_info_after['used_quota']
			account_detail['after_quota'] = current_quota
			current_balance = {'quota': current_quota, 'used': current_used}

		if success and user_info_after:
			credit = user_info_after.get('_run_credit')
			before_id = (user_info_before or {}).get('_account_id')
			after_id = user_info_after.get('_account_id')
			same_user = not (before_id and after_id and before_id != after_id)
			uses_agentrouter_receipts = account.provider == DEFAULT_PROFILE_PROVIDER and account.uses_github_browser()
			if (not uses_agentrouter_receipts and credit is None and same_user
				and user_info_has_balance(user_info_before) and user_info_has_balance(user_info_after)):
				credit = calculate_check_in_reward(user_info_before, user_info_after)
			account_detail['check_in_reward'] = credit
			today = datetime.now().date()
			midnight = int(datetime.combine(today, datetime.min.time()).timestamp())
			receipts = [value for ts, _, value in user_info_after.get('_checkin_credits', ())
				if datetime.fromtimestamp(ts).date() == today]
			if receipts and credit == 0 and user_info_after.get('_ledger_coverage', midnight) < midnight:
				account_detail['earlier_credit'] = sum(receipts)

		if account_detail['after_quota'] is None and account.uses_github_browser():
			provider = app_config.get_provider(account.provider) if isinstance(app_config, AppConfig) else None
			if provider:
				marker = read_profile_marker(account.provider, account.browser_profile or account_name, profile_root=get_profile_root())
				user = marker.get('api_user') or (load_last_session(account_name) or {}).get('api_user')
				prior = balance_history.last_reading(provider.domain, user)
				if prior:
					account_detail['last_reading'] = prior

	except Exception as e:
		reason = f'账号处理异常（{type(e).__name__}）'
		account_detail['balance_hint' if account_detail['success'] else 'failure_hint'] = reason
		print(f'[FAILED] {account_name}: {reason}')
		need_notify = True

	return {
		'account_key': account_key,
		'success': account_detail['success'],
		'need_notify': need_notify,
		'current_balance': current_balance,
		'daily_detail': account_detail,
	}


def run_check_in_requests(
	all_cookies: dict,
	account: AccountConfig,
	account_name: str,
	provider_config,
	*,
	api_user_override: str | None = None,
	use_proxy: bool = False,
) -> tuple[bool, dict | None, dict | None]:
	"""执行 HTTP 签到请求（同步，避免在 async 上下文中使用阻塞 httpx）。"""
	try:
		with httpx.Client(**make_http_client_kwargs(account_name, use_proxy=use_proxy)) as client:
			client.cookies.update(all_cookies)
			headers = make_request_headers(provider_config, account, api_user_override)

			user_info_url = f'{provider_config.domain}{provider_config.user_info_path}'
			expected_user = api_user_override or account.api_user
			user_info_before = get_user_info(client, headers, user_info_url, expected_user)
			if user_info_before and user_info_before.get('success'):
				print(user_info_before['display'])
			elif user_info_before:
				print(user_info_before.get('error', 'Unknown error'))

			if provider_config.needs_manual_check_in():
				success = execute_check_in(client, account_name, provider_config, headers)
				user_info_after = get_user_info(client, headers, user_info_url, expected_user)
				return success, user_info_before, user_info_after

			user_info_after = get_user_info(client, headers, user_info_url, expected_user)
			if user_info_after and user_info_after.get('success'):
				print(f'[INFO] {account_name}: Check-in completed automatically (triggered by user info request)')
				return True, user_info_before, user_info_after
			error = user_info_after.get('error', 'Unknown error') if user_info_after else 'Unknown error'
			print(f'[FAILED] {account_name}: Auto check-in failed - {error}')
			return False, user_info_before, user_info_after

	except Exception as e:
		print(f'[FAILED] {account_name}: Error occurred during check-in process - {str(e)[:50]}...')
		return False, None, None


async def main(*, send_notifications: bool = True):
	"""主函数"""
	if is_debug_enabled():
		print('[INFO] DEBUG_MODE enabled')
		proxy_server = os.getenv('CHECKIN_PROXY_URL', '').strip()
		if proxy_server:
			print(f'[INFO] Proxy endpoint available: {proxy_server} (enabled per provider use_proxy)')
		else:
			print('[INFO] CHECKIN_PROXY_URL not set; providers with use_proxy=true will run without proxy')

	app_config = AppConfig.load_from_env()
	debug_print(f'[INFO] Loaded {len(app_config.providers)} provider configuration(s)')
	if is_debug_enabled():
		for provider_name, provider in sorted(app_config.providers.items()):
			print(f'[INFO] Provider "{provider_name}": use_proxy={provider.use_proxy}')

	accounts = load_all_accounts()
	if not accounts:
		error_msg = '没有可用的账号配置，请运行 checkin-agentrouter list 查看账号。'
		print(error_msg)
		if send_notifications:
			notify.push_message(NOTIFICATION_TITLE, error_msg, msg_type='text')
		sys.exit(1)

	print(f'AgentRouter 正在为 {len(accounts)} 个账号签到…', flush=True)

	last_balance_hash = load_balance_hash()

	success_count = 0
	total_count = len(accounts)
	current_balances = {}
	daily_notification_details = []
	need_notify = False
	concurrency = get_checkin_concurrency()
	oauth_concurrency = min(get_oauth_concurrency(), concurrency)
	debug_print(f'[INFO] Account concurrency: {concurrency}, GitHub OAuth concurrency: {oauth_concurrency}')
	semaphore = asyncio.Semaphore(concurrency)
	oauth_semaphore = asyncio.Semaphore(oauth_concurrency)
	balance_query_gate = _BalanceQueryGate()
	parallel_output = concurrency > 1 and len(accounts) > 1
	progress_output = _should_use_progress(concurrency, len(accounts))
	prefix_width = max((len(account.get_display_name(index)) for index, account in enumerate(accounts)), default=0)
	account_logs = [
		_AccountLog(
			account.get_display_name(index),
			_make_line_prefix(account.get_display_name(index), prefix_width, index),
			emit_lines=not progress_output,
		)
		for index, account in enumerate(accounts)
	]
	progress_display = _AccountProgressDisplay(account_logs) if progress_output else None
	active_logs: dict[int, _AccountLog] = {}

	async def run_limited(index: int, account: AccountConfig) -> dict:
		async with semaphore:
			if not parallel_output:
				return await process_account_for_main(account, index, app_config)
			log = account_logs[index]
			if progress_display is not None:
				progress_display.start_account(log)
			else:
				log.start = time.monotonic()
			token = _current_log.set(log)
			active_logs[index] = log
			try:
				result = await process_account_for_main(account, index, app_config)
				if progress_display is not None:
					if result['success']:
						progress_display.finish(log, _format_progress_result(result))
					else:
						progress_display.fail(log)
				return result
			finally:
				active_logs.pop(index, None)
				_flush_log_partial(log)
				_current_log.reset(token)

	heartbeat_task = asyncio.create_task(_heartbeat(active_logs)) if parallel_output and not progress_output else None
	limits_token = cooldowns.set({})
	oauth_gate_token = _oauth_gate.set(oauth_semaphore)
	balance_query_gate_token = _balance_query_gate.set(balance_query_gate)
	try:
		account_tasks: list[asyncio.Task] = []
		if progress_display is not None:
			progress_display.start()
		try:
			account_tasks = [
				asyncio.create_task(run_limited(index, account)) for index, account in enumerate(accounts)
			]
			try:
				account_results = await asyncio.gather(*account_tasks)
			except BaseException:
				for task in account_tasks:
					if not task.done():
						task.cancel()
				await asyncio.gather(*account_tasks, return_exceptions=True)
				if progress_display is not None:
					for log, task in zip(account_logs, account_tasks, strict=True):
						if task.cancelled() or task.exception() is not None:
							progress_display.interrupt(log)
				raise
		finally:
			if heartbeat_task is not None:
				heartbeat_task.cancel()
				await asyncio.gather(heartbeat_task, return_exceptions=True)
			if progress_display is not None:
				progress_display.stop()
	except BaseException:
		if progress_output and account_tasks:
			_print_exceptional_account_logs(
				account_logs,
				account_tasks,
				include_success=is_debug_enabled(),
			)
		raise
	finally:
		_balance_query_gate.reset(balance_query_gate_token)
		_oauth_gate.reset(oauth_gate_token)
		cooldowns.reset(limits_token)

	if progress_output:
		_print_buffered_account_logs(account_logs, account_results, include_success=is_debug_enabled())

	for result in account_results:
		if result['success']:
			success_count += 1
		if result['need_notify']:
			need_notify = True
		if result['current_balance']:
			current_balances[result['account_key']] = result['current_balance']
		daily_notification_details.append(result['daily_detail'])

	current_balance_hash = generate_balance_hash(current_balances) if current_balances else None
	balance_changed = current_balance_hash is not None and current_balance_hash != last_balance_hash
	reported_at = datetime.now().astimezone()
	content = format_account_report(daily_notification_details, reported_at=reported_at, checkins=(success_count, total_count))
	if is_debug_enabled() and (screenshot_paths := take_pending_screenshots()):
		run_id = os.getenv('GITHUB_RUN_ID', '').strip()
		repo = os.getenv('GITHUB_REPOSITORY', '').strip()
		location = f'https://github.com/{repo}/actions/runs/{run_id}' if run_id and repo else 'checkin_screenshots/'
		content += f'\n\n调试截图 {len(screenshot_paths)} 张 · {location}'

	print(content)
	notification_failed = False
	if not send_notifications:
		print('飞书 · 本次未启用通知')
	elif should_send_notification(need_notify=need_notify, balance_changed=balance_changed):
		title, elements = format_daily_notification(
			daily_notification_details, success_count=success_count, total_count=total_count, execution_time=reported_at,
		)
		notification_failed = notify.push_message(title, elements) is False
	else:
		print('飞书 · 余额未变，已跳过通知')

	if len(current_balances) == total_count and current_balance_hash and send_notifications and not notification_failed:
		save_balance_hash(current_balance_hash)
	if success_count < total_count:
		sys.exit(1)
	sys.exit(2 if notification_failed else 0)


def run_main():
	"""运行主函数的包装函数"""
	try:
		args = sys.argv[1:]
		if not args or args == ['--no-notify']:
			configure_macos_background_browser()
			asyncio.run(main(send_notifications=False) if args else main())
			return

		command = args[0]
		if args in (['-h'], ['--help']):
			print_usage()
			return
		if command == 'balance' and (len(args) == 1 or (len(args) == 2 and not args[1].startswith('-'))):
			configure_macos_background_browser()
			sys.exit(asyncio.run(show_balances(args[1] if len(args) == 2 else None)))
		if command == 'add' and len(args) == 2:
			sys.exit(asyncio.run(run_profile_add(DEFAULT_PROFILE_PROVIDER, args[1])))
		if command == 'list' and len(args) == 1:
			sys.exit(run_profile_list(DEFAULT_PROFILE_PROVIDER))
		if command == 'delete' and len(args) == 2:
			sys.exit(run_profile_delete(DEFAULT_PROFILE_PROVIDER, args[1]))

		print_usage()
		sys.exit(2)
	except KeyboardInterrupt:
		print('\n[WARNING] Program interrupted by user')
		sys.exit(1)
	except Exception as e:
		print(f'\n[FAILED] Error occurred during program execution: {e}')
		sys.exit(1)


if __name__ == '__main__':
	run_main()

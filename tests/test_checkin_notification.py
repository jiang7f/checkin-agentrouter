from unittest.mock import Mock

import pytest

import checkin
from utils.config import AccountConfig


def line_containing(content: str, text: str) -> str:
	return next(line for line in content.splitlines() if text in line)


def test_format_daily_notification_shows_check_in_rewards_without_usage():
	details = [
		{'name': 'profile_main', 'success': True, 'after_quota': 6.8, 'check_in_reward': 0},
		{'name': 'profile_backup', 'success': True, 'after_quota': 25.2, 'check_in_reward': 25},
		{
			'name': 'zx',
			'success': False,
			'after_quota': None,
			'check_in_reward': None,
			'failure_hint': '需要重新登录', 'action_command': 'checkin-agentrouter add zx',
		},
	]

	content = checkin.format_daily_notification(
		details,
		success_count=2,
		total_count=3,
		execution_time='2026-07-08 16:25:11',
	)

	assert content.splitlines()[0] == 'AgentRouter · 签到成功 2/3 · 实时余额 2/3'
	assert '```' not in content
	assert line_containing(content, 'profile_main').startswith('✅ profile_main')
	assert '$6.80' in line_containing(content, 'profile_main')
	assert '额度增量 +$0.00' in line_containing(content, 'profile_main')
	assert line_containing(content, 'profile_backup').startswith('✅ profile_backup')
	assert '$25.20' in line_containing(content, 'profile_backup')
	assert '额度增量 +$25.00' in line_containing(content, 'profile_backup')
	assert line_containing(content, 'zx').startswith('❌ zx')
	assert '签到失败' in line_containing(content, 'zx')
	assert 'checkin-agentrouter add zx' in content.splitlines()
	assert '累计消耗' not in content
	assert '已用' not in content
	assert 'Used' not in content


def test_format_daily_notification_marks_success_even_when_balance_missing():
	details = [
		{'name': 'profile_backup', 'success': True, 'after_quota': None, 'check_in_reward': None},
	]

	content = checkin.format_daily_notification(
		details,
		success_count=1,
		total_count=1,
		execution_time='2026-07-08 16:25:11',
	)

	assert '签到成功 1/1 · 实时余额 0/1' in content
	assert line_containing(content, 'profile_backup').startswith('⚠️ profile_backup')
	assert '实时余额未取得 · 无历史记录' in line_containing(content, 'profile_backup')
	assert '（' not in line_containing(content, 'profile_backup')


def test_format_daily_notification_does_not_label_reward_as_duplicate():
	content = checkin.format_daily_notification(
		[
			{'name': 'normal', 'success': True, 'after_quota': 31.8, 'check_in_reward': 25},
		],
		success_count=1,
		total_count=1,
		execution_time='2026-07-08 16:25:11',
	)

	normal_line = line_containing(content, 'normal')
	assert '额度增量 +$25.00' in normal_line
	assert '重复签到+0' not in normal_line


def test_format_daily_notification_omits_reward_when_no_previous_session():
	content = checkin.format_daily_notification(
		[
			{'name': 'first', 'success': True, 'after_quota': 31.8, 'check_in_reward': None},
		],
		success_count=1,
		total_count=1,
		execution_time='2026-07-08 16:25:11',
	)

	first_line = line_containing(content, 'first')
	assert first_line.startswith('✅ first')
	assert '$31.80' in first_line
	assert '增量' not in first_line


def test_should_send_notification_when_always_notify_enabled(monkeypatch):
	monkeypatch.setenv('ALWAYS_NOTIFY', 'true')

	assert checkin.should_send_notification(need_notify=False, balance_changed=False)


def test_should_not_send_notification_without_event(monkeypatch):
	monkeypatch.delenv('ALWAYS_NOTIFY', raising=False)

	assert not checkin.should_send_notification(need_notify=False, balance_changed=False)


def test_blocked_wallets_share_one_explanation_and_keep_each_reading_timestamp():
	rows = []
	for name, amount, stamp in [('a', 0, '2026-12-08 07:26:22-05:00'), ('b', 45, '2026-12-07 22:10:50-05:00')]:
		account = AccountConfig(name=name, cookies=None, github_browser=True)
		rows.append({'name': name, 'success': True, 'check_in_reward': 99,
			'last_reading': {'quota': amount, 'observed_at': stamp},
			**checkin.describe_balance_issue({'verification_required': True}, account, name)})
	report = checkin.format_daily_notification(rows, success_count=2, total_count=2, execution_time='2026-12-08 08:00:00-05:00')
	assert report.splitlines()[0].endswith('签到成功 2/2 · 实时余额 0/2')
	assert report.count('官网钱包需要网页验证') == 1
	assert '⚠️ a  上次核实 $0.00（07:26:22）' in report
	assert '⚠️ b  上次核实 $45.00（2026-12-07 22:10:50-05:00）' in report
	assert report.splitlines()[-2:] == ['checkin-agentrouter balance a --verify', 'checkin-agentrouter balance b --verify']
	assert '增量' not in report


@pytest.mark.asyncio
@pytest.mark.parametrize('send_notifications', [True, False])
async def test_unchanged_balance_still_prints_a_terminal_summary(monkeypatch, capsys, send_notifications):
	account = AccountConfig(name='main', cookies=None)
	live = {'success': True, '_live_balance': True, 'quota': 0, 'used_quota': 0}
	async def checked(*args):
		return True, live, live
	monkeypatch.setattr(checkin, 'load_all_accounts', lambda: [account])
	monkeypatch.setattr(checkin, 'check_in_account_with_retries', checked)
	monkeypatch.setattr(checkin, 'load_balance_hash', lambda: checkin.generate_balance_hash({'account_1': {'quota': 0, 'used': 0}}))
	monkeypatch.setattr(checkin, 'save_balance_hash', Mock())
	monkeypatch.setenv('ALWAYS_NOTIFY', 'false')
	push = Mock()
	monkeypatch.setattr(checkin.notify, 'push_message', push)
	with pytest.raises(SystemExit) as exit_info:
		await checkin.main(send_notifications=send_notifications)
	assert exit_info.value.code == 0
	output = capsys.readouterr().out
	assert '签到成功 1/1 · 实时余额 1/1' in output and '✅ main  实时余额 $0.00' in output
	assert ('余额未变，已跳过通知' if send_notifications else '本次未启用通知') in output
	push.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
	('profile_status', 'expected_hint'),
	[
		('valid', None),
		('expired', '需要重新登录'),
		('verification_required', 'GitHub 授权需要双重验证'),
	],
)
async def test_failed_github_account_only_suggests_login_when_profile_expired(
	monkeypatch,
	profile_status,
	expected_hint,
):
	account = AccountConfig(
		name='profile_main',
		provider='agentrouter',
		cookies=None,
		github_browser=True,
		browser_profile='profile_main',
	)

	async def fake_check_in_account_with_retries(account_arg, account_index, app_config):
		return False, None, None

	monkeypatch.setattr(checkin, 'check_in_account_with_retries', fake_check_in_account_with_retries)
	monkeypatch.setattr(checkin, 'get_profile_status', lambda *args, **kwargs: profile_status)

	result = await checkin.process_account_for_main(account, 0, object())

	assert result['daily_detail'].get('failure_hint') == expected_hint
	assert result['daily_detail'].get('action_command') == ('checkin-agentrouter add profile_main' if expected_hint else None)

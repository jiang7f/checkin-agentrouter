from datetime import datetime
from unittest.mock import Mock

import pytest
from rich.cells import cell_len

import checkin
from utils.config import AccountConfig


def column_texts(row):
	return [col['elements'][0]['text']['content'] if col['elements'] else '' for col in row['columns']]


def test_feishu_matches_daily_template_with_current_run_rewards():
	details = [
		{'name': 'jiang7f', 'success': True, 'after_quota': 452.74, 'check_in_reward': 25, 'balance_source': 'ledger'},
		{'name': 'llj', 'success': True, 'after_quota': 1605.38, 'check_in_reward': 0, 'earlier_credit': 25, 'used_quota': 200},
	]
	title, elements = checkin.format_daily_notification(
		details, success_count=2, total_count=2, execution_time='2026-11-11 12:12:14-05:00',
	)
	meta, first, second = elements
	assert title == '每日签到成功'
	assert meta['text']['content'] == '时间: 2026-11-11 12:12:14\n结果: 2/2\n\n余额：'
	assert column_texts(first) == ['✅ jiang7f', '$452.74', '（本次签到+25）']
	assert column_texts(second) == ['✅ llj', '$1605.38', '（本次签到+0）']
	assert first['tag'] == second['tag'] == 'column_set'
	assert [col['weight'] for col in first['columns']] == [col['weight'] for col in second['columns']]
	assert all(row['columns'][1]['elements'][0]['text']['text_align'] == 'right' for row in (first, second))


def test_terminal_aligns_wide_names_balances_and_rewards():
	rows = [
		{'name': '中', 'success': True, 'after_quota': 5, 'used_quota': 2100.5, 'check_in_reward': 0},
		{'name': 'jiang7f', 'success': True, 'after_quota': 1452.74, 'used_quota': 0, 'check_in_reward': 25},
	]
	report = checkin.format_account_report(rows, checkins=(2, 2), reported_at=datetime(2026, 12, 8))
	first, second = report.splitlines()[-2:]
	for marker in ('余额', '.', '已用', '本次签到'):
		assert cell_len(first[:first.index(marker)]) == cell_len(second[:second.index(marker)])


def test_format_daily_notification_marks_success_even_when_balance_missing():
	details = [
		{'name': 'profile_backup', 'success': True, 'after_quota': None, 'check_in_reward': None},
	]

	title, (meta, row) = checkin.format_daily_notification(
		details,
		success_count=1,
		total_count=1,
		execution_time='2026-07-08 16:25:11',
	)

	assert title == '每日签到成功' and '结果: 1/1' in meta['text']['content']
	assert column_texts(row) == ['⚠️ profile_backup', '余额未取得', '']


def test_feishu_keeps_verified_fractional_reward_even_if_balance_is_missing_and_includes_relogin_for_failure():
	title, (meta, partial, failed, command) = checkin.format_daily_notification(
		[
			{'name': 'normal', 'success': True, 'after_quota': None, 'check_in_reward': 1.25},
			{'name': 'zx', 'success': False, 'failure_hint': '需要重新登录', 'action_command': 'checkin-agentrouter add zx'},
		],
		success_count=1, total_count=2,
		execution_time='2026-07-08 16:25:11',
	)

	assert title == '每日签到未全部完成' and '结果: 1/2' in meta['text']['content']
	assert column_texts(partial) == ['⚠️ normal', '余额未取得', '（本次签到+1.25）']
	assert column_texts(failed) == ['❌ zx', '需要重新登录']
	assert command['text']['content'] == 'checkin-agentrouter add zx'


def test_format_daily_notification_omits_reward_when_no_previous_session():
	_, (_, row) = checkin.format_daily_notification(
		[
			{'name': 'first', 'success': True, 'after_quota': 31.8, 'check_in_reward': None},
		],
		success_count=1,
		total_count=1,
		execution_time='2026-07-08 16:25:11',
	)

	assert column_texts(row) == ['✅ first', '$31.80', '（本次奖励待核实）']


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
		rows.append({'name': name, 'success': True, 'check_in_reward': None,
			'last_reading': {'quota': amount, 'observed_at': stamp},
			**checkin.describe_balance_issue({'verification_required': True}, account, name)})
	report = checkin.format_account_report(rows, checkins=(2, 2), reported_at=datetime.fromisoformat('2026-12-08 08:00:00-05:00'))
	assert report.splitlines()[0].endswith('签到成功 2/2 · 余额 0/2')
	assert report.count('官网钱包需要网页验证') == 1
	assert '⚠️ a  上次核实 $0.00（07:26:22）' in report
	assert '⚠️ b  上次核实 $45.00（2026-12-07 22:10:50-05:00）' in report
	assert '按账号运行' not in report and 'checkin-agentrouter balance' not in report
	assert '本次签到' not in report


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
	assert '签到成功 1/1 · 余额 1/1' in output and '✅ main  余额 $0.00' in output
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

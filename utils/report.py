"""签到和余额的终端汇总、飞书通知。"""

from datetime import datetime

from utils.balance_history import format_reading


def format_daily_notification(
	account_details: list[dict], *, success_count: int, total_count: int, execution_time: datetime | str,
) -> str:
	when = datetime.fromisoformat(execution_time) if isinstance(execution_time, str) else execution_time
	if success_count == total_count:
		title = '每日签到成功'
	elif success_count:
		title = '每日签到未全部完成'
	else:
		title = '每日签到失败'
	lines = [title, f'时间: {when:%Y-%m-%d %H:%M:%S}', f'结果: {success_count}/{total_count}', '', '余额：']
	name_width = max((len(row['name']) for row in account_details), default=0)
	for row in account_details:
		name = row['name'].ljust(name_width)
		if not row['success']:
			lines.append(f'❌ {name}  {row.get("failure_hint") or "签到失败"}')
		else:
			quota = row.get('after_quota')
			mark = '✅' if quota is not None else '⚠️'
			balance = f'${quota:.2f}' if quota is not None else '余额未取得'
			line = f'{mark} {name}  {balance}'
			reward = row.get('check_in_reward')
			if reward is not None:
				amount = f'{reward:+.2f}'.rstrip('0').rstrip('.')
				line += f'  （本次签到{amount}）'
			elif quota is not None:
				line += '  （本次奖励待核实）'
			lines.append(line)
		if command := row.get('action_command'):
			lines.append(f'   {command}')
	return '\n'.join(lines)


def _account_line(detail: dict, reported_at: datetime, shared_hint: str | None, mixed_checkins: bool) -> str:
	name = detail['name']
	quota = detail.get('after_quota')
	failed = detail.get('success') is False
	mark = '❌' if failed else ('⚠️' if quota is None else '✅')
	parts = []
	if failed:
		parts.append('签到失败')
		if detail.get('failure_hint'):
			parts.append(detail['failure_hint'])
	elif mixed_checkins:
		parts.append('已签到')

	if quota is not None:
		parts.append(f'余额 ${quota:.2f}')
		if detail.get('used_quota') is not None:
			parts.append(f'已用 ${detail["used_quota"]:.2f}')
	else:
		if not failed and not shared_hint:
			parts.append(detail.get('balance_hint') or '实时余额未取得')
		if detail.get('before_quota') is not None:
			parts.append(f'签到前 ${detail["before_quota"]:.2f}')
		elif detail.get('last_reading'):
			parts.append(format_reading(detail['last_reading'], relative_to=reported_at))
		elif not failed:
			parts.append('无历史记录')
	if not failed and detail.get('check_in_reward') is not None:
		parts.append(f'本次签到 +${detail["check_in_reward"]:.2f}')
		if detail.get('earlier_credit') is not None:
			parts.append(f'今日已到账 +${detail["earlier_credit"]:.2f}')
	elif not failed and detail.get('success') is True and quota is not None:
		parts.append('本次奖励待核实')
	return f'{mark} {name}  ' + ' · '.join(parts)


def format_account_report(details: list[dict], *, reported_at: datetime, checkins: tuple[int, int] | None = None) -> str:
	live = sum(row.get('after_quota') is not None for row in details)
	total = len(details) if checkins is None else checkins[1]
	headline = f'余额 {live}/{total}'
	if checkins is not None:
		headline = f'签到成功 {checkins[0]}/{total} · {headline}'
	lines = [f'AgentRouter · {headline}', reported_at.strftime('%Y-%m-%d %H:%M:%S %Z').rstrip(), '']
	shared_hint = details[0].get('balance_hint') if len(details) > 1 else None
	if shared_hint and all(row.get('after_quota') is None and row.get('success') is not False
			and row.get('balance_hint') == shared_hint for row in details):
		lines.append(shared_hint)
	else:
		shared_hint = None
	mixed = checkins is not None and 0 < checkins[0] < total
	lines.extend(_account_line(row, reported_at, shared_hint, mixed) for row in details)
	ledger_names = [row['name'] for row in details if row.get('balance_source') == 'ledger']
	if ledger_names:
		who = '以上余额' if len(ledger_names) == len(details) else '、'.join(ledger_names) + ' 的余额'
		lines.append(f'{who}按上次钱包余额和此后的官网流水核算。')
	commands = dict.fromkeys(row['action_command'] for row in details if row.get('action_command'))
	if commands:
		lines.extend(['', '按账号运行', *commands])
	return '\n'.join(lines)

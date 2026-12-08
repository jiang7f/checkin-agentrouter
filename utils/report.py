"""签到和余额的终端汇总、飞书通知。"""

from datetime import datetime

from rich.cells import cell_len

from utils.balance_history import format_reading


def feishu_text(content: str, *, align: str = 'left') -> dict:
	return {'tag': 'div', 'text': {'tag': 'plain_text', 'content': content, 'text_align': align}}


def _money(value: float) -> str:
	return f'${value:.2f}'


def reward_amount(value, *, compact=False) -> str:
	"""Keep the precision of the receipt, including credits smaller than a cent."""
	whole, fraction = f'{value:.6f}'.split('.')
	fraction = fraction.rstrip('0')
	if not compact:
		fraction = fraction.ljust(2, '0')
	return f'{whole}.{fraction}' if fraction else whole


def format_daily_notification(
	account_details: list[dict], *, success_count: int, total_count: int, execution_time: datetime | str,
) -> tuple[str, list[dict]]:
	when = datetime.fromisoformat(execution_time) if isinstance(execution_time, str) else execution_time
	if success_count == total_count:
		title = '每日签到成功'
	elif success_count:
		title = '每日签到未全部完成'
	else:
		title = '每日签到失败'
	lines = [title, f'时间: {when:%Y-%m-%d %H:%M:%S}', f'结果: {success_count}/{total_count}', '', '余额：', '```text']
	names = [' '.join(row['name'].splitlines()) for row in account_details]
	name_width = max(map(cell_len, names), default=0)
	balance_width = max((len(_money(row['after_quota'])) for row in account_details
		if row['success'] and row.get('after_quota') is not None), default=0)
	commands = []
	for name, row in zip(names, account_details):
		name += ' ' * (name_width - cell_len(name))
		if not row['success']:
			hint = ' '.join((row.get('failure_hint') or '签到失败').splitlines())
			line = f'❌ {name}  获取失败  （{hint}）'
		else:
			quota = row.get('after_quota')
			mark = '✅' if quota is not None else '⚠️'
			balance = _money(quota) if quota is not None else '余额获取失败'
			line = f'{mark} {name}  {balance}'
			if (reward := row.get('check_in_reward')) is not None:
				label = f'本次签到+{reward_amount(reward, compact=True)}'
			else:
				label = '本次奖励待核实'
			line += ' ' * max(0, balance_width - cell_len(balance)) + f'  （{label}）'
		lines.append(line.replace('```', '``\u200b`'))
		if command := row.get('action_command'):
			commands.append(command)
	lines.append('```')
	elements = [{'tag': 'markdown', 'content': '\n'.join(lines), 'text_align': 'left'}]
	elements.extend(feishu_text(command) for command in dict.fromkeys(commands))
	return 'AgentRouter Check-in', elements


def _account_line(
	detail: dict, reported_at: datetime, shared_hint: str | None, mixed_checkins: bool,
	*, name_width: int, balance_width: int, used_width: int,
) -> str:
	name = detail['name']
	name += ' ' * (name_width - cell_len(name))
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
		parts.append(f'余额 {_money(quota).rjust(balance_width)}')
		if (used := detail.get('used_quota')) is not None:
			parts.append(f'已用 {_money(used).rjust(used_width)}')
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
		parts.append(f'本次签到 +${reward_amount(detail["check_in_reward"])}')
		if detail.get('earlier_credit') is not None:
			parts.append(f'今日已到账 +${detail["earlier_credit"]:.2f}')
	elif not failed and detail.get('success') is True:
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
	name_width = max((cell_len(row['name']) for row in details), default=0)

	def money_width(key: str) -> int:
		return max((len(_money(row[key])) for row in details if row.get(key) is not None), default=0)

	balance_width = money_width('after_quota')
	used_width = money_width('used_quota')
	for row in details:
		lines.append(_account_line(
			row, reported_at, shared_hint, mixed, name_width=name_width, balance_width=balance_width, used_width=used_width,
		))
	commands = dict.fromkeys(row['action_command'] for row in details if row.get('action_command'))
	if commands:
		lines.extend(['', '按账号运行', *commands])
	return '\n'.join(lines)

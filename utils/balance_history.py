"""Store only the last live balance and its timestamp for each provider identity."""

import math
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def _path() -> Path:
	return Path(os.environ.get('CHECKIN_BALANCE_CACHE', 'balance_history.sqlite3'))


def remember(domain, user, reading, *, observed_at=None):
	if not user or not reading or reading.get('_live_balance') is not True:
		return
	observed_at = observed_at or datetime.now(timezone.utc)
	path = _path()
	try:
		with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
			conn.execute('CREATE TABLE IF NOT EXISTS balances (origin TEXT, user_id TEXT, quota REAL, used REAL, '
				'observed_at TEXT, PRIMARY KEY (origin, user_id))')
			conn.execute('INSERT INTO balances VALUES (?, ?, ?, ?, ?) ON CONFLICT(origin, user_id) DO UPDATE SET '
				'quota=excluded.quota, used=excluded.used, observed_at=excluded.observed_at '
				'WHERE excluded.observed_at >= balances.observed_at',
				(domain, str(user), reading['quota'], reading['used_quota'], observed_at.astimezone(timezone.utc).isoformat(timespec='seconds')))
	except sqlite3.Error as exc:
		print(f'[WARN] 无法保存历史余额（{type(exc).__name__}）')


def last_reading(domain, user):
	path = _path()
	if not user or not path.is_file():
		return None
	try:
		with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as conn:
			row = conn.execute('SELECT quota, used, observed_at FROM balances WHERE origin = ? AND user_id = ?',
				(domain, str(user))).fetchone()
		if row and all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in row[:2]):
			when = datetime.fromisoformat(row[2]).astimezone()
			return {'quota': row[0], 'used_quota': row[1], 'observed_at': when.isoformat(sep=' ', timespec='seconds')}
	except (sqlite3.Error, TypeError, ValueError, OverflowError):
		pass
	return None


def format_reading(reading, *, relative_to: datetime | None = None):
	stamp = reading['observed_at']
	if relative_to is not None:
		when = datetime.fromisoformat(stamp)
		if when.date() == relative_to.date() and when.utcoffset() == relative_to.utcoffset():
			stamp = when.strftime('%H:%M:%S')
	return f'上次核实 ${reading["quota"]:.2f}（{stamp}）'


def forget(domain, user):
	path = _path()
	if not user or not path.is_file():
		return
	try:
		with closing(sqlite3.connect(path, timeout=2)) as conn, conn:
			conn.execute('DELETE FROM balances WHERE origin = ? AND user_id = ?', (domain, str(user)))
	except sqlite3.Error as exc:
		print(f'[WARN] 无法删除历史余额（{type(exc).__name__}）')

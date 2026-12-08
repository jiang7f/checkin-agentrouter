import sys
from pathlib import Path

import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))


@pytest.fixture(autouse=True)
def isolated_balance_cache(monkeypatch, tmp_path):
	monkeypatch.setenv('CHECKIN_BALANCE_CACHE', str(tmp_path / 'balance.sqlite3'))

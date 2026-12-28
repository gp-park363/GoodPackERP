"""CLI 명령은 새 프로세스에서 돈다: DB를 쓰기 전에 모든 테이블을 등록해야 FK가 풀린다.

12/28 운영에서 recalc-plates가 'item.base_unit → unit' FK를 못 풀어 멈췄다
(테스트는 한 프로세스에서 모든 모델을 이미 불러 놓아서 못 잡았다).
"""

import subprocess
import sys

import pytest

SCRIPT = """
import contextlib
from unittest import mock
import app.cli as cli
import app.core.db as db

class Fake:
    def scalars(self, *_a, **_k):
        return []

with mock.patch.object(db, "SessionLocal") as sl:
    sl.begin.return_value = contextlib.nullcontext(Fake())
    getattr(cli, sys.argv[1])()
from app.core.db import Base
missing = [t for t in ("unit", "item", "layout", "partner") if t not in Base.metadata.tables]
assert not missing, missing
"""


@pytest.mark.parametrize("fn", ["_recalc_plates"])
def test_cli_registers_all_tables(fn: str) -> None:
    r = subprocess.run(
        [sys.executable, "-c", "import sys\n" + SCRIPT, fn],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr[-2000:]

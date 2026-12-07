"""앱만 import해도 모든 테이블이 등록돼야 한다 (포털 발주 화면 500 회귀: unit FK 해석 실패)."""

import subprocess
import sys

import pytest


@pytest.mark.parametrize("app", ["erp", "portal"])
def test_app_registers_all_tables(app: str) -> None:
    code = (
        f"import app.web.{app}.main\n"
        "from app.core.db import Base\n"
        "need = {'unit', 'purchase_order_line', 'job', 'sales_order'}\n"
        "assert need <= set(Base.metadata.tables), need - set(Base.metadata.tables)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-500:]

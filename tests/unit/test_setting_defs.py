from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core import setting


def test_registry_defaults_match_design_proposals() -> None:
    # 설계서 22.2 제안값 (확정되면 여기와 기본값을 같이 고친다)
    assert setting.PLATE_LEAD_MINUTES.default == 120  # 미결 8
    assert setting.PREP_BUFFER_DAYS.default == Decimal("0.5")  # 미결 15
    assert setting.RELEASE_TIMES.default == "11:00,15:00"  # 생산 확정 스케줄잡 (변경 검토 3.2)
    assert setting.ALLOCATION_BASIS.default == "sheet"  # 미결 16 → 조 수 (12/11)


def test_every_open_decision_is_tagged() -> None:
    untagged = [d.key for d in setting.REGISTRY.values() if d.decision is None]
    assert sorted(untagged) == ["company.name", "notify.max_attempts"]


def test_type_is_enforced() -> None:
    with pytest.raises(ValidationError):
        setting.ALLOCATION_BASIS.adapter.validate_python("weight")

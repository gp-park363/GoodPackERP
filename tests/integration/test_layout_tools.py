"""판배열 ↔ 목형·판 (12/17): 판배열 하나에 칸마다 하나 (목형, 박·형압 세부 공정마다 박판, 수지판),
같은 고객의 목형·판을 여러 판 구성이 함께 쓴다 (n : 1). 새 버전은 연결을 이어받는다."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from sqlalchemy.orm import Session

from app.core import numbering
from app.core.errors import BusinessError
from app.domain.masterdata import service as md
from app.domain.masterdata import tools
from app.domain.masterdata.models import Asset, Customer, Item
from app.domain.production import tooling
from app.domain.production.models import Job
from tests.integration import builder as b

pytestmark = pytest.mark.db

TWO_FOILS: list[b.Step] = [("OP01", None, None), ("OP03", "GOLD", None), ("OP03", "PRESS", None),
                           ("OP05", None, None), ("OP06", None, None),
                           ("OP08", None, None)]  # fmt: skip


def _asset(w: b.World, kind: str, *, customer_id: int | None = None) -> Asset:
    a = Asset(
        code=numbering.next_number(w.db, "asset", kind=kind),
        kind=kind,
        name=f"테스트 {kind}",
        customer_id=customer_id if customer_id is not None else w.cust.id,
        status="active",
    )
    w.db.add(a)
    w.db.flush()
    return a


def _preps(job: Job) -> dict[str, str]:
    return {t.task_code: t.reason or "" for t in job.prep_tasks}


def _setup(db: Session) -> tuple[b.World, Item]:
    w = b.world(db)
    box = b.product(w, "금박·형압 상자", steps=TWO_FOILS, sheet_item=w.paper)
    b.confirm(w, box)
    b.design(w, box)
    return w, box


def test_slots_per_layout_and_foil_detail(db: Session) -> None:
    """빈 칸마다 준비 작업: 목형, 박판은 금박·형압 각각. 입고하면 칸마다 판 하나씩 연결."""
    w, box = _setup(db)
    lay = b.layout(w, [(box, 2)], sheet_item=w.paper)
    keys = tools.needed(db, [box])
    assert [k for k, _ in keys] == ["MD", "MT", "MT"]
    (job,) = b.jobs_of(w, b.order(w, [(box, 1000, 900)], layout_of={box.id: lay}))
    preps = _preps(job)
    assert "PP03" in preps and "금박" in preps["PP04"] and "형압" in preps["PP04"]
    # 박판 발주 → 입고: 금박판·형압판 두 개를 등록해 각 칸에 연결, 금액은 나눠 넣는다
    foil = next(t for t in job.prep_tasks if t.task_code == "PP04")
    tooling.order(db, foil, partner_id=w.partners["V0001"].id, cost=D(100001))
    tooling.receive(db, foil)
    slots = {s.key: s for s in tools.slots(db, lay)}
    plates = [s.asset for k, s in slots.items() if k[0] == "MT"]
    assert all(plates) and len({p.id for p in plates if p}) == 2
    assert sum(p.cost or 0 for p in plates if p) == 100001
    assert tools.missing(db, lay.id, keys) == [("MD", None)]


def test_shared_die_across_layouts_and_versions(db: Session) -> None:
    """같은 목형을 여러 판배열이 쓴다. 연결하면 발주 전 목형 준비 작업은 기존 판 사용으로 생략,
    새 버전은 연결을 이어받는다. 다른 고객 것은 못 붙인다."""
    w, box = _setup(db)
    lay1 = b.layout(w, [(box, 2)], sheet_item=w.paper, name="판 구성 A")
    lay2 = b.layout(w, [(box, 2)], sheet_item=w.paper, name="판 구성 B")
    die = _asset(w, "MD")
    tools.link(db, lay1, die)
    (job,) = b.jobs_of(w, b.order(w, [(box, 1000, 900)], layout_of={box.id: lay2}))
    task = next(t for t in job.prep_tasks if t.task_code == "PP03")
    assert task.status == "open"
    tools.link(db, lay2, die)  # n : 1
    assert task.code in tooling.close_filled(db, lay2)
    assert task.status == "skipped"
    assert {lay.id for lay, _ in tools.layouts_using(db, die)} == {lay1.id, lay2.id}
    v2 = md.new_layout_version(db, lay1)
    assert tools.tool(db, v2.id, "MD") == die  # 새 버전은 이어받는다
    other = Customer(code="9901", name="다른 고객")
    db.add(other)
    db.flush()
    with pytest.raises(BusinessError, match="다른 고객"):
        tools.link(db, lay1, _asset(w, "MD", customer_id=other.id))
    # 폐기하면 그 칸은 비어서 다음 확정 때 다시 발주
    die.status = "disposed"
    db.flush()
    assert tools.tool(db, lay1.id, "MD") is None

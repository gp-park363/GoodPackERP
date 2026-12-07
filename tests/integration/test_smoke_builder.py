import pytest
from sqlalchemy.orm import Session

from tests.integration import builder as b

pytestmark = pytest.mark.db


def test_builder_offset_single(db: Session) -> None:
    w = b.world(db)
    box = b.product(
        w, "오프셋 단독 4UP", steps=b.OFFSET_STEPS, sheet_item=w.paper, blank=(300, 350)
    )
    b.confirm(w, box)
    lay = b.layout(w, [(box, 4)], sheet_item=w.paper)
    b.design(w, box)
    o = b.order(w, [(box, 4000, 120)], layout_of={box.id: lay})
    jobs = b.jobs_of(w, o)
    assert len(jobs) == 1

"""완제품 기준정보 변경 2번 묶음: 디자인 버전 D01-00, 출력실 데이터·CIP, 목형 ID·관리번호,
수지판 중복 발주·알림, 확인된 품목 제품명 변경 (변경 검토 2.4·2.7~2.10)."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401  모든 테이블 등록
from app.core.auth.service import create_user
from app.core.errors import BusinessError
from app.core.notify import Notification
from app.domain.masterdata import service as md
from app.domain.masterdata.demo import seed_demo
from app.domain.masterdata.models import Asset, Item, Layout
from app.domain.production import service as prod
from app.domain.production.models import PrepTask
from app.domain.sales import service as sales
from app.domain.sales.demo import seed_sales_demo
from app.domain.sales.models import Design

pytestmark = pytest.mark.db

BOX = "F001050002300"


@pytest.fixture
def demo(db: Session) -> Session:
    seed_demo(db)
    seed_sales_demo(db)
    return db


def _item(db: Session, code: str) -> Item:
    it = db.scalar(select(Item).where(Item.code == code))
    assert it is not None
    return it


def _first_design(db: Session) -> Design:
    d = db.scalar(select(Design).where(Design.code == f"{BOX}-D01-00"))
    assert d is not None
    return d


def _layout(db: Session) -> Layout:
    lay = db.scalar(select(Layout).where(Layout.code == "L00105001201"))
    assert lay is not None
    return lay


def test_design_versions_vendor_and_internal(demo: Session) -> None:
    d = _first_design(demo)
    assert d.ver_label == "D01-00"
    edit = sales.new_design_version(demo, d, "문구 수정")
    assert edit.code == f"{BOX}-D01-01" and edit.ver_label == "D01-01"
    vendor = sales.new_design_version(demo, edit, "고객 새 데이터", kind="vendor")
    assert vendor.code == f"{BOX}-D02-00"
    # 같은 업체 데이터의 내부 수정은 그 앞자리에서 이어진다
    assert sales.next_design_ver(demo, vendor, "internal") == (2, 1)
    with pytest.raises(BusinessError, match="버전 구분"):
        sales.next_design_ver(demo, vendor, "nope")


def test_output_data_and_cip(demo: Session) -> None:
    box = _item(demo, BOX)
    d = _first_design(demo)
    lay = _layout(demo)
    sales.update_output_data(demo, d, {"proof_no": " P-2612-01 ", "spot_data": "PANTONE 186C"})
    assert d.proof_no == "P-2612-01"
    assert lay in sales.design_layouts(demo, d)
    row = sales.save_cip(demo, d, lay.id, "CIP3 A면")
    assert sales.save_cip(demo, d, lay.id, "CIP3 B면") is row  # 합판 구성 × 버전마다 한 줄
    with pytest.raises(BusinessError, match="합판 구성이 아니에요"):
        sales.save_cip(demo, d, -1, "x")

    box.base_layout_id = lay.id
    out = sales.item_output_data(demo, box)  # 품목마스터: 최신 버전 × 기준 합판 구성
    assert out.design is d and out.cip is row and out.other_layouts == 0
    assert row.data == "CIP3 B면"


def test_asset_id_and_mgmt_no(demo: Session) -> None:
    a = demo.scalar(select(Asset).where(Asset.code == "MD000012"))
    assert a is not None and a.mgmt_no == "A-01-012"
    new = md.create_asset(demo, {"kind": "MD", "name": "새 목형", "mgmt_no": "A-01-013"})
    assert new.code == "MD000013" and new.owner is None  # 소유 구분은 선택
    with pytest.raises(BusinessError):
        md.create_asset(demo, {"kind": "MD", "name": "겹침", "mgmt_no": "A-01-012"})
    with pytest.raises(BusinessError, match="구분과 맞지"):
        md.create_asset(demo, {"kind": "MP", "name": "x", "code": "MD000099"})

    md.update_asset(demo, a, {"mgmt_no": "B-02-001"}, "선반 이동")
    log = md.asset_number_log(demo, a.id)
    assert [(r.mgmt_no, r.reason) for r in log] == [("A-01-012", "선반 이동")]
    assert md.find_assets(demo, "A-01-012") == [a]  # 예전 관리번호로도 찾는다
    assert md.find_assets(demo, "B-02-001") == [a]
    # 폐기한 목형의 관리번호는 다시 쓸 수 있다
    md.update_asset(demo, a, {"status": "disposed"})
    again = md.create_asset(demo, {"kind": "MD", "name": "재사용", "mgmt_no": "B-02-001"})
    assert again.mgmt_no == "B-02-001"
    assert a not in md.item_dies(demo, _item(demo, BOX))


def test_resin_plate_blocks_duplicate_and_notifies(demo: Session) -> None:
    lay = _layout(demo)
    plate = ("design", "design_plate")
    plate_user = create_user(demo, "resin-plate", "박수지", "pw-123456!", roles=plate)
    designer = create_user(demo, "resin-design", "디자인", "pw-123456!", roles=("design",))
    sales_user = create_user(demo, "resin-sales", "영업", "pw-123456!", roles=("sales",))
    other_plate = create_user(demo, "resin-plate2", "박수지2", "pw-123456!", roles=plate)
    t1 = PrepTask(code="L-T-PP05-1", layout_id=lay.id, task_code="PP05", status="open")
    t2 = PrepTask(code="L-T-PP05-2", layout_id=lay.id, task_code="PP05", status="open")
    demo.add_all([t1, t2])
    demo.flush()
    prod.set_prep_status(demo, t1, "working")
    notes = demo.scalars(
        select(Notification).where(
            Notification.entity == "prep_task", Notification.entity_id == t1.id
        )
    ).all()
    # 수지판은 박·수지판 발주 역할 (12/17): 그 역할자에게 알리고, 디자인실·영업은 빠졌다
    got = {n.recipient_user_id for n in notes}
    assert {plate_user.id, other_plate.id} <= got
    assert designer.id not in got and sales_user.id not in got
    with pytest.raises(BusinessError, match="이미 발주"):
        prod.set_prep_status(demo, t2, "working")


def test_rename_confirmed_item_needs_permission(demo: Session) -> None:
    box = _item(demo, BOX)
    if box.status != "confirmed":
        md.confirm_item(demo, box)
    with pytest.raises(BusinessError, match="권한자만"):
        md.update_item(demo, box, {"name": "새 이름"}, can_rename=False)
    md.update_item(demo, box, {"name": "새 이름"}, can_rename=True)
    assert box.name == "새 이름"
    # 같은 고객 안 다른 품목과 이름이 겹치면 안 된다
    other = Item(
        category="F",
        code="F001050099900",
        name="다른 상자",
        customer_id=box.customer_id,
        serial=999,
        revision=0,
        base_unit=box.base_unit,
        production_type=box.production_type,
    )
    demo.add(other)
    demo.flush()
    with pytest.raises(BusinessError, match="같은 품목명"):
        md.update_item(demo, other, {"name": "새 이름"})

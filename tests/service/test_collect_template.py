"""기준정보 수집 템플릿(plan/…xlsx)이 프로그램의 업로드 양식과 어긋나지 않는지 확인한다 (12/20).

담당자가 채운 칸을 그대로 옮겨 올리므로 칸 이름이 같아야 하고, 예시 행도 실제로 등록돼야 한다.
"""

from pathlib import Path
from typing import Any

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

import app.core.models  # noqa: F401
from app.core.auth.service import create_user
from app.domain.masterdata.models import (
    Asset,
    Customer,
    CustomerAddress,
    CustomerManager,
    Item,
    Location,
    SheetPrice,
    Warehouse,
)
from app.web.erp.masters.excel import Row, run_import
from app.web.erp.masters.specs import SPECS

PATH = Path(__file__).parents[2] / "plan" / "ERP 기준정보 수집 템플릿.xlsx"
HEADER, FIRST = 4, 5

# 업로드 양식에 없는 칸: 나누거나 자동으로 나오거나 프로젝트팀이 화면에서 넣는다
EXTRA = {
    "원지단가표": {"원지코드(자동)", "품목명"},
    "원단단가표": {"원단코드(자동)", "품목명"},
    "품목마스터": {"구분", "현행 공정 순서", "외주 공정과 외주처"},
    "부자재_부속품": {"구분"},
    "협력사_목록": {"담당 공정·자재", "이메일"},
    "고객_관리담당": {"비고"},
    "금형_판_마스터": {"구분"},
    # 판의 목형·판 연결은 금형을 올린 뒤 프로젝트팀이 판 화면에서 (12/25)
    "판_마스터": {"목형 관리번호", "박·형압판 관리번호", "수지판 관리번호"},
}
ITEM_RENAME = {"판 이름": "판 코드·이름"}  # 품목마스터는 판 이름으로 적는다
PLATES = ("박·형압판", "플렉소 수지판")
# (시트, 올릴 양식, 구분 값, 이름을 바꾸는 칸, 더 넣는 값). 순서 = 올리는 순서
Step = tuple[str, str, tuple[str, ...], dict[str, str], dict[str, Any]]
STEPS: list[Step] = [
    ("고객_목록", "customers", (), {}, {}),
    ("고객_담당", "customer-contacts", (), {}, {}),
    ("고객_납품주소", "customer-addresses", (), {}, {}),
    ("고객_계좌", "customer-accounts", (), {}, {}),
    ("고객_관리담당", "customer-managers", (), {}, {}),
    ("협력사_목록", "partners", (), {}, {}),
    ("인쇄기_설비", "equipment", (), {}, {}),
    ("원지단가표", "items-P", (), {"지종(원지)": "지종", "평량(원지)": "평량"}, {}),
    ("원단단가표", "items-S", (), {"지종(원단)": "지종", "골유형(원단)": "골유형"}, {}),
    ("원지단가표", "sheet-prices", (), {}, {"구분": "원지"}),
    ("원단단가표", "sheet-prices", (), {}, {"구분": "원단"}),
    ("사내공정단가", "process-rates", (), {}, {}),
    ("외주공정단가", "outsource-rates", (), {}, {}),
    ("목형_판_단가", "die-rates", ("목형",), {}, {}),
    ("목형_판_단가", "plate-tool-rates", ("박·형압판", "수지판"), {}, {}),
    ("부자재_부속품", "items-R", ("부자재",), {}, {}),
    ("부자재_부속품", "items-A", ("부속품",), {}, {}),
    ("부자재_부속품", "material-prices", ("부자재",), {"품목명": "품목"}, {}),
    ("부자재_부속품", "accessory-prices", ("부속품",), {"품목명": "품목"}, {}),
    ("판_마스터", "plates", (), {}, {}),  # 판 먼저, 제품은 판 이름·조로 앉는다 (12/25)
    ("품목마스터", "items-F", ("완제품",), ITEM_RENAME, {}),
    ("품목마스터", "items-I", ("구성품",), ITEM_RENAME, {}),
    ("구성품", "components", (), {}, {}),
    ("금형_판_마스터", "assets", ("목형",), {}, {}),
    ("금형_판_마스터", "plate-assets", PLATES, {}, {}),
]


@pytest.fixture(scope="module")
def sheets() -> dict[str, list[dict[str, Any]]]:
    """시트 → 예시 행 (칸 이름 → 값)."""
    out: dict[str, list[dict[str, Any]]] = {}
    wb = load_workbook(PATH)
    for ws in wb.worksheets[1:-1]:  # 작성안내, 코드표 제외
        names = [str(c.value).removesuffix(" *") for c in ws[HEADER] if c.value]
        rows = [
            dict(zip(names, values, strict=False))
            for values in ws.iter_rows(min_row=FIRST, values_only=True)
        ]
        out[ws.title] = [r for r in rows if str(r.get("비고") or "").startswith("예시 행")]
    return out


def test_headers_match_upload_forms(sheets: dict[str, list[dict[str, Any]]]) -> None:
    for title in {s[0] for s in STEPS}:
        known: set[str] = set(EXTRA.get(title, ()))
        for sheet, key, _, rename, _ in STEPS:
            if sheet == title:
                back = {v: k for k, v in rename.items()}
                fields = SPECS[key].excel_fields
                known |= {back.get(f.label, f.label) for f in fields}
                known |= {a for f in fields for a in f.aliases}  # 예전 칸 이름 (12/25)
                required = {back.get(f.label, f.label) for f in fields if f.required and not f.auto}
                missing = required - set(sheets[title][0])
                assert missing <= {"구분"}, f"{title}: 업로드 필수 칸이 없음 {missing}"
        assert set(sheets[title][0]) <= known, title


def test_example_rows_register(db: Session, sheets: dict[str, list[dict[str, Any]]]) -> None:
    wh = db.scalar(select(Warehouse).where(Warehouse.code == "WH02"))
    if wh is None:
        wh = Warehouse(code="WH02", name="목형창고", kind="internal")
        db.add(wh)
        db.flush()
    db.add(Location(warehouse_id=wh.id, code="A01"))
    create_user(db, "example-manager", "김영업", "example-password-1")  # 관리 담당 예시
    db.flush()
    for sheet, key, kinds, rename, extra in STEPS:
        spec = SPECS[key]
        by_label = {f.label: f.name for f in spec.excel_fields}
        rows = []
        for n, src in enumerate(sheets[sheet], start=FIRST):
            kind = src.get("구분") or src.get("종류")
            if kinds and kind not in kinds:
                continue
            # 판배열은 판 구성을 만든 뒤에 잇는다
            src = {k: v for k, v in src.items() if k != "처음 만든 판 구성"}
            named = {rename.get(k, k): v for k, v in src.items()} | extra
            raw = {by_label[k]: v for k, v in named.items() if k in by_label}
            rows.append(Row(n, raw, list(raw.values())))
        assert rows, (sheet, key)
        errors = [r.error for r in run_import(db, spec, rows, {}) if r.error]
        assert not errors, (sheet, key, errors)

    box = db.scalars(select(Item).where(Item.name == "선물세트 박스")).one()
    assert box.coating == "CR_MATTE" and box.finishes == "GOLD, PRESS"  # 이름으로 적은 세부 공정
    assert (box.sheet_length, box.liner_length) == (788, 800)  # 원지·원단 규격은 따로
    # 판_마스터의 판에 품목마스터의 판 이름·조로 앉는다 (12/25)
    assert box.plate is not None and box.plate.name == "선물세트 박스"
    assert [(ll.item_id, ll.up) for ll in box.plate.lines] == [(box.id, 2)]
    pad = db.scalars(select(Item).where(Item.name == "선물세트 패드")).one()
    assert (
        pad.plate is not None and pad.plate.name == "선물세트 패드" and pad.plate.lines[0].up == 4
    )
    assert db.scalar(
        select(SheetPrice).where(SheetPrice.gsm == 350, SheetPrice.sheet_length == 788)
    )
    assert db.scalars(select(Asset).where(Asset.mgmt_no == "A-012")).one().kind == "MD"
    # 고객 하위 정보 (12/22): 마감일, 납품 주소 입고 조건, 관리 담당은 이름으로
    cust = db.scalars(select(Customer).where(Customer.name == "예시식품")).one()
    assert cust.closing_day == "end"
    q = select(CustomerAddress).where(CustomerAddress.customer_id == cust.id)
    place, addr = db.scalars(q.order_by(CustomerAddress.id)).all()  # 고객_목록 납품장소가 먼저
    assert (place.address, addr.kind) == ("(납품장소)", "1공장")
    assert (addr.forklift, addr.lunch_start, addr.receive_end) == ("yes", "12:00", "17:00")
    manager = db.scalars(
        select(CustomerManager).where(CustomerManager.customer_id == cust.id)
    ).one()
    assert manager.user.login == "example-manager"
    # 구성품 포장 방식 (12/25): 스티커는 별도 포장, 결합 공정 없음
    from app.domain.masterdata.models import ProductComponent

    comps = select(ProductComponent).where(ProductComponent.parent_item_id == box.id)
    kinds = {c.child.name: (c.packing, c.input_process_code) for c in db.scalars(comps)}
    assert kinds["예시 봉인 스티커"] == ("separate", None)
    assert kinds["선물세트 패드"][0] == "input" and kinds["선물세트 패드"][1]

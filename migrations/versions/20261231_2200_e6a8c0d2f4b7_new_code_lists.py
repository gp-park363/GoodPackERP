"""기준정보 코드 정리 (12/31, 가이드 3.1): 단위·골·박스 유형·지종·준비비·세부 공정

- 골 1자리는 F를 앞에: A0 → FA, B0 → FB … 원단 품목 코드(SK01E0 → SK01FE)와 단가도 함께.
- 새 코드를 넣고 이름을 맞춘다. 새 목록에 없는 옛 코드는 쓰는 곳이 없으면 지우고,
  있으면 「사용 안 함」으로 둔다 (유광·무광·UV 코팅과 실크는 어느 것으로 바꿀지 사람이 정해야 한다).
- 지종배합·협력사·단가는 마이그레이션이 아니라 `goodpackerp seed-base`가 넣는다.

Revision ID: e6a8c0d2f4b7
Revises: d5f7b9c1e3a6
Create Date: 2026-12-31 22:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e6a8c0d2f4b7"
down_revision: str | Sequence[str] | None = "d5f7b9c1e3a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UNITS = (("SHTE", "매×환산도수", 26), ("REAMC", "연×환산도수", 27))
SINGLE_FLUTES = "ABEFG"
CODES: dict[str, tuple[tuple[str, str], ...]] = {
    "flute": (
        ("FA", "A"), ("FB", "B"), ("FE", "E"), ("FF", "F"), ("FG", "G"),
        ("EB", "EB"), ("BB", "BB"), ("BA", "BA"),
    ),
    "paper_type": (
        ("SCB", "SC"), ("ABR", "AB라이트"), ("ART", "아트"), ("IV0", "IV"), ("BV0", "BV"),
        ("B00", "B"), ("KB0", "KB"), ("ALK", "알리킹"), ("CCP", "CCP"), ("BTP", "뷰티팩"),
        ("SNW", "스노우"), ("PAT", "편아트"), ("MOJ", "모조(백상)"),
    ),
    "box_type": (
        ("BT05", "A형"), ("BT03", "B형 - 엇갈린 맞뚜껑"), ("BT02", "B형 - 마주보는 맞뚜껑"),
        ("BT13", "B형 - 십자조립"), ("BT01", "B형 - 삼면접착"),
        ("BT04", "G형 (완전조립형/피자박스)"), ("BT07", "Y형 (상하짝박스)"), ("BT14", "패드"),
        ("BT99", "기타"),
    ),
    "prep_kind": (
        ("design", "디자인비"), ("die", "목형비"), ("plate", "박·수지판비"), ("film", "필름비"),
        ("jig", "치구비"), ("sample", "샘플비"), ("proof", "교정비"), ("etc", "기타"),
    ),
}  # fmt: skip
# 분류는 더하기만 한다
EXTRA_CODES = (("a_category", "ET", "기타", 60),)
DETAILS: dict[str, tuple[tuple[str, str], ...]] = {
    "OP01": (("OFFSET", "옵셋"), ("FLEXO", "수지인쇄 (플렉소)"), ("UV", "UV인쇄")),
    "OP02": (
        ("OPP_GLOSS", "유광라미"), ("OPP_MATTE", "무광라미"), ("WIN_LAMI", "창문라미"),
        ("VELVET", "벨벳라미"), ("CR_GLOSS", "유광CR"), ("CR_MATTE", "무광CR"),
        ("IR_GLOSS", "유광IR"), ("IR_MATTE", "무광IR"), ("OC", "OC"), ("HF", "고주파"),
        ("VARNISH", "기계코팅(바니쉬)"), ("UVO_ETCH", "UV 옵션 에칭"),
        ("UVO_GLOSS", "UV 옵션 유광"), ("UVO_MATTE", "UV 옵션 무광"),
    ),
    "OP03": (
        ("SILK_CLEAR", "실크(투명)"), ("SILK_SPOT", "실크(별색)"), ("GOLD", "금박"),
        ("SILVER", "은박"), ("COLOR", "색박"), ("HOLO", "홀로그램박"), ("FOIL_PRESS", "박+형압"),
        ("PRESS", "형압"), ("EMBOSS", "엠보"), ("ETCH", "에칭"), ("WINDOW", "창바리"),
    ),
    "OP05": (("PUNCH", "타공"),),
    "OP07": (
        ("M1", "단면"), ("M2", "2면"), ("M3", "3면"), ("M4", "4면"), ("HAND", "수접"),
        ("ETC", "기타"),
    ),
}  # fmt: skip

DEFAULTS = (("OP01", "OFFSET"), ("OP07", "M1"))

OLD_CODES: dict[str, tuple[tuple[str, str, int], ...]] = {
    "flute": (
        ("EF", "E골 편면", 10), ("ED", "E골 양면", 20), ("BD", "B골 양면", 30),
        ("AD", "A골 양면", 40), ("AB", "AB 이중골", 50),
    ),
    "paper_type": (
        ("MNL", "마닐라", 10), ("ART", "아트", 20), ("SCB", "SC보드", 30), ("GBD", "갱판지", 40),
    ),
    "box_type": (
        ("BT01", "삼면접착형", 10), ("BT02", "맞뚜껑", 20), ("BT03", "엇갈림뚜껑", 30),
        ("BT04", "완전조립형", 40), ("BT05", "A형", 50), ("BT06", "B형", 60), ("BT07", "Y형", 70),
        ("BT08", "키고리", 80), ("BT09", "손톱", 90), ("BT10", "손잡이형(플라스틱)", 100),
        ("BT11", "손잡이형(종이)", 110), ("BT12", "손잡이형(끈)", 120),
    ),
}  # fmt: skip
OLD_DETAILS = (
    ("OP01", "OFFSET", "오프셋", 10), ("OP01", "UV", "UV", 15), ("OP01", "FLEXO", "플렉소", 20),
    ("OP02", "GLOSS", "유광", 10), ("OP02", "MATTE", "무광", 20), ("OP02", "UV", "UV(전면)", 30),
    ("OP02", "SPOT_UV", "부분 UV", 40), ("OP02", "OPP_GLOSS", "OPP 유광", 50),
    ("OP02", "OPP_MATTE", "OPP 무광", 60), ("OP03", "SILK", "실크", 10), ("OP03", "GOLD", "금박", 20),
    ("OP03", "SILVER", "은박", 30), ("OP03", "COLOR", "색박", 40), ("OP03", "HOLO", "홀로그램박", 50),
    ("OP03", "PRESS", "형압", 60), ("OP03", "EMBOSS", "엠보싱", 70),
    ("OP03", "FOIL_PRESS", "박+형압", 80), ("OP07", "M1", "단면접착", 10),
    ("OP07", "M3", "삼면접착", 20),
)  # fmt: skip

# 코드표 종류 → 그 코드가 적힌 칸
CODE_COLUMNS = {
    "flute": (("item", "flute"), ("sheet_price", "flute")),
    "paper_type": (("item", "paper_type"), ("sheet_price", "paper_type")),
    "box_type": (("item", "box_type"),),
    "prep_kind": (("prep_fee", "kind"),),
}
DETAIL_TABLES = (
    "layout_tool", "asset", "process_rate", "routing_line", "job_routing", "work_order",
    "quote_option_process", "process_material",
)  # fmt: skip


def _run(sql: str, **params: object) -> None:
    op.execute(sa.text(sql).bindparams(**params))


def _put_code(type_: str, code: str, name: str, order: int) -> None:
    _run(
        "INSERT INTO code_value (type, code, name, sort_order, is_active) "
        "VALUES (:t, :c, :n, :o, true) ON CONFLICT (type, code) DO UPDATE "
        "SET name = :n, sort_order = :o, is_active = true, updated_at = now()",
        t=type_, c=code, n=name, o=order,
    )  # fmt: skip


def _put_detail(process: str, code: str, name: str, order: int, default: bool) -> None:
    # 공정이 없는 DB(빈 스키마)에는 넣지 않는다
    _run(
        "INSERT INTO process_detail (process_code, code, name, sort_order, is_default, is_active) "
        "SELECT p.code, :c, :n, CAST(:o AS integer), CAST(:d AS boolean), true "
        "FROM process p WHERE p.code = :p "
        "ON CONFLICT (process_code, code) DO UPDATE "
        "SET name = :n, sort_order = CAST(:o AS integer), is_active = true, updated_at = now()",
        p=process, c=code, n=name, o=order, d=default,
    )  # fmt: skip


def _drop_codes(type_: str, keep: Sequence[str]) -> None:
    """목록에 없는 코드: 쓰는 곳이 없으면 지우고, 있으면 사용 안 함."""
    used = " OR ".join(
        f"EXISTS (SELECT 1 FROM {t} x WHERE x.{c} = v.code)" for t, c in CODE_COLUMNS[type_]
    )
    names = ", ".join(f"'{k}'" for k in keep)
    where = f"v.type = '{type_}' AND v.code NOT IN ({names})"
    op.execute(f"DELETE FROM code_value v WHERE {where} AND NOT ({used})")
    op.execute(f"UPDATE code_value v SET is_active = false WHERE {where}")


def _drop_details(keep: Sequence[tuple[str, str]]) -> None:
    used = " OR ".join(
        f"EXISTS (SELECT 1 FROM {t} x WHERE x.process_detail_id = d.id)" for t in DETAIL_TABLES
    )
    # 판의 코팅·후가공은 코드를 글자로 적는다 ("MATTE, SPOT_UV")
    used += (
        " OR EXISTS (SELECT 1 FROM layout l WHERE d.code = ANY (string_to_array("
        "replace(CASE d.process_code WHEN 'OP02' THEN l.coating WHEN 'OP03' THEN l.finishes END, "
        "' ', ''), ',')))"
    )
    names = ", ".join(f"('{p}', '{c}')" for p, c in keep)
    procs = ", ".join(sorted({f"'{p}'" for p, _ in keep}))
    where = f"d.process_code IN ({procs}) AND (d.process_code, d.code) NOT IN ({names})"
    op.execute(f"DELETE FROM process_detail d WHERE {where} AND NOT ({used})")
    op.execute(f"UPDATE process_detail d SET is_active = false, is_default = false WHERE {where}")


def _move_flute(old: str, new: str) -> None:
    """골 코드 바꾸기: 원단 품목 코드도 함께 (SK01E0 → SK01FE). 품목 연결은 id라 그대로다."""
    _run(
        "UPDATE item SET code = 'S' || mix || CAST(:n AS text), flute = :n "
        "WHERE category = 'S' AND flute = :o AND code = 'S' || mix || CAST(:o AS text)",
        o=old, n=new,
    )  # fmt: skip
    _run("UPDATE item SET flute = :n WHERE flute = :o", o=old, n=new)
    _run("UPDATE sheet_price SET flute = :n WHERE flute = :o", o=old, n=new)
    _run(
        "UPDATE process_rate SET flutes = array_to_string(array_replace("
        "string_to_array(replace(flutes, ' ', ''), ','), CAST(:o AS text), CAST(:n AS text)), ',') "
        "WHERE CAST(:o AS text) = ANY (string_to_array(replace(flutes, ' ', ''), ','))",
        o=old, n=new,
    )  # fmt: skip


def upgrade() -> None:
    for code, name, order in UNITS:
        _run(
            "INSERT INTO unit (code, name, description, decimals, sort_order, is_active) "
            "VALUES (:c, :n, '공정 단가 기준', 0, :o, true) ON CONFLICT (code) DO NOTHING",
            c=code, n=name, o=order,
        )  # fmt: skip
    for ch in SINGLE_FLUTES:
        _move_flute(f"{ch}0", f"F{ch}")
    for type_, rows in CODES.items():
        for i, (code, name) in enumerate(rows, 1):
            _put_code(type_, code, name, i * 10)
        _drop_codes(type_, [c for c, _ in rows])
    # 처음 넣은 예시 이름. 겹 수(편면·양면)를 이름으로 세므로 맞춘다
    op.execute(
        "UPDATE code_value SET name = 'K.B' WHERE type = 'mix' AND code = 'K01' "
        "AND name LIKE '배합 K01%'"
    )
    for type_, code, name, order in EXTRA_CODES:
        _put_code(type_, code, name, order)
    for proc, details in DETAILS.items():
        for i, (code, name) in enumerate(details, 1):
            _put_detail(proc, code, name, i * 10, default=(proc, code) in DEFAULTS)
    _drop_details([(p, c) for p, rows in DETAILS.items() for c, _ in rows])


def downgrade() -> None:
    for ch in SINGLE_FLUTES:
        _run(
            "INSERT INTO code_value (type, code, name, sort_order, is_active) "
            "VALUES ('flute', :c, :n, 0, true) ON CONFLICT (type, code) DO NOTHING",
            c=f"{ch}0", n=ch,
        )  # fmt: skip
        _move_flute(f"F{ch}", f"{ch}0")
    for type_, rows in OLD_CODES.items():
        for code, name, order in rows:
            _put_code(type_, code, name, order)
    for proc, code, name, order in OLD_DETAILS:
        _put_detail(proc, code, name, order, default=False)
    old_types = {t: [c for c, _, _ in rows] for t, rows in OLD_CODES.items()}
    old_types["flute"] += [f"{ch}0" for ch in SINGLE_FLUTES] + ["EB", "BB", "BA"]
    old_types["paper_type"] += ["ABR"]
    old_types["prep_kind"] = ["design", "die", "plate", "sample", "proof", "etc"]
    for type_, keep in old_types.items():
        _drop_codes(type_, keep)
    _drop_details([(p, c) for p, c, _, _ in OLD_DETAILS])
    op.execute(
        "DELETE FROM process_detail d WHERE process_code = 'OP05' AND code = 'PUNCH' AND NOT ("
        + " OR ".join(
            f"EXISTS (SELECT 1 FROM {t} x WHERE x.process_detail_id = d.id)" for t in DETAIL_TABLES
        )
        + ")"
    )
    # 새 단위로 넣은 단가가 있으면 단위는 남긴다
    for code, _, _ in UNITS:
        _run(
            "DELETE FROM unit WHERE code = :c "
            "AND NOT EXISTS (SELECT 1 FROM process_rate WHERE unit_code = :c)",
            c=code,
        )

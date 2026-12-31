"""기준정보 규칙: 분류별 필수 칸, 미완 판정, 표시 이름.

작성 기준(기준정보 분석 4장)은 판정 회의 전 '안'이다. 바뀌면 이 파일의 표만 고친다.
- CODE_FIELDS: 코드를 만드는 데 꼭 필요한 칸 (없으면 등록 불가)
- REQUIRED_FIELDS: 설계서 3.4 필수 칸. 비어 있으면 등록은 되고 '미완'으로 표시 (J4·J25)
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any

CATEGORIES: dict[str, str] = {
    "F": "완제품",
    "I": "구성품",
    "P": "원지",
    "S": "원단",
    "R": "부자재",
    "A": "부속품",
}

DEFAULT_UNIT: dict[str, str | None] = {
    "P": "SHT",
    "S": "SHT",
    "R": None,  # kg / EA / 장 → 입력
    "A": "EA",
    "I": "EA",
    "F": "EA",
}

FIELD_LABELS: dict[str, str] = {
    "note": "기본 비고",  # 품목·판 비고 탭의 기본 비고 (12/26)
    "name": "품목명",
    "base_unit": "기준 단위",
    "customer_id": "고객사",
    "paper_type": "지종",
    "gsm": "평량",
    "flute": "골유형",
    "mix": "지종(원단)",
    "sheet_length": "시트 장",
    "sheet_width": "시트 폭",
    "liner_length": "합지 원단 장",
    "liner_width": "합지 원단 폭",
    "sub_category": "분류",
    "procurement": "조달 구분",
    "length": "장(박스 규격)",
    "width": "폭(박스 규격)",
    "height": "고(박스 규격)",
    "blank_length": "칼사이즈 장",
    "blank_width": "칼사이즈 폭",
    "print_method": "인쇄 방식",
    "front_colors": "앞면 도수",
    "front_spot": "앞면 별색",
    "back_colors": "뒷면 도수",
    "back_spot": "뒷면 별색",
    "base_sheet_item_id": "기준 원지·원단",
    "base_liner_item_id": "합지 원단",
    "paper_item_id": "원지",
    "board_item_id": "원단",
    "paper_length": "원지 규격 장",
    "paper_width": "원지 규격 폭",
    "board_length": "원단 규격 장",
    "board_width": "원단 규격 폭",
    "base_layout_id": "기준 판 구성",
    "sellable": "판매 가능",
    "pallet_bundles": "파렛트당 박스 수",
    "bundle_qty": "박스당 개수",
    "base_pallet_id": "기준 파렛트",
    "production_type": "원지·원단",
    "sabari": "싸바리",
    "coating": "코팅",
    "finishes": "후가공",
    "board_spec": "싸바리 보드 사양",
    "board_supply": "보드 조달",
    "resin_plate_supply": "수지판 조달",
    "routing": "기본 공정",
    "routing_detail": "세부 공정",
    "routing_partner": "공정 외주처",
    "routing_last": "마지막 공정 (탈지·접착·조립·싸바리)",
}

CODE_FIELDS: dict[str, tuple[str, ...]] = {
    "P": ("name", "paper_type", "gsm"),
    "S": ("name", "mix", "flute"),
    "R": ("name", "sub_category", "base_unit"),
    "A": ("name", "sub_category"),
    "I": ("name", "customer_id"),
    "F": ("name", "customer_id"),
}

# 코드에 들어가 바뀌면 다른 품목이 되는 칸 (수정 불가, 리비전 또는 새 품목)
CODE_LOCKED: dict[str, tuple[str, ...]] = {
    "P": ("paper_type", "gsm"),
    "S": ("mix", "flute"),
    "R": ("sub_category",),
    "A": ("sub_category",),
    "I": ("customer_id",),
    "F": ("customer_id", "procurement"),  # 생산 ↔ 구매 전환은 새 품목 (변경 검토 2.2)
}

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "F": (
        "production_type",
        "length",
        "width",
        "height",
        "print_method",
        "bundle_qty",
    ),
    "I": ("procurement", "print_method"),
    "P": (),
    "S": (),
    "R": (),
    "A": (),
}

# 코드표 종류 (code_value.type)
CODE_TYPES: dict[str, str] = {
    "paper_type": "지종",
    "flute": "골유형",
    "mix": "지종(원단)",
    "r_category": "부자재 분류",
    "a_category": "부속품 분류",
    "asset_kind": "금형·판 구분",
    "equipment_kind": "설비 구분",
    "prep_kind": "준비비 항목",  # 12/26: 견적·발주서 준비비를 항목으로 골라 더한다
    "box_type": "박스 유형",  # 12/29: 견적 박스마다 하나 (삼면접착형·맞뚜껑 …)
}

# 코드표 값이 들어가는 번호 형식 자리 (번호 형식 scope, 형식 안 이름). 형식에 자리수가 있으면
# ({mix:3}) 코드표에 넣을 때 모자란 자리를 뒤에 0으로 채운다 (12/23)
CODE_NUMBER_FIELD: dict[str, tuple[str, str]] = {
    "paper_type": ("item.P", "paper"),
    "mix": ("item.S", "mix"),
    "flute": ("item.S", "flute"),
    "r_category": ("item.R", "category"),
    "a_category": ("item.A", "category"),
    "asset_kind": ("asset", "kind"),
    "equipment_kind": ("equipment", "kind"),
}

SINGLE_FLUTES = ("A", "B", "E", "F", "G")  # 한 글자 골: 코드는 F를 앞에 (12/31)

# 품목 칸 → 코드표 종류
FIELD_CODE_TYPE: dict[str, dict[str, str]] = {
    "P": {"paper_type": "paper_type"},
    "S": {"flute": "flute", "mix": "mix"},
    "R": {"sub_category": "r_category"},
    "A": {"sub_category": "a_category"},
    "F": {"box_type": "box_type"},  # 박스 유형 (12/29)
    "I": {"box_type": "box_type"},
}

PROCUREMENT = {"buy": "구매", "make": "제조", "mixed": "혼용"}  # 구성품
# 완제품 조달 (변경 검토 2.2): 구매는 페트 박스처럼 사서 파는 품목. 라우팅·판 구성이 없다
PROCUREMENT_F = {"make": "생산", "buy": "구매"}
PRINT_METHOD = {"offset": "옵셋", "uv": "UV", "flexo": "플렉소", "none": "무지"}
PRINTED = ("offset", "uv", "flexo")
# 원지·원단 조합 (v1.4 3.1, 변경 검토 2.2): 자재 칸과 기본 라우팅이 정해진다.
# 싸바리는 따로 고른다 (sabari). 박스 유형은 두지 않고 태그로 보여준다 (item_tags)
PRODUCTION_TYPE = {
    "paper": "원지만",
    "board": "원단만",
    "paper_board": "원지+원단",
}
# 조합별 기준 원지·원단 칸 분류 (base_sheet, base_liner). None = 쓰지 않음
PRODUCTION_SHEETS: dict[str, tuple[str | None, str | None]] = {
    "paper": ("P", None),  # 싸바리면 싸개지. 보드는 글자 사양
    "board": ("S", None),  # 원단 공급사가 시트 규격으로 재단
    "paper_board": ("P", "S"),  # 인쇄면 원지 + 합지 원단
}
# 품목 태그 (변경 검토 2.2): 손으로 붙이지 않고 속성에서 계산한다
TYPE_TAG = {"paper": "원지", "paper_board": "합지", "board": "골판지"}
SABARI_TAG, BUY_TAG = "싸바리", "구매"
TAGS = (*TYPE_TAG.values(), SABARI_TAG, BUY_TAG)
BOARD_SUPPLY = {"partner": "외주사 조달", "company": "사급"}
RESIN_PLATE_SUPPLY = {"company": "회사 공급", "partner": "외주사 직접"}
# 판형 (12/31) = 출력(OP00) 세부 공정 코드 DG·HL. 칼사이즈로 저절로 정한다 (calc/plate.py)
PRESS = {"dg": "대국전", "hl": "하드롱"}
PLATE_PROCESS = "OP00"
# ---- 견적 시트 (box_cals 이식, 12/31)
LAMI_DETAILS = ("OPP_GLOSS", "OPP_MATTE", "WIN_LAMI", "VELVET")  # 시트 여유가 커지는 코팅
UV_OPTIONS = {"UVO_ETCH": "에칭", "UVO_GLOSS": "유광", "UVO_MATTE": "무광"}
FINISH_BASIS = {"sheet": "통당", "ea": "박스당"}  # 직접 이름을 넣은 후가공
# 견적 시트에서 고르는 공정. 판비는 도수로 계산한다
QUOTE_PROCESSES = ("OP01", "OP02", "OP03", "OP04", "OP05", "OP07")
QUOTE_OTHERS = ("OP06", "OP09", "OP10")  # 켜고 끄는 공정: 탈지·싸바리·조립. 단가는 담당자가 넣는다
PAD_TYPE = "BT14"  # 박스 유형 「패드」
PAD_GRAIN = {"": "상관없음", "length": "장 방향", "width": "폭 방향"}
PAD_SOURCE = {"make": "제작", "buy": "구매"}  # 박스 속지
EXTRA_BASIS = {"ea": "개당", "sheet": "매당", "fixed": "고정", "pack": "카톤당"}
PART_BASIS = {k: v for k, v in EXTRA_BASIS.items() if k != "pack"}  # 부속. 카톤은 운송비에서
# 구성품 (v1.4 3.3): 한 단계. 속지·인서트(I)는 같은 판/별도 생산/구매, 부속품(A)은 구매
COMPONENT_SUPPLY = {"same_sheet": "같은 판", "make": "별도 생산", "buy": "구매"}
# 구성품 포장 방식 (12/24 결정 4): 공정 투입 = 결합 공정(접착·조립 등)에 넣어 같이 포장.
# 별도 포장 = 공정에 넣지 않음. 자체 생산 구성품은 탈지 뒤 따로 포장, 구매 부속품은 출하에서
# 같이 포장. 둘 다 완제품을 출하할 때 재고를 차감한다
COMPONENT_PACKING = {"input": "공정 투입", "separate": "별도 포장"}
COMPONENT_CATEGORIES = ("I", "A")
# 공정 원료비 기준 (v1.4 3.4)
MATERIAL_BASIS = {
    "plate": "판",
    "sheet": "매",
    "sheet_color": "매×도수",
    "m2": "㎡",
    "ea": "EA",
}
# 금형 단가 (12/17): 종류와 기준 수량. 목형 = 목형실, 박·형압판·수지판 = 영업
PREP_KIND = {"design": "디자인비", "die": "목형비", "plate": "박·수지판비"}
TOOLING_KIND = {"die": "목형", "foil": "박·형압판", "resin": "수지판"}
TOOLING_OF_TASK = {"PP03": "die", "PP04": "foil", "PP05": "resin"}
TOOLING_BASIS = {"fixed": "건당", "area": "시트 ㎡", "area_color": "시트 ㎡ × 도수"}
# 품목 상태는 사용 / 사용 안 함 (Item.is_active). 등록하면 바로 사용한다 ([확인] 단계 없앰, 12/21)
ITEM_USE = {"on": "사용", "off": "사용 안 함"}
# 판 구성 = 시트 한 장에 앉힌 것 전체 (12/21 용어 정리). 독판 = 품목 한 가지 (조 수는 상관없음),
# 합판 = 서로 다른 품목 둘 이상 (박스 + 패딩 포함). 앉힌 품목 수로 정해진다 (service.recalc_layout)
LAYOUT_TYPE = {"single": "독판", "mixed": "합판"}
# 합판할 제품끼리 같아야 하는 공정: 이 공정(탈지)까지. 그 뒤(접착·조립·포장)는 달라도 된다 (12/14)
LAYOUT_SAME_UNTIL = "OP06"
# 포장은 공정이 아니다 (12/23): 마지막 공정 실적에서 포장 정보를 넣는다. 마지막 공정은 이 중 하나
PACK_PROCESS = "OP08"
LAST_PROCESSES = {"OP06": "탈지", "OP07": "접착", "OP10": "조립", "OP09": "싸바리"}
LAYOUT_STATUS = {
    "draft": "작성",
    "confirmed": "확정",
    "stopped": "중지",
}
PARTNER_KIND = {
    "supply": "공급",
    "outsource": "외주",
    "both": "겸업",
    "design": "디자인 (고객 디자인팀)",
}
SUPPLIER_KINDS = ("supply", "both")
# 고객 세금형태 (12/14): 거래명세서 부가세율
TAX_TYPE = {"taxable": "과세", "zero": "영세", "exempt": "면세"}
# 고객 마감일 (12/21 기준정보 회의)
CLOSING_DAY = {"25": "25일 마감", "end": "말일 마감"}
FORKLIFT = {"yes": "있음", "no": "없음"}  # 납품 주소의 지게차 유무
TAX_RATE = {"taxable": 10, "zero": 0, "exempt": 0}  # %
# 박·수지판 대장 (12/17, 영업): 박·형압판·플렉소 수지판. 목형(MD)은 목형 대장
PLATE_ASSET_KIND = {"MT": "박·형압판", "MP": "플렉소 수지판"}
ASSET_OWNER = {"company": "회사", "customer": "고객"}
ASSET_STATUS = {"active": "사용", "repair": "수리", "disposed": "폐기"}


def hhmm(raw: Any) -> str | None:
    """시각 입력: '9' · '9:00' · '0900' · 엑셀 시각 셀 → '09:00'. 비면 None, 틀리면 ValueError."""
    if isinstance(raw, time | datetime):
        return raw.strftime("%H:%M")
    s = str(raw or "").replace(" ", "")
    if not s:
        return None
    if ":" in s:
        h, _, m = s.partition(":")
    elif len(s) > 2:
        h, m = s[:-2], s[-2:]
    else:
        h, m = s, "0"
    if not (h.isdigit() and m.isdigit() and int(h) < 24 and int(m) < 60):
        raise ValueError(s)
    return f"{int(h):02d}:{int(m):02d}"


@dataclass(frozen=True)
class RoutingState:
    has_lines: bool
    missing_detail: bool
    missing_partner: bool = False
    bad_last: bool = False  # 마지막 공정이 탈지·접착·조립·싸바리가 아님, 포장 줄이 있음 (12/23)


def missing_fields(category: str, values: dict[str, object], routing: RoutingState) -> list[str]:
    """비어 있는 필수 칸의 이름 목록 (미완 표시용)."""
    bought = is_bought(category, values)
    # 구매품(구매 제품·구매 구성품)은 판이 없어 판 사양(생산 타입·인쇄 방식)을 보지 않는다 (12/24)
    no_plate = bought or (category == "I" and values.get("procurement") == "buy")
    skip = ("production_type", "print_method") if no_plate else ()
    missing = [
        f for f in REQUIRED_FIELDS[category] if f not in skip and values.get(f) in (None, "")
    ]
    printed = category in ("F", "I") and values.get("print_method") in PRINTED
    if printed and values.get("front_colors") in (None, ""):
        missing.append("front_colors")
    makes = category == "I" and values.get("procurement") in ("make", "mixed")
    if makes and values.get("production_type") in (None, ""):
        missing.append("production_type")
    needs_routing = (category == "F" and not bought) or (
        category == "I" and values.get("procurement") in ("make", "mixed")
    )
    if needs_routing:
        if not routing.has_lines:
            missing.append("routing")
        elif routing.missing_detail:
            missing.append("routing_detail")
        if routing.has_lines and routing.missing_partner:
            missing.append("routing_partner")
        if routing.has_lines and routing.bad_last:
            missing.append("routing_last")
    return missing


def is_bought(category: str, values: Mapping[str, object]) -> bool:
    """구매해서 파는 완제품 (라우팅·판 구성·생산 오더 없음)."""
    return category == "F" and values.get("procurement") == "buy"


def item_tags(category: str, values: Mapping[str, object]) -> list[str]:
    """품목 태그: 원지만 → 원지, 원지+원단 → 합지, 원단만 → 골판지, + 싸바리, + 구매."""
    if category not in ("F", "I"):
        return []
    tags = []
    if (t := TYPE_TAG.get(str(values.get("production_type")))) is not None:
        tags.append(t)
    if values.get("sabari"):
        tags.append(SABARI_TAG)
    if values.get("procurement") == "buy":
        tags.append(BUY_TAG)
    return tags


def tags_of(item: object) -> list[str]:
    """품목 객체의 태그 (화면 표시용)."""
    values = {k: getattr(item, k, None) for k in ("production_type", "sabari", "procurement")}
    return item_tags(str(getattr(item, "category", "")), values)


def production_type_of(has_paper: bool, has_board: bool) -> str | None:
    """원지·원단 선택 → 조합 (12/14): 원지만 → 원지, 원단만 → 원단, 둘 다 → 원지+원단."""
    if has_paper and has_board:
        return "paper_board"
    if has_paper:
        return "paper"
    if has_board:
        return "board"
    return None


def routing_key(production_type: str | None, sabari: bool) -> str | None:
    """표준 라우팅을 고르는 키: 'paper', 'paper_board', 'board', 'paper+sabari' …"""
    if not production_type:
        return None
    return f"{production_type}+sabari" if sabari else production_type


def labels(fields: Iterable[str]) -> str:
    return ", ".join(FIELD_LABELS.get(f, f) for f in fields)


# ---------------------------------------------------------------- 사양 차수 (설계 v1.4 3.2)
# 완제품·구성품에서 이 칸이 바뀌면 사양 차수를 올린다. 칸 → 영향받는 곳 (화면 표시용)
SPEC_FIELDS: dict[str, tuple[str, ...]] = {
    "name": (),
    "procurement": ("견적",),
    "sellable": (),
    "length": ("디자인", "판 구성·목형", "견적"),
    "width": ("디자인", "판 구성·목형", "견적"),
    "height": ("디자인", "판 구성·목형", "견적"),
    "box_type": ("판 구성·목형", "견적"),  # 12/29 견적 박스
    "blank_length": ("판 구성·목형",),
    "blank_width": ("판 구성·목형",),
    "base_sheet_item_id": ("판 구성·목형", "선발주", "견적"),
    "base_liner_item_id": ("판 구성·목형", "선발주", "견적"),
    "sheet_length": ("판 구성·목형", "선발주", "견적"),
    "sheet_width": ("판 구성·목형", "선발주", "견적"),
    "liner_length": ("판 구성·목형", "선발주", "견적"),
    "liner_width": ("판 구성·목형", "선발주", "견적"),
    "print_method": ("디자인", "견적"),
    "front_colors": ("디자인", "견적"),
    "front_spot": ("디자인", "견적"),
    "back_colors": ("디자인", "견적"),
    "back_spot": ("디자인", "견적"),
    "bundle_qty": ("출하",),
    "pallet_bundles": ("출하",),
    "base_layout_id": ("판 구성·목형", "견적"),
    "production_type": ("디자인", "판 구성·목형", "선발주", "견적"),
    "sabari": ("판 구성·목형", "견적"),
    "coating": ("디자인", "견적"),
    "finishes": ("디자인", "판 구성·목형", "견적"),
    "finish_design": ("디자인",),  # 제품의 후가공 디자인 정보 (12/24, 디자인 확인)
    "board_spec": ("견적",),
    "board_supply": ("견적",),
    "resin_plate_supply": ("견적",),
}
SPEC_CATEGORIES = ("F", "I")
# 인쇄 사양: 영업 요청, 디자인부 확정 (v1.4 3.2)
PRINT_FIELDS = ("print_method", "front_colors", "front_spot", "back_colors", "back_spot")
# 칼사이즈: 영업·목형실 입력, 목형실이 목형 확정 (12/14)
BLANK_FIELDS = ("blank_length", "blank_width")
# 확정 묶음 (12/25): 디자인실·목형실이 확정한 칸. 묶음별 잠금은 없앴다 — Job 전에는 누구나
# 고치고, 이 칸이 바뀌면 확정이 풀려 맡은 부서에 다시 확정하라고 알린다. Job 뒤에는 리비전.
# 그룹 → (담당, 확정 이름, 확정하는 칸, 확정 화면)
CONFIRM_GROUPS: dict[str, tuple[str, str, tuple[str, ...], str]] = {
    "print": (
        "디자인실",
        "인쇄 사양 확정",
        (*PRINT_FIELDS, "coating", "finishes"),
        "/design/print/",
    ),
    "blank": (
        "목형실",
        "칼사이즈 확정",
        (
            *BLANK_FIELDS,
            "length",
            "width",
            "height",
            "production_type",
            "base_sheet_item_id",
            "base_liner_item_id",
            "sheet_length",
            "sheet_width",
            "liner_length",
            "liner_width",
            "sabari",
        ),
        "/design/blanks/",
    ),
}
# mm 소수 2자리 칸 (12/14)
SIZE_FIELDS = ("length", "width", "height", *BLANK_FIELDS)
SPEC_REASON_KIND = {"customer": "고객 요청", "internal": "내부 검토", "design": "디자인부"}

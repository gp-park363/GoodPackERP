"""기준정보 규칙: 분류별 필수 칸, 미완 판정, 표시 이름.

작성 기준(기준정보 분석 4장)은 판정 회의 전 '안'이다. 바뀌면 이 파일의 표만 고친다.
- CODE_FIELDS: 코드를 만드는 데 꼭 필요한 칸 (없으면 등록 불가)
- REQUIRED_FIELDS: 설계서 3.4 필수 칸. 비어 있으면 등록은 되고 '미완'으로 표시 (J4·J25)
"""

from collections.abc import Iterable
from dataclasses import dataclass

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
    "name": "품목명",
    "base_unit": "기준 단위",
    "customer_id": "고객사",
    "paper_type": "지종",
    "gsm": "평량",
    "flute": "골종류",
    "mix": "지종배합",
    "sheet_length": "장",
    "sheet_width": "폭",
    "sub_category": "분류",
    "structure": "지기구조",
    "procurement": "조달 구분",
    "length": "장(내치수)",
    "width": "폭(내치수)",
    "height": "고(내치수)",
    "blank_length": "전개도 장",
    "blank_width": "전개도 폭",
    "blank_area": "전개 면적",
    "print_method": "인쇄 방식",
    "front_colors": "앞면 도수",
    "front_spot": "앞면 별색",
    "back_colors": "뒷면 도수",
    "back_spot": "뒷면 별색",
    "base_sheet_item_id": "기준 원지·원단",
    "base_liner_item_id": "합지 원단",
    "base_layout_id": "기준 합판 구성",
    "sellable": "판매 가능",
    "pallet_bundles": "파레트 적재수",
    "bundle_qty": "결속단위",
    "routing": "기본 라우팅",
    "routing_detail": "라우팅 세부 공정",
}

CODE_FIELDS: dict[str, tuple[str, ...]] = {
    "P": ("name", "paper_type", "gsm", "sheet_length", "sheet_width"),
    "S": ("name", "flute", "mix", "sheet_length", "sheet_width"),
    "R": ("name", "sub_category", "base_unit"),
    "A": ("name", "sub_category"),
    "I": ("name", "customer_id"),
    "F": ("name", "customer_id", "structure"),
}

# 코드에 들어가 바뀌면 다른 품목이 되는 칸 (수정 불가, 리비전 또는 새 품목)
CODE_LOCKED: dict[str, tuple[str, ...]] = {
    "P": ("paper_type", "gsm", "sheet_length", "sheet_width"),
    "S": ("flute", "mix", "sheet_length", "sheet_width"),
    "R": ("sub_category",),
    "A": ("sub_category",),
    "I": ("customer_id",),
    "F": ("customer_id", "structure"),
}

REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "F": (
        "length",
        "width",
        "height",
        "blank_length",
        "blank_width",
        "blank_area",
        "print_method",
        "bundle_qty",
    ),
    "I": ("procurement", "blank_length", "blank_width", "blank_area", "print_method"),
    "P": (),
    "S": (),
    "R": (),
    "A": (),
}

# 코드표 종류 (code_value.type)
CODE_TYPES: dict[str, str] = {
    "paper_type": "지종",
    "flute": "골종류",
    "mix": "지종배합",
    "structure": "지기구조",
    "r_category": "부자재 분류",
    "a_category": "부속품 분류",
    "asset_kind": "금형·판 구분",
}

# 품목 칸 → 코드표 종류
FIELD_CODE_TYPE: dict[str, dict[str, str]] = {
    "P": {"paper_type": "paper_type"},
    "S": {"flute": "flute", "mix": "mix"},
    "R": {"sub_category": "r_category"},
    "A": {"sub_category": "a_category"},
    "F": {"structure": "structure"},
    "I": {},
}

PROCUREMENT = {"buy": "구매", "make": "제조", "mixed": "혼용"}
PRINT_METHOD = {"offset": "오프셋", "flexo": "플렉소", "none": "무지"}
MATERIAL_KIND = {"sheet": "시트 자재", "general": "일반 자재", "component": "구성품"}
# BOM 자재 구분별 하위 품목 분류 (설계서 4.2)
MATERIAL_KIND_CATEGORIES = {"sheet": {"P", "S"}, "general": {"R", "A"}, "component": {"I", "A"}}
ITEM_STATUS = {"draft": "작성", "confirmed": "확인"}
LAYOUT_TYPE = {"single": "단독(1UP)", "multi": "다면취", "mixed": "이종 혼재", "set": "세트"}
LAYOUT_STATUS = {
    "draft": "작성",
    "pending": "생산 확인 대기",
    "confirmed": "확정",
    "stopped": "중지",
}
PARTNER_KIND = {"supply": "공급", "outsource": "외주", "both": "겸업"}
ASSET_OWNER = {"company": "회사", "customer": "고객"}
ASSET_STATUS = {"active": "사용", "repair": "수리", "disposed": "폐기"}


@dataclass(frozen=True)
class RoutingState:
    has_lines: bool
    missing_detail: bool


def missing_fields(category: str, values: dict[str, object], routing: RoutingState) -> list[str]:
    """비어 있는 필수 칸의 이름 목록 (미완 표시용)."""
    missing = [f for f in REQUIRED_FIELDS[category] if values.get(f) in (None, "")]
    printed = category in ("F", "I") and values.get("print_method") in ("offset", "flexo")
    if printed and values.get("front_colors") in (None, ""):
        missing.append("front_colors")
    needs_routing = category == "F" or (
        category == "I" and values.get("procurement") in ("make", "mixed")
    )
    if needs_routing:
        if not routing.has_lines:
            missing.append("routing")
        elif routing.missing_detail:
            missing.append("routing_detail")
    return missing


def labels(fields: Iterable[str]) -> str:
    return ", ".join(FIELD_LABELS.get(f, f) for f in fields)


# ---------------------------------------------------------------- 사양 차수 (설계 v1.4 3.2)
# 완제품·구성품에서 이 칸이 바뀌면 사양 차수를 올린다. 칸 → 영향받는 곳 (화면 표시용)
SPEC_FIELDS: dict[str, tuple[str, ...]] = {
    "name": (),
    "structure": ("디자인", "합판·목형", "견적"),
    "procurement": ("견적",),
    "sellable": (),
    "length": ("디자인", "합판·목형", "견적"),
    "width": ("디자인", "합판·목형", "견적"),
    "height": ("디자인", "합판·목형", "견적"),
    "blank_length": ("디자인", "합판·목형", "견적"),
    "blank_width": ("디자인", "합판·목형", "견적"),
    "blank_area": ("합판·목형", "견적"),
    "base_sheet_item_id": ("합판·목형", "선발주", "견적"),
    "base_liner_item_id": ("합판·목형", "선발주", "견적"),
    "print_method": ("디자인", "견적"),
    "front_colors": ("디자인", "견적"),
    "front_spot": ("디자인", "견적"),
    "back_colors": ("디자인", "견적"),
    "back_spot": ("디자인", "견적"),
    "bundle_qty": ("출하",),
    "pallet_bundles": ("출하",),
    "base_layout_id": ("합판·목형", "견적"),
}
SPEC_CATEGORIES = ("F", "I")
SPEC_REASON_KIND = {"customer": "고객 요청", "internal": "내부 검토", "design": "디자인부"}

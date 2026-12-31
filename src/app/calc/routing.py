"""사양에서 라우팅 만들기 (설계 v1.4 3.3).

생산 타입 템플릿에 옵션 규칙을 더한다.

- 인쇄가 없으면(무지) 출력·인쇄를 뺀다.
- 출력은 사내 오프셋·UV 인쇄에만 넣는다 (12/31): 플렉소는 수지판(자산)이고, 인쇄가 외주면
  외주처가 판을 준비한다.
- 인쇄 세부 공정은 인쇄 방식: 오프셋 OFFSET / UV / 플렉소 FLEXO (12/17).
- 코팅을 고르면 코팅(OP02)에 그 세부 공정, 없으면 뺀다.
- 후가공은 고른 세부 공정마다 OP03 한 줄, 없으면 뺀다.
- 조립에 들어가는 구성품이 있으면 조립(OP10)을 끝에 넣는다.
- 포장(OP08)은 공정이 아니다 (12/23): 마지막 공정(탈지·접착·조립) 실적에서 포장 정보를 넣는다.
- 구성품(속지·인서트)은 Split 뒤 공정(접착·조립·포장)을 뺀다. 상위 제품 쪽에서 한다.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass

PLATE, PRINT, COATING, FINISH, ASSEMBLY, PACKING = "OP00", "OP01", "OP02", "OP03", "OP10", "OP08"
# 인쇄 방식 → 인쇄(OP01) 세부 공정 (12/17). 무지는 인쇄가 없다
PRINT_DETAIL = {"offset": "OFFSET", "uv": "UV", "flexo": "FLEXO"}
PLATE_PRINTS = ("offset", "uv")  # 판을 출력하는 인쇄


@dataclass(frozen=True)
class Step:
    process_code: str
    detail: str | None = None  # 세부 공정 코드
    outsourced: bool = False
    partner: str | None = None  # 외주처 코드


def parse_outsourced(text: str | None) -> dict[str, str | None]:
    """'OP01, OP09:V0004' → {'OP01': None, 'OP09': 'V0004'}."""
    out: dict[str, str | None] = {}
    for token in (text or "").replace(" ", "").split(","):
        if not token:
            continue
        code, _, partner = token.partition(":")
        out[code.upper()] = partner or None
    return out


def split_codes(text: str | None) -> list[str]:
    return [t.strip().upper() for t in (text or "").split(",") if t.strip()]


def suggest(
    steps: Sequence[str],
    outsourced: dict[str, str | None],
    *,
    print_method: str | None,
    coatings: Sequence[str],
    finishes: Sequence[str],
    assembly: bool,
    component: bool,
    after_split: Collection[str],
) -> list[Step]:
    printed = print_method in PRINT_DETAIL
    output = print_method in PLATE_PRINTS and PRINT not in outsourced  # 판 출력 (12/31)
    out: list[Step] = []
    for code in steps:
        ext = code in outsourced
        partner = outsourced.get(code)
        if (code == PRINT and not printed) or (code == PLATE and not output):
            continue
        if component and code in after_split:
            continue
        if code == COATING:  # 코팅도 여러 개 (12/14)
            out.extend(Step(code, d, ext, partner) for d in coatings)
            continue
        if code == FINISH:
            out.extend(Step(code, d, ext, partner) for d in finishes)
            continue
        if code == PRINT:
            out.append(Step(code, PRINT_DETAIL.get(print_method or ""), ext, partner))
            continue
        if code == ASSEMBLY and not assembly:
            continue
        if code == PACKING:  # 예전 표준 순서에 남은 포장: 조립이 있어야 하면 그 자리에 조립
            if assembly and not component and ASSEMBLY not in steps:
                out.append(Step(ASSEMBLY, None, ASSEMBLY in outsourced, outsourced.get(ASSEMBLY)))
            continue
        out.append(Step(code, None, ext, partner))
    if assembly and not component and not any(s.process_code == ASSEMBLY for s in out):
        out.append(Step(ASSEMBLY))
    return out

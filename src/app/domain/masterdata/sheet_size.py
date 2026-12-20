"""시트 규격 (장 × 폭, mm).

원지 코드는 지종·평량, 원단 코드는 지종(지종배합)·골유형까지만 담는다 (12/20). 규격은 코드가 아니라
제품의 원지·원단 규격, 합판 구성, 견적·소요량·발주 줄, 재고 Lot에 따로 남기고
**코드 + 장 + 폭**이 모두 같아야 같은 재고로 본다. 장은 결 방향이라
788×1091과 1091×788은 다른 재고다.
"""

from __future__ import annotations

from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import Integer
from sqlalchemy.orm import Mapped, mapped_column

SHEET_CATEGORIES = ("P", "S")  # 규격으로 재고를 나누는 품목: 원지·원단


class SheetSize(NamedTuple):
    length: int | None = None  # 장 (결 방향)
    width: int | None = None  # 폭

    def __bool__(self) -> bool:
        return bool(self.length and self.width)

    @property
    def area_m2(self) -> Decimal | None:
        if not self.length or not self.width:
            return None
        return Decimal(self.length * self.width) / 1_000_000

    @property
    def text(self) -> str:
        return f"{self.length}×{self.width}" if self else ""


NO_SIZE = SheetSize()


class SheetSizeMixin:
    """원지·원단 줄의 시트 규격. 원지·원단이 아닌 품목(부자재·완제품 …)은 비운다."""

    sheet_length: Mapped[int | None] = mapped_column(Integer)
    sheet_width: Mapped[int | None] = mapped_column(Integer)

    @property
    def size(self) -> SheetSize:
        return SheetSize(self.sheet_length, self.sheet_width)

    @property
    def size_text(self) -> str:
        return self.size.text


def sizes_text(size: SheetSize, liner: SheetSize) -> str:
    """시트 규격과 합지 원단 규격을 한 줄로. 원단 규격이 없거나 같으면 하나만."""
    if not liner or liner == size:
        return size.text
    return f"원지 {size.text or '없음'} · 원단 {liner.text}"


class LinerSizeMixin:
    """합지 원단의 규격. 원지 규격(sheet_*)과 달라도 된다 (12/20). 합지가 아니면 비움"""

    liner_length: Mapped[int | None] = mapped_column(Integer)
    liner_width: Mapped[int | None] = mapped_column(Integer)

    @property
    def liner_size(self) -> SheetSize:
        return SheetSize(self.liner_length, self.liner_width)


LINER_PAIR = "(liner_length IS NULL) = (liner_width IS NULL)"
SIZE_PAIR = "(sheet_length IS NULL) = (sheet_width IS NULL)"  # 장·폭은 둘 다 있거나 둘 다 없다

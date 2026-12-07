"""월 마감 잠금 확인. 다른 도메인(입고·실적·출하)이 부르므로 costing 모델만 쓴다."""

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BusinessError
from app.domain.costing.models import MonthClose


def month_of(d: date) -> str:
    return f"{d:%Y-%m}"


def is_locked(db: Session, d: date) -> bool:
    mc = db.scalar(select(MonthClose).where(MonthClose.month == month_of(d)))
    return mc is not None and mc.lock_at is not None


def ensure_open(db: Session, d: date, what: str = "입력") -> None:
    if is_locked(db, d):
        raise BusinessError(
            f"{month_of(d)}은(는) 마감 잠금된 달이라 {what}할 수 없어요.",
            "월 마감 화면에서 잠금을 풀거나 다음 달 날짜로 넣어 주세요.",
        )

"""진행 현황 차례 기억 (12/18): 단계가 넘어가면 다음 담당에게 알리려고 지난 차례를 둔다."""

from datetime import datetime

from sqlalchemy import DateTime, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class ProgressTurn(Base):
    """한 줄(order-12 / quote-5 / request-3)의 지난 차례 목록 ('단계:부서:상태[:late]')."""

    __tablename__ = "progress_turn"

    key: Mapped[str] = mapped_column(Text, primary_key=True)
    turns: Mapped[list[str]] = mapped_column(JSONB, default=list)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

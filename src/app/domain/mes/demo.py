"""M5 데모 데이터: 기존 Job의 외주 발주 초안을 맞추고, 첫 외주(코팅)는 발주까지 해 둔다.

M4 데모 다음에 넣는다. 보낸 외주 발주가 하나라도 있으면 초안만 맞추고 끝낸다.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.mes import service as mes
from app.domain.mes.models import OutsourceOrder


def seed_mes_demo(db: Session) -> list[str]:
    log: list[str] = []
    n = mes.ensure_outsource_orders(db)
    if n:
        log.append(f"외주 발주 초안: {n}건 (M5 이전 Job)")
    if db.scalar(select(OutsourceOrder.id).where(OutsourceOrder.status != "draft").limit(1)):
        return log
    first = db.scalar(
        select(OutsourceOrder).where(OutsourceOrder.status == "draft").order_by(OutsourceOrder.id)
    )
    if first is not None:
        mes.send_os(db, first)
        log.append(f"외주 발주 {first.code} → {first.partner.name}")
    return log

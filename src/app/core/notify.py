"""알림 (개발 계획 3.5).

- 모든 알림은 notification 테이블에 먼저 쌓는다 (채널마다 한 행).
- ERP 안 알림·포털 안 알림(in_app)은 행이 곧 알림이라 바로 sent.
- 바로채널(barochannel)은 pending으로 쌓고 작업 큐가 어댑터로 보낸다.
  연동 방식(API·웹훅·봇 계정)은 미정(리스크 D4, T3)이라 어댑터만 바꾸면 되게 한다.
  설정이 없으면 skipped로 남기고 ERP 안 알림은 그대로 동작한다.
- 나중에 알림톡·SMS를 붙이면 Notifier 구현과 CHANNELS만 추가한다.
- 누가 받는지(역할·담당 규칙)는 모듈 서비스가 정해서 user_ids/partner_ids로 넘긴다.
"""

import json
import logging
import urllib.request
from datetime import datetime
from typing import Literal, Protocol

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Integer, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import clock
from app.core import setting as settings_store
from app.core.config import get_settings
from app.core.db import Base, IdMixin

log = logging.getLogger(__name__)

Channel = Literal["in_app", "barochannel"]
Status = Literal["pending", "sent", "failed", "skipped"]


class Notification(IdMixin, Base):
    __tablename__ = "notification"
    __table_args__ = (
        CheckConstraint("status IN ('pending','sent','failed','skipped')", name="status"),
        CheckConstraint(
            "recipient_user_id IS NOT NULL OR recipient_partner_id IS NOT NULL", name="recipient"
        ),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    kind: Mapped[str] = mapped_column(Text)  # 예: po.reply_overdue, po.new
    channel: Mapped[str] = mapped_column(Text)
    recipient_user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    recipient_partner_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    link: Mapped[str | None] = mapped_column(Text)  # 앱 안 경로 (예: /purchase/orders/12)
    entity: Mapped[str | None] = mapped_column(Text)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(Text, default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ---------------------------------------------------------------- 채널 어댑터


class ChannelNotConfigured(Exception):
    pass


class Notifier(Protocol):
    def send(self, n: Notification) -> None:
        """실패하면 예외. 연동 설정이 없으면 ChannelNotConfigured."""
        ...


class BaroChannelNotifier:
    """바로채널 발송. 실제 API 형식은 D4 확인 후 _payload()·send()만 고친다."""

    def __init__(self, url: str | None, token: str | None, erp_base_url: str) -> None:
        self.url, self.token, self.erp_base_url = url, token, erp_base_url.rstrip("/")

    def _payload(self, n: Notification) -> dict[str, object]:
        return {
            "recipient_user_id": n.recipient_user_id,  # 바로채널 계정 매핑은 F4 사용자 정보에서
            "title": n.title,
            "body": n.body,
            "link": f"{self.erp_base_url}{n.link}" if n.link else None,
        }

    def send(self, n: Notification) -> None:
        if not self.url:
            raise ChannelNotConfigured("바로채널 연동 설정이 없어요 (GP_BAROCHANNEL_URL)")
        req = urllib.request.Request(
            self.url,
            data=json.dumps(self._payload(n)).encode(),
            headers={"Content-Type": "application/json"}
            | ({"Authorization": f"Bearer {self.token}"} if self.token else {}),
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"바로채널 응답 {resp.status}")


def default_notifiers() -> dict[str, Notifier]:
    s = get_settings()
    token = s.barochannel_token.get_secret_value() if s.barochannel_token else None
    return {"barochannel": BaroChannelNotifier(s.barochannel_url, token, s.erp_base_url)}


# ---------------------------------------------------------------- 서비스


def notify(
    db: Session,
    kind: str,
    title: str,
    *,
    body: str | None = None,
    link: str | None = None,
    entity: str | None = None,
    entity_id: int | None = None,
    user_ids: list[int] | tuple[int, ...] = (),
    partner_ids: list[int] | tuple[int, ...] = (),
) -> list[Notification]:
    """알림을 쌓는다. 내부 사용자: ERP 안 알림 + 바로채널, 협력사: 포털 안 알림."""
    now = clock.now()
    common = {
        "kind": kind,
        "title": title,
        "body": body,
        "link": link,
        "entity": entity,
        "entity_id": entity_id,
    }
    rows: list[Notification] = []
    for uid in dict.fromkeys(user_ids):
        rows.append(
            Notification(
                channel="in_app", recipient_user_id=uid, status="sent", sent_at=now, **common
            )
        )
        rows.append(
            Notification(channel="barochannel", recipient_user_id=uid, status="pending", **common)
        )
    for pid in dict.fromkeys(partner_ids):
        rows.append(
            Notification(
                channel="in_app", recipient_partner_id=pid, status="sent", sent_at=now, **common
            )
        )
    db.add_all(rows)
    return rows


def deliver_pending(
    db: Session, notifiers: dict[str, Notifier] | None = None, limit: int = 100
) -> int:
    """pending 알림을 보낸다. 여러 워커가 동시에 돌아도 같은 행을 잡지 않는다."""
    notifiers = notifiers if notifiers is not None else default_notifiers()
    max_attempts = settings_store.get(db, settings_store.NOTIFY_MAX_ATTEMPTS)
    rows = db.scalars(
        select(Notification)
        .where(Notification.status == "pending")
        .order_by(Notification.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    ).all()
    for n in rows:
        notifier = notifiers.get(n.channel)
        n.attempts += 1
        try:
            if notifier is None:
                raise ChannelNotConfigured(f"채널 어댑터가 없어요: {n.channel}")
            notifier.send(n)
        except ChannelNotConfigured as e:
            n.status, n.last_error = "skipped", str(e)
        except Exception as e:  # 발송 실패는 재시도하고 기록한다
            log.warning("알림 발송 실패 id=%s: %s", n.id, e)
            n.last_error = str(e)[:1000]
            if n.attempts >= max_attempts:
                n.status = "failed"
        else:
            n.status, n.sent_at = "sent", clock.now()
    return len(rows)


def mark_read(db: Session, notification_id: int) -> None:
    if (n := db.get(Notification, notification_id)) and n.read_at is None:
        n.read_at = clock.now()

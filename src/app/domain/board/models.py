"""게시판 (12/25): 모든 부서가 함께 쓰는 소통 채널.

글 하나에 대상(고객 발주·견적·품목·판·Job 등, 선택)과 받는 부서를 정해 남기고 답글로 이어 간다.
승인 요청(변경 요청)도 게시판 글로 쓰고 그 글에서 승인·반려한다 (change_request_id).
"""

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, foreign, mapped_column, relationship

from app.core.auth.models import AppUser
from app.core.db import AuditMixin, Base, IdMixin
from app.core.files import FileObject


class BoardPost(IdMixin, AuditMixin, Base):
    """글. 누가·언제는 created_by·created_at."""

    __tablename__ = "board_post"
    __table_args__ = (
        CheckConstraint(
            "category IN ('progress','change','question','share','etc')", name="category"
        ),
        CheckConstraint("status IN ('open','done','cancelled','info')", name="status"),
        Index("ix_board_post_entity", "entity", "entity_id"),
    )

    category: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    body: Mapped[str | None] = mapped_column(Text)
    # 대상 (선택): 문서 테이블 이름과 ID, 보기용 이름 (코드 이름)
    entity: Mapped[str | None] = mapped_column(Text)
    entity_id: Mapped[int | None] = mapped_column(BigInteger)
    entity_label: Mapped[str | None] = mapped_column(Text)
    depts: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)  # 받는 부서 키
    status: Mapped[str] = mapped_column(Text, default="open")
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 승인 요청 (12/25 결정 Q2): 이 글에서 승인·반려한다
    change_request_id: Mapped[int | None] = mapped_column(
        ForeignKey("change_request.id"), unique=True
    )

    author: Mapped[AppUser | None] = relationship(
        AppUser,
        primaryjoin=lambda: AppUser.id == foreign(BoardPost.created_by),
        viewonly=True,
        lazy="joined",
    )
    replies: Mapped[list[BoardReply]] = relationship(
        back_populates="post", order_by="BoardReply.id", lazy="select"
    )
    files: Mapped[list[BoardFile]] = relationship(
        primaryjoin="and_(BoardFile.post_id == BoardPost.id, BoardFile.reply_id.is_(None))",
        viewonly=True,
        order_by="BoardFile.id",
        lazy="select",
    )


class BoardReply(IdMixin, AuditMixin, Base):
    """답글. kind = reply(사람이 씀) · system(승인·반려·완료처럼 저절로 남음)."""

    __tablename__ = "board_reply"
    __table_args__ = (CheckConstraint("kind IN ('reply','system')", name="kind"),)

    post_id: Mapped[int] = mapped_column(ForeignKey("board_post.id"), index=True)
    kind: Mapped[str] = mapped_column(Text, default="reply")
    body: Mapped[str] = mapped_column(Text)

    post: Mapped[BoardPost] = relationship(back_populates="replies")
    author: Mapped[AppUser | None] = relationship(
        AppUser,
        primaryjoin=lambda: AppUser.id == foreign(BoardReply.created_by),
        viewonly=True,
        lazy="joined",
    )
    files: Mapped[list[BoardFile]] = relationship(
        primaryjoin="BoardFile.reply_id == BoardReply.id",
        viewonly=True,
        order_by="BoardFile.id",
        lazy="select",
    )


class BoardFile(IdMixin, AuditMixin, Base):
    """첨부. 글에 붙으면 reply_id가 비고, 답글에 붙으면 그 답글."""

    __tablename__ = "board_file"

    post_id: Mapped[int] = mapped_column(ForeignKey("board_post.id"), index=True)
    reply_id: Mapped[int | None] = mapped_column(ForeignKey("board_reply.id"))
    file_id: Mapped[int] = mapped_column(ForeignKey("file_object.id"))

    file: Mapped[FileObject] = relationship(lazy="joined")

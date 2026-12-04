from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core import audit, files
from app.core.auth.models import AppUser, UserRole, UserSession
from app.core.auth.service import create_user
from app.core.db import SessionLocal, engine
from app.domain.masterdata.models import Partner


@pytest.fixture
def db() -> Iterator[Session]:
    """테스트마다 트랜잭션을 열고 끝나면 되돌린다."""
    with engine.connect() as conn:
        trans = conn.begin()
        session = Session(bind=conn, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            trans.rollback()


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[files.LocalFileStorage]:
    s = files.LocalFileStorage(tmp_path)
    files.set_storage(s)
    yield s
    files.set_storage(None)


PASSWORD = "test-password-1"


@pytest.fixture
def make_user() -> Iterator[Callable[..., AppUser]]:
    """웹 테스트용: 커밋된 사용자를 만들고 테스트 후 지운다 (앱이 자기 DB 세션을 쓰므로)."""
    ids: list[int] = []
    counter = iter(range(1000))

    partner_ids: list[int] = []

    def make(roles: tuple[str, ...] = (), *, partner: bool = False) -> AppUser:
        """partner=True면 협력사(테스트용)를 하나 만들어 그 소속 사용자로 만든다."""
        with SessionLocal.begin() as s:
            partner_id = None
            if partner:
                p = Partner(
                    code=f"T{len(partner_ids):04d}-{id(ids)}",
                    name="테스트 협력사",
                    kind="outsource",
                )
                s.add(p)
                s.flush()
                partner_ids.append(partner_id := p.id)
            u = create_user(
                s,
                f"t{next(counter)}-{id(ids)}",
                "테스트 사용자",
                PASSWORD,
                kind="partner" if partner_id else "internal",
                partner_id=partner_id,
                roles=roles,
            )
            ids.append(u.id)
            return u

    yield make
    with SessionLocal.begin() as s:
        s.execute(delete(UserSession).where(UserSession.user_id.in_(ids)))
        s.execute(delete(UserRole).where(UserRole.user_id.in_(ids)))
        s.execute(delete(audit.AuditLog).where(audit.AuditLog.entity_id.in_(ids)))
        s.execute(delete(AppUser).where(AppUser.id.in_(ids)))
        s.execute(delete(Partner).where(Partner.id.in_(partner_ids)))

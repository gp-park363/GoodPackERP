"""요청 단위 실행 정보(누가, 어디서). 감사 로그·created_by에 쓴다.

F4(인증)에서 미들웨어가 요청마다 설정한다. 작업 큐·스크립트는 system 사용자로 실행한다.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class Actor:
    user_id: int | None = (
        None  # 내부 사용자 또는 협력사 사용자 ID (F4에서 app_user/partner_user FK)
    )
    partner_id: int | None = None  # 협력사 포털 요청이면 협력사 ID
    is_proxy: bool = False  # 우리 담당자가 협력사 대신 입력 (설계서 17.1)
    ip: str | None = None
    label: str = "system"


SYSTEM = Actor()
_current: ContextVar[Actor] = ContextVar("actor", default=SYSTEM)


def current_actor() -> Actor:
    return _current.get()


@contextmanager
def acting_as(actor: Actor) -> Iterator[Actor]:
    token = _current.set(actor)
    try:
        yield actor
    finally:
        _current.reset(token)

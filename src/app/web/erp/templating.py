from pathlib import Path

from fastapi import Request

from app.core import clock
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import service as md_svc
from app.web.erp import nav, stats, ui
from app.web.erp.masters.engine import form_units
from app.web.shared.templating import make_templates

templates = make_templates(Path(__file__).parent / "templates")

ENV_LABEL = {
    "dev": "개발 서버",
    "test": "테스트",
    "demo": "시연 서버",
    "staging": "테스트 서버",
    "prod": "운영",
}
WEEKDAYS = "월화수목금토일"


def todo_count(request: Request) -> int:
    """확인할 일 수 (메뉴 배지). 권한 있는 일만 센다. 요청마다 한 번만 읽는다."""
    cached = getattr(request.state, "todo_count", None)
    if cached is not None:
        return cached
    auth = getattr(request.state, "auth", None)
    count = 0
    if auth and auth.can(md_perm.VIEW):
        with SessionLocal() as db:
            o = md_svc.overview(db)
        if auth.can(md_perm.LAYOUT_EDIT):
            count += o.layouts_draft
    request.state.todo_count = count
    return count


def today_label() -> str:
    d = clock.today()
    return f"{d:%Y-%m-%d} ({WEEKDAYS[d.weekday()]})"


env = templates.env
env.globals.update(
    breadcrumbs=nav.breadcrumbs,
    todo_count=todo_count,
    today_label=today_label,
    ui_frame=ui.frame,
    ui_menus=ui.menus,
    ui_current=ui.current_menu,
    ui_bottom=ui.bottom_links,
    ui_phone_page=ui.phone_page,
    ui_has_menu_stats=stats.has_menu,
    ui_has_tab_stats=stats.has_tab,
    env_label=ENV_LABEL.get(get_settings().env, get_settings().env),
    # 로그인 화면 "테스트 서버로 / 운영 서버로" (ERP만: 포털에는 테스트 서버를 안내하지 않는다)
    other_server_url=get_settings().other_server_url,
)


def board_posts(obj: object, related: bool = False) -> list:
    """문서 화면 게시판 (12/25): 그 문서에 걸린 글. related면
    고객 발주에 이어진 품목·판·Job·출하까지.
    문서를 읽은 요청의 세션으로 읽는다."""
    from sqlalchemy.orm import object_session

    from app.domain.board import service as board

    db = object_session(obj)
    if db is None:
        return []
    return board.posts_for(db, obj.__tablename__, obj.id, related=related)  # type: ignore[attr-defined]


env.globals["board_posts"] = board_posts


def _board_depts() -> list[tuple[str, str]]:
    from app.domain.board.service import DEPTS

    return [(k, d.label) for k, d in DEPTS.items()]


env.globals["board_depts"] = _board_depts()  # 바로 쓰기의 받는 부서 (12/28)
# 장·폭·고 칸을 한 줄로 묶기 (12/25): {% for f in fields | form_units %}
env.filters["form_units"] = form_units

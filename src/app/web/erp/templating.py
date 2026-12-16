from pathlib import Path

from fastapi import Request

from app.core import clock
from app.core.config import get_settings
from app.core.db import SessionLocal
from app.domain.masterdata import permissions as md_perm
from app.domain.masterdata import service as md_svc
from app.web.erp import nav, stats, ui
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
    """확인할 일 수 (메뉴 배지·알림). 권한 있는 일만 센다. 요청마다 한 번만 읽는다."""
    cached = getattr(request.state, "todo_count", None)
    if cached is not None:
        return cached
    auth = getattr(request.state, "auth", None)
    count = 0
    if auth and auth.can(md_perm.VIEW):
        with SessionLocal() as db:
            o = md_svc.overview(db)
        if auth.can(md_perm.ITEM_CONFIRM):
            count += o.items_to_confirm
        if auth.can(md_perm.LAYOUT_EDIT):
            count += o.layouts_draft
    request.state.todo_count = count
    return count


def today_label() -> str:
    d = clock.today()
    return f"{d:%Y-%m-%d} ({WEEKDAYS[d.weekday()]})"


env = templates.env
env.globals.update(
    nav=nav.visible_nav,
    active_nav=nav.active_item,
    breadcrumbs=nav.breadcrumbs,
    todo_count=todo_count,
    today_label=today_label,
    ui_shell=ui.shell,
    ui_frame=ui.frame,
    ui_menus=ui.menus,
    ui_current=ui.current_menu,
    ui_has_menu_stats=stats.has_menu,
    ui_has_tab_stats=stats.has_tab,
    env_label=ENV_LABEL.get(get_settings().env, get_settings().env),
    # 로그인 화면 "테스트 서버로 / 운영 서버로" (ERP만: 포털에는 테스트 서버를 안내하지 않는다)
    other_server_url=get_settings().other_server_url,
)

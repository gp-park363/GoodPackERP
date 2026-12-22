"""FastAPI 앱 ②: 협력사 포털 (외부 노출). 내부 ERP 라우터는 등록하지 않는다 (개발 계획 3.1)."""

from app.web.portal.routers import design, os, po, settle, today
from app.web.portal.templating import templates
from app.web.shared.app_factory import create_base_app
from app.web.shared.auth_routes import make_auth_router
from app.web.shared.go_routes import make_go_router
from app.web.shared.me_routes import make_me_router
from app.web.shared.notice_routes import make_notice_router

app = create_base_app("좋은상자 협력사 포털", "portal")
app.include_router(make_auth_router("portal", templates, "좋은상자 협력사 포털"))
app.include_router(make_me_router("portal", templates))  # 내 정보 (12/21)
app.include_router(make_notice_router("portal", templates))  # 받은 알림 (12/21)
app.include_router(make_go_router())  # 바로채널 바로가기 (12/22)
app.include_router(today.router)
app.include_router(po.router)
app.include_router(os.router)
app.include_router(design.router)
app.include_router(settle.router)  # 정산 (12/18)

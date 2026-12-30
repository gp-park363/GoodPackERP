"""Alembic autogenerate가 모든 모델을 보도록 여기서 모아 import한다.

모듈별 models.py를 만들면 아래에 추가한다.
"""

from app.core import (
    activity,
    announce,
    audit,
    errorlog,
    files,
    notify,
    numbering,
    setting,
    system,
    units,
)
from app.core.auth import models as auth_models
from app.core.db import Base
from app.domain.board import hooks as _board_hooks  # noqa: F401  승인 요청 → 게시판 글
from app.domain.board import models as board_models
from app.domain.costing import models as costing_models
from app.domain.masterdata import models as masterdata_models
from app.domain.material import models as material_models
from app.domain.mes import models as mes_models
from app.domain.production import models as production_models
from app.domain.production import service as _production_hooks  # noqa: F401  생산 확정 → Job 훅 등록
from app.domain.progress import models as progress_models
from app.domain.sales import buy as _buy_hooks  # noqa: F401  구매 완제품 입고 → 출하 가능
from app.domain.sales import models as sales_models
from app.domain.sales import review as _review_hooks  # noqa: F401  견적 → 고객 발주 디자인 검토 승계
from app.domain.sales import sheet_change as _sheet_hooks  # noqa: F401  발주 변경 중 판 구성 확정 막기
from app.domain.shipping import models as shipping_models

__all__ = [
    "Base",
    "activity",
    "announce",
    "audit",
    "auth_models",
    "board_models",
    "costing_models",
    "errorlog",
    "files",
    "masterdata_models",
    "material_models",
    "mes_models",
    "notify",
    "numbering",
    "production_models",
    "progress_models",
    "sales_models",
    "setting",
    "shipping_models",
    "system",
    "units",
]

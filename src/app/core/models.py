"""Alembic autogenerate가 모든 모델을 보도록 여기서 모아 import한다.

모듈별 models.py를 만들면 아래에 추가한다.
"""

from app.core import audit, files, notify, numbering, setting, units
from app.core.auth import models as auth_models
from app.core.db import Base
from app.domain.masterdata import models as masterdata_models
from app.domain.sales import models as sales_models

__all__ = [
    "Base",
    "audit",
    "auth_models",
    "files",
    "masterdata_models",
    "notify",
    "numbering",
    "sales_models",
    "setting",
    "units",
]

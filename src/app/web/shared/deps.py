"""라우터 공통 의존성."""

from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.core.db import get_db

# 커밋을 응답을 보내기 '전에' 끝낸다 (scope="function").
# 기본(request)이면 응답 후 커밋되어, 화면이 바로 보내는 다음 요청(HX-Redirect, 목록 새로고침)이
# 커밋 전 데이터를 읽을 수 있고, 커밋 실패도 사용자에게 성공처럼 보인다.
DB = Annotated[Session, Depends(get_db, scope="function")]

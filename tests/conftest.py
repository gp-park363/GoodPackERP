import os

# 테스트는 전용 DB를 쓴다 (scripts/initdb/10-test-db.sql). 앱 모듈 import 전에 설정한다.
os.environ.setdefault(
    "GP_DATABASE_URL", "postgresql+psycopg://goodpack:goodpack@localhost:5435/goodpack_test"
)
os.environ.setdefault("GP_ENV", "test")

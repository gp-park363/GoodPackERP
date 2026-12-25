"""파일 저장소 (개발 계획 2.1: 로컬/NAS → 추상화, S3 호환으로 바꿀 수 있게).

저장 위치는 아직 미정이다 (T4: 현행 디자인 파일 폴더 구조 확인 후 결정).
- 화면·서비스는 `store()` / `open_for_download()`만 쓴다. 저장 방식은 FileStorage 구현이 맡는다.
- 지금은 LocalFileStorage(GP_FILE_ROOT). 결정되면 구현을 추가하고 GP_FILE_BACKEND로 고른다.
- 다운로드는 file_download_log에 남긴다 (설계서 17.2). 워터마크는 포털 작업 자료(M5)에서 붙인다.
"""

import hashlib
import shutil
import uuid
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Protocol

from sqlalchemy import BigInteger, DateTime, ForeignKey, Text, func
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.core import clock
from app.core.config import get_settings
from app.core.context import current_actor
from app.core.db import AuditMixin, Base, IdMixin
from app.core.errors import BusinessError, NotFoundError

# ---------------------------------------------------------------- 저장 방식


class FileStorage(Protocol):
    def save(self, key: str, data: BinaryIO) -> None: ...
    def open(self, key: str) -> BinaryIO: ...
    def delete(self, key: str) -> None: ...
    def exists(self, key: str) -> bool: ...


class LocalFileStorage:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def _path(self, key: str) -> Path:
        p = (self.root / PurePosixPath(key)).resolve()
        if not p.is_relative_to(self.root):
            raise ValueError(f"잘못된 파일 키: {key}")
        return p

    def save(self, key: str, data: BinaryIO) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            shutil.copyfileobj(data, out)

    def open(self, key: str) -> BinaryIO:
        return self._path(key).open("rb")

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()


_storage: FileStorage | None = None

# 테스트 서버(staging)에서도 올릴 수 있는 종류: 기준정보 엑셀 일괄 등록 (연습용, 작은 파일)
STAGING_ALLOWED = frozenset({"import"})


def get_storage() -> FileStorage:
    global _storage
    if _storage is None:
        s = get_settings()
        match s.file_backend:
            case "local":
                _storage = LocalFileStorage(s.file_root)
    assert _storage is not None
    return _storage


def set_storage(storage: FileStorage | None) -> None:
    """테스트·다른 저장 방식 교체용."""
    global _storage
    _storage = storage


# ---------------------------------------------------------------- 메타데이터


class FileObject(IdMixin, AuditMixin, Base):
    __tablename__ = "file_object"

    storage_key: Mapped[str] = mapped_column(Text, unique=True)
    category: Mapped[str] = mapped_column(Text, index=True)  # design, imposition, photo, excel …
    original_name: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str | None] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text, index=True)


class FileDownloadLog(IdMixin, Base):
    __tablename__ = "file_download_log"

    file_id: Mapped[int] = mapped_column(ForeignKey("file_object.id"), index=True)
    downloaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    user_id: Mapped[int | None] = mapped_column(BigInteger)
    partner_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    ip: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str | None] = mapped_column(Text)


class _TooLarge(Exception):
    pass


class _HashingReader:
    def __init__(self, raw: BinaryIO, max_bytes: int | None = None) -> None:
        self.raw, self.size, self.hash = raw, 0, hashlib.sha256()
        self.max_bytes = max_bytes

    def read(self, n: int = -1) -> bytes:
        chunk = self.raw.read(n)
        self.size += len(chunk)
        if self.max_bytes is not None and self.size > self.max_bytes:
            raise _TooLarge
        self.hash.update(chunk)
        return chunk


def store(
    db: Session,
    data: BinaryIO,
    original_name: str,
    category: str,
    content_type: str | None = None,
    max_bytes: int | None = None,
) -> FileObject:
    """파일을 저장하고 file_object 행을 만든다. 키는 원본 이름과 무관하게 만든다.
    max_bytes를 넘으면 받다가 멈추고 지운다 (디자인 파일 한도, 12/25)."""
    if get_settings().env == "staging" and category not in STAGING_ALLOWED:
        # 테스트 서버는 파일을 받지 않는다 (12/16): 디자인·판배열·사진·첨부. 엑셀 일괄 등록만 예외.
        # 운영과 같은 서버 디스크라 테스트 파일이 쌓이지 않게. 운영에서 복사해 온 파일은 볼 수 있다
        raise BusinessError(
            "테스트 서버에서는 파일을 올릴 수 없어요.", "파일 올리기는 운영 서버에서 해 주세요."
        )
    suffix = PurePosixPath(original_name).suffix.lower()[:16]
    key = f"{category}/{clock.today():%Y/%m}/{uuid.uuid4().hex}{suffix}"
    reader = _HashingReader(data, max_bytes)
    storage = get_storage()
    try:
        storage.save(key, reader)  # type: ignore[arg-type]
    except _TooLarge:
        storage.delete(key)
        mb = (max_bytes or 0) // (1024 * 1024)
        raise BusinessError(
            f"파일이 너무 커요: {original_name}", f"한 파일에 {mb:,}MB까지 올릴 수 있어요."
        ) from None
    obj = FileObject(
        storage_key=key,
        category=category,
        original_name=original_name,
        content_type=content_type,
        size=reader.size,
        sha256=reader.hash.hexdigest(),
    )
    db.add(obj)
    try:
        db.flush()
    except Exception:
        storage.delete(key)
        raise
    return obj


def open_for_download(
    db: Session, file_id: int, purpose: str | None = None
) -> tuple[FileObject, BinaryIO]:
    obj = db.get(FileObject, file_id)
    if obj is None:
        raise NotFoundError("파일을 찾을 수 없어요.")
    actor = current_actor()
    db.add(
        FileDownloadLog(
            file_id=obj.id,
            user_id=actor.user_id,
            partner_id=actor.partner_id,
            ip=actor.ip,
            purpose=purpose,
        )
    )
    return obj, get_storage().open(obj.storage_key)

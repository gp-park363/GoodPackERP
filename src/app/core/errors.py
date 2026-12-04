"""업무 오류. 화면에는 '이유'와 '다음 할 일'을 함께 보여 준다 (개발 계획 6.1)."""


class BusinessError(Exception):
    status_code = 422

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint

    def display(self) -> str:
        return f"{self.message} {self.hint}" if self.hint else self.message


class NotFoundError(BusinessError):
    status_code = 404


class ConflictError(BusinessError):
    """낙관적 잠금 충돌 등."""

    status_code = 409

    def __init__(
        self,
        message: str = "다른 사람이 먼저 수정했어요.",
        hint: str | None = "화면을 새로 불러온 뒤 다시 해 주세요.",
    ) -> None:
        super().__init__(message, hint)

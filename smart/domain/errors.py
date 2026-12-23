"""Semantic domain exceptions mapped at the presentation boundary."""
from __future__ import annotations


class DomainError(Exception):
    """Base exception for all business-rule failures."""

    def __init__(self, message: str, code: str = "domain_error") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class ValidationError(DomainError):
    def __init__(self, message: str, code: str = "validation_error") -> None:
        super().__init__(message, code=code)


class NotFoundError(DomainError):
    def __init__(self, message: str = "السجل غير موجود.", code: str = "not_found") -> None:
        super().__init__(message, code=code)


class ConflictError(DomainError):
    def __init__(self, message: str, code: str = "conflict") -> None:
        super().__init__(message, code=code)


class PermissionDeniedError(DomainError):
    def __init__(
        self,
        message: str = "غير مسموح لك بتنفيذ هذا الإجراء.",
        code: str = "permission_denied",
    ) -> None:
        super().__init__(message, code=code)


class UnauthenticatedError(DomainError):
    def __init__(
        self,
        message: str = "يرجى تسجيل الدخول أولًا.",
        code: str = "unauthenticated",
    ) -> None:
        super().__init__(message, code=code)


class PendingExpensesError(ConflictError):
    def __init__(self, pending_count: int) -> None:
        super().__init__(
            f"يوجد {pending_count} مصروف معلق لموظفين لم تتم مراجعته ضمن هذه الفترة. "
            "راجعه أولًا أو أكّد التسوية رغم وجوده.",
            code="pending_expenses",
        )
        self.pending_count = pending_count

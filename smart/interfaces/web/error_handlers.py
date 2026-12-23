"""Presentation helpers for building Actors and mapping DomainErrors."""
from __future__ import annotations

from flask import g, session

from smart.domain.auth.entities import Actor
from smart.domain.errors import (
    ConflictError,
    DomainError,
    NotFoundError,
    PermissionDeniedError,
    UnauthenticatedError,
    ValidationError,
)


def current_actor() -> Actor:
    perms = frozenset(getattr(g, "section_perms", set()) or ())
    return Actor(
        username=str(session.get("account", "")),
        role=str(session.get("role", "")),
        permissions=perms,
        staff_section_granted=bool(getattr(g, "staff_section", False)),
        staff_settlement_view=bool(getattr(g, "staff_settlement_view", False)),
    )


def domain_error_status(exc: DomainError) -> int:
    if isinstance(exc, UnauthenticatedError):
        return 401
    if isinstance(exc, PermissionDeniedError):
        return 403
    if isinstance(exc, NotFoundError):
        return 404
    if isinstance(exc, ConflictError):
        return 409
    if isinstance(exc, ValidationError):
        return 400
    return 400

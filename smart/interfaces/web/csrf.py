"""Unified CSRF token helper for Flask routes."""
from __future__ import annotations

import hmac
import secrets

from flask import abort, request, session


def get_csrf_token(session_key: str = "csrf_token") -> str:
    token = session.get(session_key)
    if not token:
        token = secrets.token_urlsafe(32)
        session[session_key] = token
    return str(token)


def require_csrf_token(
    *,
    session_key: str = "csrf_token",
    form_field: str = "csrf_token",
    fallback_fields: tuple[str, ...] = (),
) -> None:
    expected = session.get(session_key)
    provided = request.form.get(form_field, "")
    if not provided:
        for field in fallback_fields:
            provided = request.form.get(field, "")
            if provided:
                break
    if not expected or not provided or not hmac.compare_digest(str(expected), str(provided)):
        abort(400)

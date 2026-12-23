"""Shared WSGI auth guard for mounted sub-applications (Mills / Merchants)."""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Callable

from flask import Flask, request
from werkzeug.wrappers import Response


class ProtectedSubApp:
    """Enforces session, password-version, and section permissions before dispatching."""

    def __init__(
        self,
        host_app: Flask,
        wsgi_app,
        *,
        has_users_fn: Callable[[], bool],
        load_account_and_perms_fn: Callable[[str, str], tuple[dict | None, set[str]]],
        nav_payload_fn: Callable[[set[str]], list[dict]],
        staff_extra_keys: tuple[str, ...],
        allowed_roles: tuple[str, ...],
        required_perm_for_role: Callable[[str, set[str]], bool],
        extra_guard: Callable[[dict, str, str, set[str]], Response | None] | None = None,
    ) -> None:
        self._host_app = host_app
        self._wsgi_app = wsgi_app
        self._has_users = has_users_fn
        self._load_account = load_account_and_perms_fn
        self._nav_payload = nav_payload_fn
        self._staff_extra_keys = staff_extra_keys
        self._allowed_roles = allowed_roles
        self._required_perm = required_perm_for_role
        self._extra_guard = extra_guard

    def __call__(self, environ, start_response):
        with self._host_app.request_context(environ):
            sess = self._host_app.session_interface.open_session(self._host_app, request)
            role = sess.get("role") if sess else None
            username = sess.get("account") if sess else None
            if not self._has_users() or role not in self._allowed_roles or not username:
                return Response("Access denied", status=403)(environ, start_response)

            account, perms = self._load_account(username, role)
            if (
                not account
                or account["role"] != role
                or not hmac.compare_digest(
                    sess.get("pw_version", ""),
                    hashlib.sha256(account["password_hash"].encode()).hexdigest(),
                )
            ):
                return Response("Session expired", status=403)(environ, start_response)

            if not self._required_perm(role, perms):
                return Response("Access denied", status=403)(environ, start_response)

            if self._extra_guard is not None:
                early = self._extra_guard(environ, role, username, perms)
                if early is not None:
                    return early(environ, start_response)
            csrf_tok = str(sess.get("csrf_token", "")) if sess else ""

        # Trusted, server-verified identity; never accept from client request headers.
        environ["smart.account"] = username
        environ["smart.role"] = role
        environ["smart.perms"] = ",".join(sorted(perms))
        environ["smart.csrf"] = csrf_tok
        nav_perms = perms if role != "staff" else {k for k in perms if k in self._staff_extra_keys}
        environ["smart.nav"] = json.dumps(self._nav_payload(nav_perms))
        return self._wsgi_app(environ, start_response)

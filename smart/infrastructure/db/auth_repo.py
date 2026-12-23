"""SQLite repository for authentication users and section permissions."""
from __future__ import annotations

import sqlite3
from typing import Any

from smart.domain.auth.policies import PERM_KEYS
from smart.domain.auth.rules import unpack_staff_permissions, unpack_user_permissions


def ensure_auth_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_users(username TEXT PRIMARY KEY, role TEXT NOT NULL, password_hash TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS user_permissions(username TEXT PRIMARY KEY, perms TEXT NOT NULL DEFAULT '')"
    )


class SQLiteAuthRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def has_users(self) -> bool:
        row = self._c.execute("SELECT COUNT(*) AS n FROM app_users").fetchone()
        return int(row["n"]) >= 2

    def get_account(self, username: str) -> sqlite3.Row | None:
        return self._c.execute("SELECT * FROM app_users WHERE username=?", (username,)).fetchone()

    def get_raw_user_perms(self, username: str) -> tuple[set[str], bool]:
        row = self._c.execute(
            "SELECT perms FROM user_permissions WHERE username=?", (username,)
        ).fetchone()
        return unpack_user_permissions(row["perms"] if row else None)

    def get_raw_staff_perms(self, username: str) -> tuple[set[str], bool]:
        row = self._c.execute(
            "SELECT perms FROM user_permissions WHERE username=?", (username,)
        ).fetchone()
        return unpack_staff_permissions(row["perms"] if row else None, has_row=row is not None)

    def effective_perms(self, username: str, role: str) -> tuple[set[str], bool]:
        if role == "manager":
            return set(PERM_KEYS), False
        if role == "staff":
            perms, disabled = self.get_raw_staff_perms(username)
            return (set() if disabled else perms), disabled
        if role == "mills_manager":
            perms, disabled = self.get_raw_user_perms(username)
            return (set() if disabled else perms), disabled
        return set(), False

    def save_perms(self, username: str, perms_csv: str) -> None:
        self._c.execute(
            "INSERT OR REPLACE INTO user_permissions(username, perms) VALUES(?, ?)",
            (username, perms_csv),
        )

    def list_login_accounts(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        rows = self._c.execute(
            "SELECT username, role FROM app_users "
            "ORDER BY CASE role WHEN 'manager' THEN 0 WHEN 'staff' THEN 1 ELSE 2 END, username"
        ).fetchall()
        for r in rows:
            if r["role"] == "manager":
                out.append((r["username"], "المدير"))
            elif r["role"] == "staff":
                if not self.get_raw_staff_perms(r["username"])[1]:
                    out.append((r["username"], "الموظفون (مشترك)"))
            elif not self.get_raw_user_perms(r["username"])[1]:
                out.append((r["username"], r["username"]))
        return out

    def load_auth_snapshot(self, username: str, role: str) -> dict[str, Any]:
        """Single-connection snapshot used by auth_guard and reused by nav_context."""
        account = self.get_account(username)
        if account is None:
            return {"account": None, "perms": set(), "disabled": True}
        perms, disabled = self.effective_perms(username, role)
        return {"account": dict(account), "perms": perms, "disabled": disabled}

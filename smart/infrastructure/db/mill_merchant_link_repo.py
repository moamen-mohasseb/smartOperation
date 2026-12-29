"""Repository for explicit manual links between mills and merchants.

A link associates `mills_profile.terminal_id` with `mch_merchants.id` even when
the two records share no common name, terminal ID, phone, national ID, or
governorate.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from smart.domain.merchants.rules import normalize_gov_key

LINK_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mill_merchant_links(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    terminal_id TEXT NOT NULL,
    merchant_id INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(terminal_id, merchant_id)
);
CREATE INDEX IF NOT EXISTS ix_mml_terminal ON mill_merchant_links(terminal_id);
CREATE INDEX IF NOT EXISTS ix_mml_merchant ON mill_merchant_links(merchant_id);
"""


def _existing_tables(conn: sqlite3.Connection, names: Sequence[str]) -> set[str]:
    if not names:
        return set()
    placeholders = ",".join("?" for _ in names)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
        tuple(names),
    ).fetchall()
    return {r[0] for r in rows}


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(r[1] == column for r in rows)


def ensure_fk_columns(conn: sqlite3.Connection) -> None:
    """Idempotently add direct PK↔FK columns on `mills_profile` and `mch_merchants`.

    Declares SQLite `REFERENCES ... ON DELETE SET NULL` whenever the target
    table already exists in the database (so standalone single-app startup on an
    empty DB never fails with `no such table` during seeding).
    """
    tables = _existing_tables(conn, ("mills_profile", "mch_merchants"))
    if "mills_profile" in tables:
        if not _has_column(conn, "mills_profile", "merchant_id"):
            ref = " REFERENCES mch_merchants(id) ON DELETE SET NULL" if "mch_merchants" in tables else ""
            conn.execute(f"ALTER TABLE mills_profile ADD COLUMN merchant_id INTEGER{ref}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_mills_profile_merchant_id ON mills_profile(merchant_id)"
        )
    if "mch_merchants" in tables:
        if not _has_column(conn, "mch_merchants", "mill_terminal_id"):
            ref = " REFERENCES mills_profile(terminal_id) ON DELETE SET NULL" if "mills_profile" in tables else ""
            conn.execute(f"ALTER TABLE mch_merchants ADD COLUMN mill_terminal_id TEXT{ref}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_mch_merchants_mill_tid ON mch_merchants(mill_terminal_id)"
        )


def ensure_link_schema(conn: sqlite3.Connection) -> None:
    """Create `mill_merchant_links` table/indexes and direct FK columns if missing."""
    conn.executescript(LINK_SCHEMA_SQL)
    ensure_fk_columns(conn)


def _sync_fk_after_link(conn: sqlite3.Connection, tid: str, mid: int) -> None:
    tables = _existing_tables(conn, ("mills_profile", "mch_merchants"))
    can_set_mill_fk = (
        "mills_profile" in tables
        and _has_column(conn, "mills_profile", "merchant_id")
        and (
            "mch_merchants" not in tables
            or conn.execute("SELECT 1 FROM mch_merchants WHERE id=?", (mid,)).fetchone() is not None
        )
    )
    if can_set_mill_fk:
        conn.execute("UPDATE mills_profile SET merchant_id=? WHERE terminal_id=?", (mid, tid))

    can_set_merchant_fk = (
        "mch_merchants" in tables
        and _has_column(conn, "mch_merchants", "mill_terminal_id")
        and (
            "mills_profile" not in tables
            or conn.execute("SELECT 1 FROM mills_profile WHERE terminal_id=?", (tid,)).fetchone() is not None
        )
    )
    if can_set_merchant_fk:
        conn.execute("UPDATE mch_merchants SET mill_terminal_id=? WHERE id=?", (tid, mid))


def _sync_fk_after_unlink(conn: sqlite3.Connection, tid: str, mid: int) -> None:
    tables = _existing_tables(conn, ("mills_profile", "mch_merchants", "mill_merchant_links"))
    has_links = "mill_merchant_links" in tables

    if "mills_profile" in tables and _has_column(conn, "mills_profile", "merchant_id"):
        cur = conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id=?", (tid,)).fetchone()
        if cur is not None and cur[0] == mid:
            next_mid = None
            if has_links:
                nxt = conn.execute(
                    "SELECT merchant_id FROM mill_merchant_links WHERE terminal_id=? ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                next_mid = int(nxt[0]) if nxt else None
            conn.execute("UPDATE mills_profile SET merchant_id=? WHERE terminal_id=?", (next_mid, tid))

    if "mch_merchants" in tables and _has_column(conn, "mch_merchants", "mill_terminal_id"):
        cur = conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=?", (mid,)).fetchone()
        if cur is not None and str(cur[0] or "").strip().upper() == tid:
            next_tid = None
            if has_links:
                nxt = conn.execute(
                    "SELECT terminal_id FROM mill_merchant_links WHERE merchant_id=? ORDER BY id DESC LIMIT 1",
                    (mid,),
                ).fetchone()
                next_tid = str(nxt[0]) if nxt else None
            conn.execute("UPDATE mch_merchants SET mill_terminal_id=? WHERE id=?", (next_tid, mid))


def link_mill_merchant(
    conn: sqlite3.Connection,
    terminal_id: str,
    merchant_id: int,
    note: str = "",
    created_by: str = "",
) -> bool:
    """Insert a manual link and sync both direct FK columns.

    Returns True if newly created, False if already linked.
    """
    ensure_link_schema(conn)
    tid = str(terminal_id or "").strip().upper()
    mid = int(merchant_id)
    if not tid or mid <= 0:
        raise ValueError("terminal_id and positive merchant_id are required")
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO mill_merchant_links(terminal_id, merchant_id, note, created_by)
        VALUES(?, ?, ?, ?)
        """,
        (tid, mid, str(note or "").strip()[:300], str(created_by or "").strip()[:100]),
    )
    _sync_fk_after_link(conn, tid, mid)
    return cur.rowcount > 0


def unlink_mill_merchant(
    conn: sqlite3.Connection,
    terminal_id: str,
    merchant_id: int,
) -> int:
    """Remove a manual link and clear/reassign matching direct FK columns."""
    tables = _existing_tables(conn, ("mill_merchant_links", "mills_profile", "mch_merchants"))
    tid = str(terminal_id or "").strip().upper()
    mid = int(merchant_id)
    deleted = 0
    if "mill_merchant_links" in tables:
        cur = conn.execute(
            "DELETE FROM mill_merchant_links WHERE terminal_id=? AND merchant_id=?",
            (tid, mid),
        )
        deleted = cur.rowcount
    # Also clear direct FK columns if they point to this pair directly (even if no junction row existed)
    fk_cleared = False
    if "mills_profile" in tables and _has_column(conn, "mills_profile", "merchant_id"):
        cur = conn.execute("SELECT merchant_id FROM mills_profile WHERE terminal_id=?", (tid,)).fetchone()
        if cur is not None and cur[0] == mid:
            fk_cleared = True
    if "mch_merchants" in tables and _has_column(conn, "mch_merchants", "mill_terminal_id"):
        cur = conn.execute("SELECT mill_terminal_id FROM mch_merchants WHERE id=?", (mid,)).fetchone()
        if cur is not None and str(cur[0] or "").strip().upper() == tid:
            fk_cleared = True
    if deleted or fk_cleared:
        _sync_fk_after_unlink(conn, tid, mid)
    return deleted or (1 if fk_cleared else 0)


def unlink_by_id(conn: sqlite3.Connection, link_id: int) -> int:
    """Remove a manual link by primary key and sync FK columns. Returns deleted row count."""
    if "mill_merchant_links" not in _existing_tables(conn, ("mill_merchant_links",)):
        return 0
    row = conn.execute(
        "SELECT terminal_id, merchant_id FROM mill_merchant_links WHERE id=?",
        (int(link_id),),
    ).fetchone()
    if not row:
        return 0
    cur = conn.execute("DELETE FROM mill_merchant_links WHERE id=?", (int(link_id),))
    if cur.rowcount:
        _sync_fk_after_unlink(conn, str(row["terminal_id"]), int(row["merchant_id"]))
    return cur.rowcount


def _collect_fk_pairs(
    conn: sqlite3.Connection,
    *,
    terminal_ids: Sequence[str] | None = None,
    merchant_ids: Sequence[int] | None = None,
) -> set[tuple[str, int]]:
    """Collect `(terminal_id, merchant_id)` pairs stored directly in FK columns."""
    tables = _existing_tables(conn, ("mills_profile", "mch_merchants"))
    pairs: set[tuple[str, int]] = set()
    t_filter = {str(t).strip().upper() for t in terminal_ids if str(t).strip()} if terminal_ids is not None else None
    m_filter = {int(m) for m in merchant_ids if m is not None} if merchant_ids is not None else None

    if "mills_profile" in tables and _has_column(conn, "mills_profile", "merchant_id"):
        for r in conn.execute(
            "SELECT terminal_id, merchant_id FROM mills_profile WHERE merchant_id IS NOT NULL"
        ).fetchall():
            tid = str(r[0]).strip().upper()
            mid = int(r[1])
            if t_filter is not None and tid not in t_filter:
                continue
            if m_filter is not None and mid not in m_filter:
                continue
            pairs.add((tid, mid))

    if "mch_merchants" in tables and _has_column(conn, "mch_merchants", "mill_terminal_id"):
        for r in conn.execute(
            "SELECT id, mill_terminal_id FROM mch_merchants "
            "WHERE mill_terminal_id IS NOT NULL AND trim(mill_terminal_id) <> ''"
        ).fetchall():
            mid = int(r[0])
            tid = str(r[1]).strip().upper()
            if t_filter is not None and tid not in t_filter:
                continue
            if m_filter is not None and mid not in m_filter:
                continue
            pairs.add((tid, mid))

    return pairs


def mills_for_merchant(
    conn: sqlite3.Connection,
    merchant_id: int,
    start: str = "",
    end: str = "",
) -> list[dict[str, Any]]:
    """Return all mills linked to `merchant_id` (via link table or FK columns), with optional period sales."""
    tables = _existing_tables(conn, ("mill_merchant_links", "mills_profile", "mch_merchants", "mill_transactions"))
    has_links = "mill_merchant_links" in tables
    has_profile = "mills_profile" in tables
    has_tx = "mill_transactions" in tables
    mid = int(merchant_id)

    out: list[dict[str, Any]] = []
    seen_tids: set[str] = set()

    if has_links:
        if has_profile:
            rows = conn.execute(
                """
                SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at,
                       COALESCE(p.mill_name, '') AS mill_name,
                       COALESCE(p.region, '') AS region,
                       COALESCE(p.status, '') AS status
                FROM mill_merchant_links l
                LEFT JOIN mills_profile p ON p.terminal_id = l.terminal_id
                WHERE l.merchant_id = ?
                ORDER BY p.region, p.mill_name, l.terminal_id
                """,
                (mid,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at,
                       '' AS mill_name, '' AS region, '' AS status
                FROM mill_merchant_links l
                WHERE l.merchant_id = ?
                ORDER BY l.terminal_id
                """,
                (mid,),
            ).fetchall()
        for r in rows:
            item = dict(r)
            item["terminal_id"] = str(item["terminal_id"]).strip().upper()
            seen_tids.add(item["terminal_id"])
            out.append(item)

    # Include any links stored directly in FK columns even if absent from `mill_merchant_links`
    extra_tids = sorted({tid for tid, _ in _collect_fk_pairs(conn, merchant_ids=[mid]) if tid not in seen_tids})
    if extra_tids:
        placeholders = ",".join("?" for _ in extra_tids)
        profiles = {}
        if has_profile:
            profiles = {
                str(r["terminal_id"]).strip().upper(): r
                for r in conn.execute(
                    f"SELECT terminal_id, mill_name, COALESCE(region,'') AS region, COALESCE(status,'') AS status "
                    f"FROM mills_profile WHERE terminal_id IN ({placeholders})",
                    extra_tids,
                ).fetchall()
            }
        for tid in extra_tids:
            pr = profiles.get(tid)
            out.append(
                {
                    "link_id": None,
                    "terminal_id": tid,
                    "merchant_id": mid,
                    "note": "FK",
                    "created_by": "",
                    "created_at": "",
                    "mill_name": pr["mill_name"] if pr else "",
                    "region": pr["region"] if pr else "",
                    "status": pr["status"] if pr else "",
                }
            )

    if not out:
        return []
    if not has_tx:
        for item in out:
            item["tx_count"] = 0
            item["sales_cents"] = 0
            item["last_day"] = ""
        return out

    tids = [item["terminal_id"] for item in out]
    placeholders = ",".join("?" for _ in tids)
    where = [f"terminal_id IN ({placeholders})", "transaction_status='Success'"]
    args: list[Any] = list(tids)
    if start:
        where.append("transaction_day >= ?")
        args.append(start)
    if end:
        where.append("transaction_day <= ?")
        args.append(end)

    stats = {
        str(r["terminal_id"]).strip().upper(): r
        for r in conn.execute(
            f"""
            SELECT terminal_id, COUNT(*) AS tx_count,
                   COALESCE(SUM(amount_cents), 0) AS sales_cents,
                   COALESCE(MAX(transaction_day), '') AS last_day
            FROM mill_transactions
            WHERE {' AND '.join(where)}
            GROUP BY terminal_id
            """,
            args,
        ).fetchall()
    }
    for item in out:
        st = stats.get(item["terminal_id"])
        item["tx_count"] = int(st["tx_count"]) if st else 0
        item["sales_cents"] = int(st["sales_cents"]) if st else 0
        item["last_day"] = st["last_day"] if st else ""
    return out


def merchants_for_terminal(conn: sqlite3.Connection, terminal_id: str) -> list[dict[str, Any]]:
    """Return all merchants linked to `terminal_id` (via link table or FK columns)."""
    tid = str(terminal_id or "").strip().upper()
    return links_by_terminal(conn, [tid]).get(tid, [])


def links_by_terminal(
    conn: sqlite3.Connection,
    terminal_ids: Sequence[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Batch-load linked merchants keyed by `terminal_id` (from link table + FK columns)."""
    tables = _existing_tables(conn, ("mill_merchant_links", "mch_merchants", "mills_profile"))
    has_links = "mill_merchant_links" in tables
    has_merchants = "mch_merchants" in tables

    grouped: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, int]] = set()

    if has_links:
        params: list[Any] = []
        where = ""
        if terminal_ids is not None:
            clean_ids = [str(t).strip().upper() for t in terminal_ids if str(t).strip()]
            if not clean_ids:
                return {}
            placeholders = ",".join("?" for _ in clean_ids)
            where = f" WHERE l.terminal_id IN ({placeholders})"
            params.extend(clean_ids)

        if has_merchants:
            sql = (
                "SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at, "
                "COALESCE(NULLIF(m.name_ar,''), NULLIF(m.name_en,''), '#' || l.merchant_id) AS name, "
                "COALESCE(m.name_ar,'') AS name_ar, COALESCE(m.name_en,'') AS name_en, "
                "COALESCE(m.governorate,'') AS governorate "
                "FROM mill_merchant_links l LEFT JOIN mch_merchants m ON m.id = l.merchant_id"
                + where
                + " ORDER BY name, l.merchant_id"
            )
        else:
            sql = (
                "SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at, "
                "'#' || l.merchant_id AS name, '' AS name_ar, '' AS name_en, '' AS governorate "
                "FROM mill_merchant_links l"
                + where
                + " ORDER BY l.merchant_id"
            )

        for row in conn.execute(sql, params).fetchall():
            item = dict(row)
            tid = str(item["terminal_id"]).strip().upper()
            mid = int(item["merchant_id"])
            item["terminal_id"] = tid
            item["merchant_id"] = mid
            seen.add((tid, mid))
            grouped.setdefault(tid, []).append(item)

    extra_pairs = [p for p in _collect_fk_pairs(conn, terminal_ids=terminal_ids) if p not in seen]
    if extra_pairs:
        extra_mids = sorted({mid for _, mid in extra_pairs})
        merchants_map: dict[int, sqlite3.Row] = {}
        if has_merchants:
            placeholders = ",".join("?" for _ in extra_mids)
            merchants_map = {
                int(r["id"]): r
                for r in conn.execute(
                    f"SELECT id, COALESCE(NULLIF(name_ar,''), NULLIF(name_en,''), '#' || id) AS name, "
                    f"COALESCE(name_ar,'') AS name_ar, COALESCE(name_en,'') AS name_en, "
                    f"COALESCE(governorate,'') AS governorate "
                    f"FROM mch_merchants WHERE id IN ({placeholders})",
                    extra_mids,
                ).fetchall()
            }
        for tid, mid in sorted(extra_pairs):
            mr = merchants_map.get(mid)
            grouped.setdefault(tid, []).append(
                {
                    "link_id": None,
                    "terminal_id": tid,
                    "merchant_id": mid,
                    "note": "FK",
                    "created_by": "",
                    "created_at": "",
                    "name": mr["name"] if mr else f"#{mid}",
                    "name_ar": mr["name_ar"] if mr else "",
                    "name_en": mr["name_en"] if mr else "",
                    "governorate": mr["governorate"] if mr else "",
                }
            )

    return grouped


def links_by_merchant(
    conn: sqlite3.Connection,
    merchant_ids: Sequence[int] | None = None,
) -> dict[int, list[dict[str, Any]]]:
    """Batch-load linked mills keyed by `merchant_id` (from link table + FK columns)."""
    tables = _existing_tables(conn, ("mill_merchant_links", "mills_profile", "mch_merchants"))
    has_links = "mill_merchant_links" in tables
    has_profile = "mills_profile" in tables

    grouped: dict[int, list[dict[str, Any]]] = {}
    seen: set[tuple[str, int]] = set()

    if has_links:
        params: list[Any] = []
        where = ""
        if merchant_ids is not None:
            clean_ids = [int(m) for m in merchant_ids if m is not None]
            if not clean_ids:
                return {}
            placeholders = ",".join("?" for _ in clean_ids)
            where = f" WHERE l.merchant_id IN ({placeholders})"
            params.extend(clean_ids)

        if has_profile:
            sql = (
                "SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at, "
                "COALESCE(p.mill_name,'') AS mill_name, COALESCE(p.region,'') AS region, "
                "COALESCE(p.status,'') AS status "
                "FROM mill_merchant_links l LEFT JOIN mills_profile p ON p.terminal_id = l.terminal_id"
                + where
                + " ORDER BY p.region, p.mill_name, l.terminal_id"
            )
        else:
            sql = (
                "SELECT l.id AS link_id, l.terminal_id, l.merchant_id, l.note, l.created_by, l.created_at, "
                "'' AS mill_name, '' AS region, '' AS status "
                "FROM mill_merchant_links l"
                + where
                + " ORDER BY l.terminal_id"
            )

        for row in conn.execute(sql, params).fetchall():
            item = dict(row)
            tid = str(item["terminal_id"]).strip().upper()
            mid = int(item["merchant_id"])
            item["terminal_id"] = tid
            item["merchant_id"] = mid
            seen.add((tid, mid))
            grouped.setdefault(mid, []).append(item)

    extra_pairs = [p for p in _collect_fk_pairs(conn, merchant_ids=merchant_ids) if p not in seen]
    if extra_pairs:
        extra_tids = sorted({tid for tid, _ in extra_pairs})
        profiles_map: dict[str, sqlite3.Row] = {}
        if has_profile:
            placeholders = ",".join("?" for _ in extra_tids)
            profiles_map = {
                str(r["terminal_id"]).strip().upper(): r
                for r in conn.execute(
                    f"SELECT terminal_id, mill_name, COALESCE(region,'') AS region, COALESCE(status,'') AS status "
                    f"FROM mills_profile WHERE terminal_id IN ({placeholders})",
                    extra_tids,
                ).fetchall()
            }
        for tid, mid in sorted(extra_pairs):
            pr = profiles_map.get(tid)
            grouped.setdefault(mid, []).append(
                {
                    "link_id": None,
                    "terminal_id": tid,
                    "merchant_id": mid,
                    "note": "FK",
                    "created_by": "",
                    "created_at": "",
                    "mill_name": pr["mill_name"] if pr else "",
                    "region": pr["region"] if pr else "",
                    "status": pr["status"] if pr else "",
                }
            )

    return grouped


def list_all_mills(conn: sqlite3.Connection, prefer_gov: str = "") -> list[dict[str, Any]]:
    """List all mills from `mills_profile`, sorting `prefer_gov` matches first."""
    if "mills_profile" not in _existing_tables(conn, ("mills_profile",)):
        return []
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT terminal_id, mill_name, COALESCE(region,'') AS region, COALESCE(status,'') AS status "
            "FROM mills_profile ORDER BY region, mill_name, terminal_id"
        ).fetchall()
    ]
    target = normalize_gov_key(prefer_gov) if prefer_gov else ""
    if target:
        rows.sort(
            key=lambda r: (
                0 if normalize_gov_key(r["region"]) == target else 1,
                r["region"],
                r["mill_name"],
                r["terminal_id"],
            )
        )
    return rows


def list_all_merchants(conn: sqlite3.Connection, prefer_region: str = "") -> list[dict[str, Any]]:
    """List all merchants from `mch_merchants`, sorting `prefer_region` matches first."""
    if "mch_merchants" not in _existing_tables(conn, ("mch_merchants",)):
        return []
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT id, COALESCE(NULLIF(name_ar,''), NULLIF(name_en,''), '#' || id) AS name, "
            "COALESCE(governorate,'') AS governorate "
            "FROM mch_merchants ORDER BY governorate, name, id"
        ).fetchall()
    ]
    target = normalize_gov_key(prefer_region) if prefer_region else ""
    if target:
        rows.sort(
            key=lambda r: (
                0 if normalize_gov_key(r["governorate"]) == target else 1,
                r["governorate"],
                r["name"],
                r["id"],
            )
        )
    return rows

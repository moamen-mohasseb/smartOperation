"""Evaluation SQLite repository (batch score loading to avoid N+1 queries)."""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any


class SQLiteEvaluationRepo:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._c = conn

    def get_weights(self) -> tuple[float, float]:
        settings = {r["key"]: r["value"] for r in self._c.execute("SELECT * FROM settings")}
        return float(settings.get("functional_weight", 50)), float(settings.get("personal_weight", 50))

    def set_weights(self, functional: float, personal: float) -> None:
        self._c.execute("UPDATE settings SET value=? WHERE key='functional_weight'", (str(functional),))
        self._c.execute("UPDATE settings SET value=? WHERE key='personal_weight'", (str(personal),))

    def scores_by_evaluation_ids(self, evaluation_ids: list[int]) -> dict[int, list[sqlite3.Row]]:
        """Batch-loads scores for many evaluations in ONE query instead of N+1."""
        grouped: dict[int, list[sqlite3.Row]] = defaultdict(list)
        if not evaluation_ids:
            return grouped
        placeholders = ",".join("?" for _ in evaluation_ids)
        rows = self._c.execute(
            f"SELECT * FROM scores WHERE evaluation_id IN ({placeholders})",
            evaluation_ids,
        ).fetchall()
        for row in rows:
            grouped[int(row["evaluation_id"])].append(row)
        return grouped

    def list_evaluations_for_year(self, year: int, employee_id: int = 0) -> list[sqlite3.Row]:
        if employee_id:
            return self._c.execute(
                "SELECT e.*, p.name FROM evaluations e JOIN employees p ON p.id=e.employee_id "
                "WHERE e.year=? AND e.employee_id=? ORDER BY e.month DESC, e.updated_at DESC",
                (year, employee_id),
            ).fetchall()
        return self._c.execute(
            "SELECT e.*, p.name FROM evaluations e JOIN employees p ON p.id=e.employee_id "
            "WHERE e.year=? ORDER BY e.month DESC, e.updated_at DESC",
            (year,),
        ).fetchall()

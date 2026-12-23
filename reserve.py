"""Independent reserve vault — thin Flask presentation adapter over smart/ layers."""
from __future__ import annotations

import csv
import io
from datetime import date

from flask import Blueprint, Response, abort, flash, redirect, request, url_for

from acl import manager_like
from smart.bootstrap import AppContainer, build_container
from smart.domain.errors import DomainError
from smart.domain.money import Money
from smart.infrastructure.db.sqlite_uow import open_sqlite
from smart.interfaces.web.csrf import get_csrf_token, require_csrf_token
from smart.interfaces.web.error_handlers import current_actor, domain_error_status

bp = Blueprint("reserve", __name__, url_prefix="/reserve")
DB = None
page = None
CONTAINER: AppContainer | None = None
CSRF_SESSION_KEY = "reserve_csrf"


def _container() -> AppContainer:
    if CONTAINER is None:
        return build_container(DB)
    return CONTAINER


def db():
    return open_sqlite(DB, timeout_seconds=15)


def setup(database, render):
    global DB, page, CONTAINER
    DB = database
    page = render
    CONTAINER = build_container(database)
    with db() as c:
        c.executescript(
            """CREATE TABLE IF NOT EXISTS reserve_settings(
                   id INTEGER PRIMARY KEY CHECK(id=1),
                   opening_cents INTEGER NOT NULL DEFAULT 0,
                   opening_date TEXT NOT NULL
               );
               CREATE TABLE IF NOT EXISTS reserve_entries(
                   id INTEGER PRIMARY KEY,
                   date TEXT NOT NULL,
                   description TEXT NOT NULL,
                   category TEXT NOT NULL DEFAULT '',
                   counterparty TEXT NOT NULL DEFAULT '',
                   voucher TEXT NOT NULL DEFAULT '',
                   received_cents INTEGER NOT NULL DEFAULT 0 CHECK(received_cents>=0),
                   paid_cents INTEGER NOT NULL DEFAULT 0 CHECK(paid_cents>=0),
                   note TEXT NOT NULL DEFAULT '',
                   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                   CHECK((received_cents>0 AND paid_cents=0) OR (paid_cents>0 AND received_cents=0))
               );
               CREATE INDEX IF NOT EXISTS ix_reserve_date ON reserve_entries(date,id);"""
        )


def amt(x, allow_negative: bool = False) -> int:
    """Backward-compatible wrapper around Money value object."""
    return Money.from_decimal_input(
        x, allow_negative=allow_negative, allow_zero=True, error_message="مبلغ غير صالح"
    ).cents


def f(n: int) -> str:
    return Money(int(n or 0)).format()


def manager() -> None:
    if not manager_like():
        abort(403)


def primary_balance(c=None) -> int:
    """Main treasury CURRENT balance (in cents) using the shared layered query."""
    from smart.application.reserve.use_cases import compute_main_treasury_balance_cents

    container = _container()
    with container.uow_factory() as uow:
        return compute_main_treasury_balance_cents(uow, container.clock)


@bp.route("/", methods=["GET", "POST"])
def home():
    manager()
    container = _container()
    actor = current_actor()

    if request.method == "POST":
        require_csrf_token(
            session_key=CSRF_SESSION_KEY,
            form_field="csrf",
            fallback_fields=("csrf_token",),
        )
        action = request.form.get("action")
        try:
            if action == "opening":
                container.set_reserve_opening.execute(
                    actor,
                    request.form.get("opening"),
                    request.form.get("opening_date"),
                )
            elif action == "entry":
                container.add_reserve_entry.execute(
                    actor,
                    raw_date=request.form.get("entry_date"),
                    description=request.form.get("description"),
                    raw_received=request.form.get("received", "0"),
                    raw_paid=request.form.get("paid", "0"),
                    category=request.form.get("category", ""),
                    counterparty=request.form.get("counterparty", ""),
                    voucher=request.form.get("voucher", ""),
                    note=request.form.get("note", ""),
                )
            else:
                abort(400)
        except DomainError as exc:
            if domain_error_status(exc) == 403:
                abort(403)
            flash(exc.message)
            return redirect(url_for(".home"))
        flash("تم الحفظ داخل الخزينة المجنبة فقط.")
        return redirect(url_for(".home"))

    summary = container.get_reserve_summary.execute(actor)
    csrf_tok = get_csrf_token(CSRF_SESSION_KEY)
    return page(
        "الخزينة المجنبة – حساب مستقل",
        'reserve/home.html',
        setting=summary.settings,
        opening=summary.opening_cents,
        inc=summary.total_in_cents,
        out=summary.total_out_cents,
        balance=summary.balance_cents,
        main=summary.main_balance_cents,
        rows=summary.rows,
        f=f,
        today=container.clock.today().isoformat(),
        token=csrf_tok,
    )


@bp.route("/export.csv")
def export():
    manager()
    entries = _container().list_reserve_entries.execute(current_actor())
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(["التاريخ", "البيان", "التصنيف", "المتعامل", "رقم الإذن", "وارد", "منصرف", "ملاحظات"])
    for x in entries:
        writer.writerow(
            [
                x.date,
                x.description,
                x.category,
                x.counterparty,
                x.voucher,
                x.received_cents / 100,
                x.paid_cents / 100,
                x.note,
            ]
        )
    return Response(
        "\ufeff" + stream.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=reserve_cash.csv"},
    )

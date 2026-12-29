# -*- coding: utf-8 -*-
"""
نظام تسجيل التجار  CICO (مفتاح يبدأ بـ H)  و  PSP / قبول البطاقات (مفتاح يبدأ بـ SM)
ملفات 1* = طلبات | ملفات 2* = ردود | ملفات 3* = عمليات
"""
import argparse
import json
import os
import secrets
from flask import Flask, request

from merchant_app.infrastructure.db import close_db, ensure_dirs, get_db, init_db
from merchant_app.presentation.context import PERM_RULES, can, cur_gov, cur_month
from merchant_app.presentation.routes import dashboard, merchants, transactions, uploads

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def create_merchant_app(secret_key: str | None = None, template_dir: str | None = None):
    """Factory wrapper for mounting the modular Merchant sub-app inside unified_server."""
    from jinja2 import FileSystemLoader
    tpl = template_dir or os.path.join(BASE_DIR, "templates")
    app.template_folder = tpl
    app.jinja_loader = FileSystemLoader(tpl)
    if secret_key:
        app.secret_key = secret_key
    return app

ensure_dirs()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    MAX_CONTENT_LENGTH=300 * 1024 * 1024,
    SESSION_COOKIE_NAME="merchant_filters",
    SESSION_COOKIE_PATH="/merchant-system",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)

app.teardown_appcontext(close_db)
app.register_blueprint(dashboard.bp)
app.register_blueprint(merchants.bp)
app.register_blueprint(transactions.bp)
app.register_blueprint(uploads.bp)


@app.before_request
def guard():
    if not can(PERM_RULES.get(request.endpoint, "merchants_view")):
        return ("ليست لديك صلاحية لهذا الإجراء", 403)



# --- LEGACY_ENDPOINT_ALIASES_START ---
def _register_merchant_endpoint_aliases(flask_app) -> None:
    aliases = {'dashboard': 'dashboard.dashboard', 'set_filters': 'dashboard.set_filters', 'set_gov': 'dashboard.set_gov', 'merchants': 'merchants.merchants', 'merchant': 'merchants.merchant', 'edit_merchant': 'merchants.edit_merchant', 'reject_merchant': 'merchants.reject_merchant', 'unreject_merchant': 'merchants.unreject_merchant', 'add_response': 'merchants.add_response', 'delete_key': 'merchants.delete_key', 'transactions': 'transactions.transactions', 'upload': 'uploads.upload', 'batches': 'uploads.batches', 'delete_batch': 'uploads.delete_batch'}
    rules_by_ep = {r.endpoint: r for r in flask_app.url_map.iter_rules()}
    for old_ep, new_ep in aliases.items():
        if old_ep in flask_app.view_functions:
            continue
        rule = rules_by_ep.get(new_ep)
        if not rule:
            continue
        methods = [m for m in rule.methods if m not in ('HEAD', 'OPTIONS')]
        flask_app.add_url_rule(rule.rule, endpoint=old_ep, view_func=flask_app.view_functions[new_ep], methods=methods)

_register_merchant_endpoint_aliases(app)
# --- LEGACY_ENDPOINT_ALIASES_END ---

@app.context_processor
def inject_perms():
    role = request.environ.get("smart.role")
    return dict(
        can_add=can("merchants_add"),
        can_delete=can("merchants_delete"),
        can_edit=can("merchants_edit"),
        can_view_mills=can("mills_view"),
        smart_role=role,
        smart_account=request.environ.get("smart.account", ""),
        smart_nav=json.loads(request.environ.get("smart.nav") or "[]"),
    )


@app.context_processor
def inject_gov():
    db = get_db()
    opts = [
        r[0]
        for r in db.execute(
            "SELECT g FROM (SELECT governorate g FROM mch_merchants UNION SELECT gov FROM mch_transactions) "
            "WHERE g IS NOT NULL AND g<>'' ORDER BY g"
        )
    ]
    months = [
        r[0]
        for r in db.execute(
            "SELECT m FROM (SELECT substr(local_date,1,7) m FROM mch_transactions UNION "
            "SELECT substr(created_at,1,7) FROM mch_merchants UNION SELECT substr(uploaded_at,1,7) FROM mch_batches) "
            "WHERE m IS NOT NULL AND m<>'' ORDER BY m DESC"
        )
    ]
    return dict(gov_options=opts, gov_current=cur_gov(), month_options=months, month_current=cur_month())


@app.template_filter("num")
def f_num(v, d=0):
    try:
        v = float(v or 0)
    except (TypeError, ValueError):
        return v
    return f"{v:,.{d}f}"


@app.template_filter("money")
def f_money(v):
    return f_num(v, 2)


KIND_AR = {"request": "طلب", "response": "رد", "merchants_export": "تحديث التجار (ملف مُصدّر)", "transactions": "عمليات"}


@app.template_filter("kind_ar")
def f_kind(v):
    return KIND_AR.get(v, v)


init_db()

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true", help="Explicitly opt-in to running Flask dev server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5001)
    args = parser.parse_args()
    if args.run or os.getenv("RUN_FLASK") == "1":
        app.run(host=args.host, port=args.port, debug=False)

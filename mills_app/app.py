import argparse
import json
import os
import secrets
from flask import Flask, request

from mills_app.application.import_service import import_mills, import_transactions
from mills_app.infrastructure.db import conn, ensure_dirs, init_db
from mills_app.infrastructure.repositories.mills_repository import duplicate_sql, month_comparison
from mills_app.presentation.context import can, current_region, is_luxor_staff, month_range, selected_month
from mills_app.presentation.routes import analytics, api, exports, imports, mills_admin

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

def create_mills_app(template_dir: str | None = None, static_dir: str | None = None):
    """Factory wrapper for mounting the modular Mills sub-app inside unified_server."""
    from jinja2 import FileSystemLoader
    tpl = template_dir or os.path.join(BASE_DIR, "templates")
    stc = static_dir or os.path.join(BASE_DIR, "static")
    app.template_folder = tpl
    app.jinja_loader = FileSystemLoader(tpl)
    app.static_folder = stc
    return app

ensure_dirs()

app = Flask(__name__)
app.secret_key = os.getenv("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_NAME="mills_filters",
    SESSION_COOKIE_PATH="/mills-analytics",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_UPLOAD_MB", "80")) * 1024 * 1024

app.register_blueprint(analytics.bp)
app.register_blueprint(mills_admin.bp)
app.register_blueprint(imports.bp)
app.register_blueprint(exports.bp)
app.register_blueprint(api.bp)



# --- LEGACY_ENDPOINT_ALIASES_START ---
def _register_legacy_endpoint_aliases(flask_app) -> None:
    aliases = {'dashboard': 'analytics.dashboard', 'transactions': 'analytics.transactions', 'alerts': 'analytics.alerts', 'duplicates': 'analytics.duplicates', 'settings': 'analytics.settings', 'select_month': 'analytics.select_month', 'select_region': 'analytics.select_region', 'health': 'analytics.health', 'mills': 'mills_admin.mills', 'add_mill_manual': 'mills_admin.add_mill_manual', 'cleanup': 'mills_admin.cleanup', 'uploads': 'imports.uploads', 'reconcile': 'imports.reconcile', 'delete_upload_history': 'imports.delete_upload_history', 'download_import_issues': 'imports.download_import_issues', 'export_cards_daily': 'exports.export_cards_daily', 'export_provinces_monthly': 'exports.export_provinces_monthly', 'export_mills_monthly': 'exports.export_mills_monthly', 'export_duplicate_details': 'exports.export_duplicate_details', 'export_transactions': 'exports.export_transactions', 'export_alerts': 'exports.export_alerts', 'openapi': 'api.openapi', 'import_jobs_api': 'api.import_jobs_api', 'api_stats': 'api.api_stats', 'api_transactions': 'api.api_transactions', 'api_alerts': 'api.api_alerts'}
    rules_by_ep = {r.endpoint: r for r in flask_app.url_map.iter_rules()}
    for old_ep, new_ep in aliases.items():
        if old_ep in flask_app.view_functions:
            continue
        rule = rules_by_ep.get(new_ep)
        if not rule:
            continue
        methods = [m for m in rule.methods if m not in ('HEAD', 'OPTIONS')]
        flask_app.add_url_rule(rule.rule, endpoint=old_ep, view_func=flask_app.view_functions[new_ep], methods=methods)

_register_legacy_endpoint_aliases(app)
# --- LEGACY_ENDPOINT_ALIASES_END ---

@app.context_processor
def region_context():
    with conn() as c:
        regions = [r[0] for r in c.execute("SELECT DISTINCT region FROM mills_profile WHERE trim(region)<>'' ORDER BY region")]
    m_start, m_end = month_range()
    return {
        "selected_region": current_region(),
        "available_regions": (["الأقصر"] if is_luxor_staff() else regions),
        "selected_month": selected_month(),
        "month_start": m_start,
        "month_end": m_end,
        "is_luxor_staff": is_luxor_staff(),
        "can_add": can("mills_add"),
        "can_delete": can("mills_delete"),
        "can_settings": can("mills_settings"),
        "smart_nav": json.loads(request.environ.get("smart.nav") or "[]"),
        "current_path": request.path,
    }


@app.template_filter("egp")
def egp(cents):
    return f"{(cents or 0)/100:,.2f}"


@app.template_filter("number")
def number(v):
    return f"{v or 0:,}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-import", type=str, help="Excel path for first import")
    parser.add_argument("--no-run", action="store_true")
    parser.add_argument("--run", action="store_true", help="Explicitly opt-in to running the Flask dev server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    init_db()
    if args.init_import:
        print("Importing mills...", flush=True)
        print(import_mills(args.init_import), flush=True)
        print("Importing transactions...", flush=True)
        print(import_transactions(args.init_import), flush=True)
    if not args.no_run and (args.run or os.getenv("RUN_FLASK") == "1"):
        app.run(host=args.host, port=args.port, debug=False)
else:
    init_db()
def _register_legacy_aliases():
    aliases = {
        "download_import_issues": "imports.download_import_issues",
        "delete_upload_history": "imports.delete_upload_history",
        "reconcile": "imports.reconcile",
        "uploads": "imports.uploads",
        "export_transactions": "exports.export_transactions",
        "export_alerts": "exports.export_alerts",
        "export_cards_daily": "exports.export_cards_daily",
        "export_mills_monthly": "exports.export_mills_monthly",
        "export_provinces_monthly": "exports.export_provinces_monthly",
        "export_duplicate_details": "exports.export_duplicate_details",
        "add_mill_manual": "mills_admin.add_mill_manual",
        "cleanup": "mills_admin.cleanup",
        "mills": "mills_admin.mills",
        "select_month": "analytics.select_month",
        "select_region": "analytics.select_region",
        "settings": "analytics.settings",
        "duplicates": "analytics.duplicates",
        "alerts": "analytics.alerts",
        "transactions": "analytics.transactions",
        "dashboard": "analytics.dashboard",
    }
    for rule in list(app.url_map.iter_rules()):
        target = aliases.get(rule.endpoint.split(".")[-1])
        if target and rule.endpoint == target and rule.endpoint != aliases.get(rule.endpoint):
            pass
    for old_ep, new_ep in aliases.items():
        if old_ep in app.view_functions:
            continue
        target_rule = next((r for r in app.url_map.iter_rules() if r.endpoint == new_ep), None)
        if target_rule:
            app.add_url_rule(
                target_rule.rule,
                endpoint=old_ep,
                view_func=app.view_functions[new_ep],
                methods=[m for m in target_rule.methods if m not in ("HEAD", "OPTIONS")],
            )

_register_legacy_aliases()

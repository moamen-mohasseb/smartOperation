"""
Patch utility for SMART_V5_Refactor_Services_Templates:
1) Registers backward-compatible endpoint aliases inside mills_app/app.py
   (and optionally merchant_app/app.py) so templates don't crash with BuildError.
2) Updates url_for(...) calls across mills_app/templates/*.html.
Usage:
    python patch_mills_endpoints.py "F:\ready to upload\smartOperation\1\SMART_V5_Refactor_Services_Templates"
"""
import argparse
import pathlib
import re
import sys

MILLS_ALIASES = {
    "dashboard": "analytics.dashboard",
    "transactions": "analytics.transactions",
    "alerts": "analytics.alerts",
    "duplicates": "analytics.duplicates",
    "settings": "analytics.settings",
    "select_month": "analytics.select_month",
    "select_region": "analytics.select_region",
    "health": "analytics.health",
    "mills": "mills_admin.mills",
    "add_mill_manual": "mills_admin.add_mill_manual",
    "cleanup": "mills_admin.cleanup",
    "uploads": "imports.uploads",
    "reconcile": "imports.reconcile",
    "delete_upload_history": "imports.delete_upload_history",
    "download_import_issues": "imports.download_import_issues",
    "export_cards_daily": "exports.export_cards_daily",
    "export_provinces_monthly": "exports.export_provinces_monthly",
    "export_mills_monthly": "exports.export_mills_monthly",
    "export_duplicate_details": "exports.export_duplicate_details",
    "export_transactions": "exports.export_transactions",
    "export_alerts": "exports.export_alerts",
    "openapi": "api.openapi",
    "import_jobs_api": "api.import_jobs_api",
    "api_stats": "api.api_stats",
    "api_transactions": "api.api_transactions",
    "api_alerts": "api.api_alerts",
}

ALIAS_BLOCK_MARKER = "# --- LEGACY_ENDPOINT_ALIASES_START ---"
ALIAS_BLOCK_END = "# --- LEGACY_ENDPOINT_ALIASES_END ---"


def patch_mills_app(root: pathlib.Path) -> None:
    app_py = root / "mills_app" / "app.py"
    if not app_py.is_file():
        print(f"[SKIP] Missing {app_py}")
        return
    src = app_py.read_text(encoding="utf-8")
    if ALIAS_BLOCK_MARKER in src:
        print(f"[OK] Aliases already present in {app_py}")
        return

    alias_code = (
        f"\n{ALIAS_BLOCK_MARKER}\n"
        "def _register_legacy_endpoint_aliases(flask_app) -> None:\n"
        f"    aliases = {MILLS_ALIASES!r}\n"
        "    rules_by_ep = {r.endpoint: r for r in flask_app.url_map.iter_rules()}\n"
        "    for old_ep, new_ep in aliases.items():\n"
        "        if old_ep in flask_app.view_functions:\n"
        "            continue\n"
        "        rule = rules_by_ep.get(new_ep)\n"
        "        if not rule:\n"
        "            continue\n"
        "        methods = [m for m in rule.methods if m not in ('HEAD', 'OPTIONS')]\n"
        "        flask_app.add_url_rule(rule.rule, endpoint=old_ep, view_func=flask_app.view_functions[new_ep], methods=methods)\n"
        "\n"
        "_register_legacy_endpoint_aliases(app)\n"
        f"{ALIAS_BLOCK_END}\n"
    )

    anchor = "@app.context_processor"
    if anchor in src:
        src = src.replace(anchor, alias_code + "\n" + anchor, 1)
    else:
        src = src + alias_code
    app_py.write_text(src, encoding="utf-8")
    print(f"[PATCHED] {app_py}")


def patch_templates(root: pathlib.Path) -> None:
    tpl_dir = root / "mills_app" / "templates"
    if not tpl_dir.is_dir():
        print(f"[SKIP] Missing {tpl_dir}")
        return
    updated = 0
    for html in sorted(tpl_dir.rglob("*.html")):
        txt = html.read_text(encoding="utf-8")
        orig = txt
        for old_ep, new_ep in MILLS_ALIASES.items():
            txt = re.sub(
                rf"url_for\(\s*([\"\']){re.escape(old_ep)}\1",
                rf"url_for(\g<1>{new_ep}\g<1>",
                txt,
            )
        if txt != orig:
            html.write_text(txt, encoding="utf-8")
            updated += 1
            print(f"[UPDATED] {html.relative_to(root)}")
    print(f"[DONE] Templates updated: {updated}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("project_root", nargs="?", default=".")
    args = parser.parse_args()
    root = pathlib.Path(args.project_root).resolve()
    patch_mills_app(root)
    patch_templates(root)


if __name__ == "__main__":
    main()

"""Architectural fitness test enforcing the Clean Architecture Dependency Rule."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOMAIN_DIR = ROOT / "smart" / "domain"
APP_DIR = ROOT / "smart" / "application"

FORBIDDEN_IN_DOMAIN = (
    "flask",
    "sqlite3",
    "openpyxl",
    "waitress",
    "werkzeug",
    "jinja2",
    "smart.application",
    "smart.infrastructure",
    "smart.interfaces",
    "smart.bootstrap",
)

FORBIDDEN_IN_APPLICATION = (
    "flask",
    "sqlite3",
    "openpyxl",
    "waitress",
    "werkzeug",
    "jinja2",
    "smart.infrastructure",
    "smart.interfaces",
    "smart.bootstrap",
)


def _imported_modules(py_file: Path) -> list[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.append(node.module)
    return found


def _is_forbidden(mod: str, forbidden: tuple[str, ...]) -> bool:
    return any(mod == f or mod.startswith(f + ".") for f in forbidden)


def test_domain_layer_has_no_framework_or_outer_layer_imports():
    violations: list[str] = []
    for py_file in sorted(DOMAIN_DIR.rglob("*.py")):
        for mod in _imported_modules(py_file):
            if _is_forbidden(mod, FORBIDDEN_IN_DOMAIN):
                violations.append(f"{py_file.relative_to(ROOT)} imports {mod}")
    assert not violations, "Domain dependency violations:\n" + "\n".join(violations)


def test_application_layer_has_no_framework_or_infra_imports():
    violations: list[str] = []
    for py_file in sorted(APP_DIR.rglob("*.py")):
        for mod in _imported_modules(py_file):
            if _is_forbidden(mod, FORBIDDEN_IN_APPLICATION):
                violations.append(f"{py_file.relative_to(ROOT)} imports {mod}")
    assert not violations, "Application dependency violations:\n" + "\n".join(violations)

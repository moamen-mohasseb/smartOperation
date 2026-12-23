"""Clean WSGI entry point for SMART using smart.config and migrator."""
from __future__ import annotations

from pathlib import Path

from waitress import serve

from smart.config import AppConfig
from smart.infrastructure.db.migrator import apply_migrations


def main() -> None:
    cfg = AppConfig.from_root(Path(__file__).resolve().parent)
    if not cfg.db_path.is_file():
        raise RuntimeError(f"Database not found: {cfg.db_path}")
    apply_migrations(cfg.db_path, cfg.root_dir / "migrations")

    from unified_server import application

    print(f"SMART Server -> http://{cfg.server.public_ip}:{cfg.server.port}", flush=True)
    serve(application, host=cfg.server.host, port=cfg.server.port, threads=8)


if __name__ == "__main__":
    main()

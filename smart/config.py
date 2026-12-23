"""Central application configuration loader (no Flask/SQLite imports)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ServerSettings:
    host: str = "0.0.0.0"
    port: int = 5055
    public_ip: str = "127.0.0.1"


@dataclass(frozen=True)
class AppConfig:
    root_dir: Path
    db_path: Path
    secret_file: Path
    network_config_path: Path
    server: ServerSettings

    @classmethod
    def from_root(cls, root_dir: Path | str | None = None) -> "AppConfig":
        root = Path(root_dir).resolve() if root_dir else Path(__file__).resolve().parent.parent
        db_env = os.environ.get("SMART_DB") or os.environ.get("MILLS_DB")
        db_path = Path(db_env).resolve() if db_env else root / "smart.db"
        secret_env = os.environ.get("SMART_SECRET_FILE")
        secret_file = Path(secret_env).resolve() if secret_env else root / ".smart_secret"
        net_path = root / "network_settings.json"
        return cls(
            root_dir=root,
            db_path=db_path,
            secret_file=secret_file,
            network_config_path=net_path,
            server=load_server_settings(net_path),
        )


def load_server_settings(config_path: Path) -> ServerSettings:
    try:
        raw = json.loads(config_path.read_text(encoding="utf8"))
    except (OSError, ValueError):
        raw = {}
    return ServerSettings(
        host=str(raw.get("host", "0.0.0.0")),
        port=int(raw.get("port", 5055)),
        public_ip=str(raw.get("public_ip", "127.0.0.1")),
    )

import os
from flask import Flask


def should_run_dev_server() -> bool:
    return os.getenv("RUN_FLASK", "0") == "1"


def run_if_opted_in(app: Flask, default_port: int = 5000) -> None:
    if should_run_dev_server():
        host = os.getenv("FLASK_HOST", "127.0.0.1")
        port = int(os.getenv("FLASK_PORT", str(default_port)))
        debug = os.getenv("FLASK_DEBUG", "0") == "1"
        app.run(host=host, port=port, debug=debug)

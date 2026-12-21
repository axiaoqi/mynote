from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta
from pathlib import Path

from flask import Flask
from werkzeug.security import generate_password_hash

from .db import close_db, init_app_database
from .routes import api, pages
from .mfa import init_security
from .vault import init_vault_database
from .backups import init_backup_database, start_backup_worker


def code_version(root: Path) -> str:
    """When the program files were last updated, shown in Settings as the running version.

    Docker keeps file times when it copies the project into the image, so after a rebuild
    this shows when the newest file was pulled or changed. If Settings still shows an older
    time after an update, the running container was not replaced by the new build.
    """
    latest = 0.0
    for folder in ("mynote", "static", "templates"):
        for path in (root / folder).rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                latest = max(latest, path.stat().st_mtime)
    return datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M") if latest else "未知"


def _persistent_secret(instance_path: Path) -> str:
    secret_file = instance_path / ".secret_key"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    value = secrets.token_hex(32)
    secret_file.write_text(value, encoding="utf-8")
    return value


def create_app(test_config: dict | None = None) -> Flask:
    project_root = Path(__file__).resolve().parent.parent
    configured_instance = (
        os.environ.get("MYNOTE_INSTANCE_PATH")
        if test_config is None
        else test_config.get("INSTANCE_PATH")
    )
    instance_path = Path(configured_instance) if configured_instance else project_root / "instance"
    instance_path.mkdir(parents=True, exist_ok=True)
    (instance_path / "uploads").mkdir(parents=True, exist_ok=True)

    app = Flask(
        __name__,
        instance_path=str(instance_path),
        instance_relative_config=False,
        template_folder=str(project_root / "templates"),
        static_folder=str(project_root / "static"),
    )
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("MYNOTE_SECRET_KEY") or _persistent_secret(instance_path),
        DATABASE=str(instance_path / "mynote.sqlite3"),
        UPLOAD_FOLDER=str(instance_path / "uploads"),
        MAX_CONTENT_LENGTH=64 * 1024 * 1024,
        MAX_IMAGE_SIZE=10 * 1024 * 1024,
        DUMMY_PASSWORD_HASH=generate_password_hash(secrets.token_urlsafe(32)),
        LOGIN_MAX_FAILURES=3,
        LOGIN_FAILURE_WINDOW_SECONDS=15 * 60,
        LOGIN_BLOCK_SECONDS=15 * 60,
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        SESSION_REFRESH_EACH_REQUEST=True,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("MYNOTE_HTTPS_ONLY", "0") == "1",
        MFA_ENCRYPTION_KEY=os.environ.get("MYNOTE_MFA_ENCRYPTION_KEY"),
        MFA_MAX_FAILURES=5,
        JSON_AS_ASCII=False,
    )
    if test_config:
        app.config.update(test_config)

    def asset_version(filename: str) -> str:
        asset_path = Path(app.static_folder) / filename
        try:
            return f"{asset_path.stat().st_mtime_ns:x}"
        except OSError:
            return "missing"

    app.jinja_env.globals["asset_version"] = asset_version
    app.jinja_env.globals["app_version"] = code_version(Path(app.root_path).parent)

    app.teardown_appcontext(close_db)
    app.register_blueprint(pages)
    app.register_blueprint(api)
    init_security(app)

    with app.app_context():
        init_app_database()
        init_vault_database()
        init_backup_database()

    start_backup_worker(app)

    return app

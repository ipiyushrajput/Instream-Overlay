"""Bring the database schema up to date — the one path every environment takes.

Run by ``db.init()`` at startup and, before the service restarts, by deploy/install.sh:

    cd backend && .venv/bin/python -m app.migrate

A database built before migrations existed (by ``metadata.create_all``) has the tables
but no ``alembic_version`` row. Upgrading it from nothing would fail on "table exists",
so it is stamped at the baseline revision first, which describes exactly those tables.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine

from . import config

log = logging.getLogger("overlay.migrate")

BASELINE = "0001_initial"
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config() -> Config:
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    # Absolute, so the service (WorkingDirectory=backend) and a shell anywhere agree.
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    return cfg


def ensure_database() -> None:
    """Create DB_NAME if it is missing. A user granted ALL ON <db>.* may do this for its
    own database, so this works on a shared RDS instance too."""
    server = create_engine(config.db_url(include_db=False), pool_pre_ping=True)
    try:
        with server.connect() as conn:
            conn.exec_driver_sql(
                f"CREATE DATABASE IF NOT EXISTS `{config.DB_NAME}` CHARACTER SET utf8mb4")
            conn.commit()
    finally:
        server.dispose()


def upgrade(engine: Engine) -> str:
    """Upgrade to head; returns the revision the database is now at."""
    cfg = _alembic_config()
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        tables = set(inspect(conn).get_table_names())
        if "alembic_version" not in tables and "channels" in tables:
            log.info("existing schema without migration history: stamping %s", BASELINE)
            command.stamp(cfg, BASELINE)
        command.upgrade(cfg, "head")
        row = conn.exec_driver_sql("SELECT version_num FROM alembic_version").first()
    return row[0] if row else "none"


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s | %(message)s")
    if not config.DB_ENABLED:
        print("DB_ENABLED=0: no database to migrate.")
        return 0
    try:
        config.require_settings()
        ensure_database()
        engine = create_engine(config.db_url(), pool_pre_ping=True)
        try:
            revision = upgrade(engine)
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001 — report, never print a credential
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    print(f"database {config.DB_NAME} at {config.DB_HOST}:{config.DB_PORT} is at revision {revision}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

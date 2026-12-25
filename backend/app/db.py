"""MySQL persistence for channels and overlays (SQLAlchemy Core).

Channels and overlays are stored as rows with a JSON payload carrying the full
Pydantic model, so the schema stays simple while the rich objects round-trip
intact. The in-memory store remains the hot path; this module mirrors writes and
loads everything back on startup. If the database is unreachable the app logs a
warning and continues in-memory (set ``DB_ENABLED=0`` to skip MySQL entirely).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (Boolean, Column, DateTime, Float, Integer, MetaData, String, Table, Text,
                        create_engine, delete, func, insert, select, text, update)
from sqlalchemy.dialects.mysql import LONGTEXT
from sqlalchemy.engine import Engine

from . import config

log = logging.getLogger("overlay.db")

metadata = MetaData()

channels = Table(
    "channels", metadata,
    Column("id", String(64), primary_key=True),
    Column("name", String(255)),
    Column("master_url", Text),
    Column("data", Text),                      # JSON: full Channel model
    Column("created_at", DateTime, server_default=func.now()),
)

overlays = Table(
    "overlays", metadata,
    Column("id", String(64), primary_key=True),
    Column("channel_id", String(64), index=True),
    Column("data", Text),                      # JSON: full OverlayEvent model
    Column("created_at", DateTime, server_default=func.now()),
)

# One row per master-manifest hit (a viewer session).
sessions = Table(
    "sessions", metadata,
    Column("id", String(64), primary_key=True),        # uid / session id
    Column("channel_id", String(64), index=True),
    Column("session_start", DateTime),
    Column("user_agent", Text),
    Column("remote_ip", String(64)),
    Column("created_at", DateTime, server_default=func.now()),
)

# One row per overlay that was actually delivered (its segments injected).
deliveries = Table(
    "overlay_deliveries", metadata,
    Column("overlay_id", String(64), primary_key=True),
    Column("channel_id", String(64), index=True),
    Column("overlay_type", String(32)),
    Column("segments", Integer),
    Column("status", String(16)),
    Column("delivered_at", DateTime, server_default=func.now()),
)

# The overlay library: images operators can schedule, per overlay type. Built-in
# images live in the code (app/art/defaults); their rows only record whether an
# operator made them the type's default.
assets = Table(
    "overlay_assets", metadata,
    Column("id", String(64), primary_key=True),
    Column("overlay_type", String(32), index=True),
    Column("name", String(255)),
    Column("filename", String(255)),
    Column("width", Integer),
    Column("height", Integer),
    Column("sha256", String(64)),
    Column("builtin", Boolean, nullable=False, default=False),
    Column("is_default", Boolean, nullable=False, default=False),
    Column("created_at", DateTime, server_default=func.now()),
    # Motion art (animated image or video clip): its loop length, whether it has
    # sound, and the still the console shows for it.
    Column("motion", Boolean, nullable=False, default=False),
    Column("duration", Float, nullable=True),
    Column("has_audio", Boolean, nullable=False, default=False),
    Column("poster", String(255), nullable=True),
)

# Automation rules (JSON payload, like channels and overlays).
rules = Table(
    "overlay_rules", metadata,
    Column("id", String(64), primary_key=True),
    Column("channel_id", String(64), index=True),
    Column("data", Text),
    Column("created_at", DateTime, server_default=func.now()),
)

# Ad breaks seen in each channel's stream: what overlays were kept out of, and the
# history the tracking dashboard shows.
ad_breaks = Table(
    "ad_breaks", metadata,
    Column("id", String(96), primary_key=True),
    Column("channel_id", String(64), index=True),
    Column("start_pdt", DateTime),
    Column("end_pdt", DateTime, nullable=True),
    Column("source", String(64)),
    Column("planned_duration", Float, nullable=True),
    Column("closed_by", String(64), nullable=True),
    Column("created_at", DateTime, server_default=func.now()),
)

# Per-overlay delivery tracking (as-run, impressions, skips); see tracking.py.
# The payload can hold thousands of viewer ids, hence LONGTEXT on MySQL.
_LONG = Text().with_variant(LONGTEXT(), "mysql")
tracking = Table(
    "overlay_tracking", metadata,
    Column("overlay_id", String(64), primary_key=True),
    Column("channel_id", String(64), index=True),
    Column("aired_at", DateTime, nullable=True, index=True),
    Column("data", _LONG),
    Column("updated_at", DateTime, server_default=func.now(), onupdate=func.now()),
)

alerts = Table(
    "alerts", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("channel_id", String(64), index=True),
    Column("at", DateTime, index=True),
    Column("kind", String(32)),
    Column("severity", String(16)),
    Column("overlay_id", String(64), nullable=True),
    Column("message", Text),
)

_engine: Optional[Engine] = None


def init() -> bool:
    """Create the database (if missing) and bring its schema to the latest migration.
    Returns True if the DB is usable, False if we should fall back to in-memory only.

    The schema is owned by Alembic (backend/alembic), not create_all: create_all adds
    missing tables but never alters an existing one, so a changed column would silently
    never reach a deployed database."""
    global _engine
    if not config.DB_ENABLED:
        log.info("DB disabled (DB_ENABLED=0) — running in-memory only")
        return False
    try:
        from . import migrate  # alembic is only needed when a database is in use
        migrate.ensure_database()
        _engine = create_engine(config.db_url(), pool_pre_ping=True, pool_recycle=280)
        revision = migrate.upgrade(_engine)
        log.info("MySQL ready at %s:%s/%s (schema %s)",
                 config.DB_HOST, config.DB_PORT, config.DB_NAME, revision)
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("MySQL unavailable (%s) — falling back to in-memory store", exc)
        _engine = None
        return False


def available() -> bool:
    return _engine is not None


def ping() -> tuple[bool, str]:
    """Round-trip a trivial query. ``available()`` only says an engine was
    built at startup; this says the database is answering now, which is what a
    health check has to report — a DB that died after startup still has an
    engine."""
    if _engine is None:
        return (False, "disabled" if not config.DB_ENABLED else "not initialised")
    try:
        with _engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return (True, "ok")
    except Exception as exc:  # noqa: BLE001
        return (False, str(exc)[:200])


# --- channels --------------------------------------------------------------

def upsert_channel(channel) -> None:
    if _engine is None:
        return
    payload = channel.model_dump(mode="json")
    body = json.dumps(payload)
    try:
        with _engine.begin() as conn:
            exists = conn.execute(
                select(channels.c.id).where(channels.c.id == channel.id)).first()
            if exists:
                conn.execute(update(channels).where(channels.c.id == channel.id)
                             .values(name=channel.name, master_url=channel.master_url, data=body))
            else:
                conn.execute(insert(channels).values(
                    id=channel.id, name=channel.name,
                    master_url=channel.master_url, data=body))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_channel failed: %s", exc)


def delete_channel(channel_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(overlays).where(overlays.c.channel_id == channel_id))
            conn.execute(delete(channels).where(channels.c.id == channel_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_channel failed: %s", exc)


def load_channels() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(channels.c.data)).fetchall()
        return [json.loads(r[0]) for r in rows if r[0]]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_channels failed: %s", exc)
        return []


# --- overlays --------------------------------------------------------------

def upsert_overlay(overlay) -> None:
    if _engine is None:
        return
    body = json.dumps(overlay.model_dump(mode="json"))
    try:
        with _engine.begin() as conn:
            exists = conn.execute(
                select(overlays.c.id).where(overlays.c.id == overlay.id)).first()
            if exists:
                conn.execute(update(overlays).where(overlays.c.id == overlay.id).values(data=body))
            else:
                conn.execute(insert(overlays).values(
                    id=overlay.id, channel_id=overlay.channel_id, data=body))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_overlay failed: %s", exc)


def delete_overlay(overlay_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(overlays).where(overlays.c.id == overlay_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_overlay failed: %s", exc)


def load_overlays() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(overlays.c.data)).fetchall()
        return [json.loads(r[0]) for r in rows if r[0]]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_overlays failed: %s", exc)
        return []


# --- insights: sessions + overlay deliveries --------------------------------

def add_session(row: dict) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(insert(sessions).values(**row))
    except Exception as exc:  # noqa: BLE001
        log.warning("add_session failed: %s", exc)


def delete_channel_sessions(channel_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(sessions).where(sessions.c.channel_id == channel_id))
            conn.execute(delete(deliveries).where(deliveries.c.channel_id == channel_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_channel_sessions failed: %s", exc)


def load_sessions() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(
                sessions.c.id, sessions.c.channel_id, sessions.c.session_start,
                sessions.c.user_agent, sessions.c.remote_ip)).fetchall()
        return [{"id": r[0], "channel_id": r[1],
                 "session_start": r[2].isoformat() if r[2] else None,
                 "user_agent": r[3], "remote_ip": r[4]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_sessions failed: %s", exc)
        return []


def upsert_delivery(row: dict) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            exists = conn.execute(select(deliveries.c.overlay_id)
                                  .where(deliveries.c.overlay_id == row["overlay_id"])).first()
            if exists:
                conn.execute(update(deliveries)
                             .where(deliveries.c.overlay_id == row["overlay_id"])
                             .values(segments=row["segments"], status=row["status"]))
            else:
                conn.execute(insert(deliveries).values(**row))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_delivery failed: %s", exc)


def load_deliveries() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(
                deliveries.c.overlay_id, deliveries.c.channel_id,
                deliveries.c.overlay_type, deliveries.c.segments,
                deliveries.c.status)).fetchall()
        return [{"overlay_id": r[0], "channel_id": r[1], "overlay_type": r[2],
                 "segments": r[3], "status": r[4]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_deliveries failed: %s", exc)
        return []


# --- overlay library ---------------------------------------------------------

def _asset_row(row: dict) -> dict:
    created = row.get("created_at")
    if isinstance(created, str):
        try:
            from datetime import datetime
            created = datetime.fromisoformat(created)
        except ValueError:
            created = None
    return {"id": row["id"], "overlay_type": row["overlay_type"], "name": row["name"],
            "filename": row["filename"], "width": row.get("width"),
            "height": row.get("height"), "sha256": row.get("sha256"),
            "builtin": bool(row.get("builtin")), "is_default": bool(row.get("is_default")),
            "motion": bool(row.get("motion")), "duration": row.get("duration"),
            "has_audio": bool(row.get("has_audio")), "poster": row.get("poster"),
            **({"created_at": created.replace(tzinfo=None) if created else None}
               if created else {})}


def upsert_asset(row: dict) -> None:
    if _engine is None:
        return
    values = _asset_row(row)
    try:
        with _engine.begin() as conn:
            exists = conn.execute(select(assets.c.id).where(assets.c.id == row["id"])).first()
            if exists:
                values.pop("id")
                values.pop("created_at", None)
                conn.execute(update(assets).where(assets.c.id == row["id"]).values(**values))
            else:
                conn.execute(insert(assets).values(**values))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_asset failed: %s", exc)


def delete_asset(asset_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(assets).where(assets.c.id == asset_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_asset failed: %s", exc)


def load_assets() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(assets)).mappings().fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["builtin"] = bool(d["builtin"])
            d["is_default"] = bool(d["is_default"])
            d["motion"] = bool(d.get("motion"))
            d["has_audio"] = bool(d.get("has_audio"))
            d["created_at"] = (d["created_at"].replace(tzinfo=None).isoformat() + "+00:00"
                               if d.get("created_at") else None)
            out.append(d)
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("load_assets failed: %s", exc)
        return []


# --- automation rules -------------------------------------------------------------

def upsert_rule(rule) -> None:
    if _engine is None:
        return
    body = json.dumps(rule.model_dump(mode="json"))
    try:
        with _engine.begin() as conn:
            if conn.execute(select(rules.c.id).where(rules.c.id == rule.id)).first():
                conn.execute(update(rules).where(rules.c.id == rule.id).values(data=body))
            else:
                conn.execute(insert(rules).values(id=rule.id, channel_id=rule.channel_id, data=body))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_rule failed: %s", exc)


def delete_rule(rule_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(rules).where(rules.c.id == rule_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_rule failed: %s", exc)


def load_rules() -> list[dict]:
    if _engine is None:
        return []
    try:
        with _engine.connect() as conn:
            rows = conn.execute(select(rules.c.data)).fetchall()
        return [json.loads(r[0]) for r in rows if r[0]]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_rules failed: %s", exc)
        return []


# --- ad breaks ----------------------------------------------------------------------

def _naive(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt else None


def upsert_ad_break(channel_id: str, b) -> None:
    if _engine is None:
        return
    values = {"start_pdt": _naive(b.start), "end_pdt": _naive(b.end), "source": b.source[:64],
              "planned_duration": b.planned_duration,
              "closed_by": (b.closed_by or None) and b.closed_by[:64]}
    try:
        with _engine.begin() as conn:
            if conn.execute(select(ad_breaks.c.id).where(ad_breaks.c.id == b.id)).first():
                conn.execute(update(ad_breaks).where(ad_breaks.c.id == b.id).values(**values))
            else:
                conn.execute(insert(ad_breaks).values(id=b.id, channel_id=channel_id, **values))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_ad_break failed: %s", exc)


def load_ad_breaks(channel_id: str, since=None, limit: int = 500) -> list[dict]:
    if _engine is None:
        return []
    try:
        q = select(ad_breaks).where(ad_breaks.c.channel_id == channel_id)
        if since is not None:
            q = q.where(ad_breaks.c.start_pdt >= _naive(since))
        q = q.order_by(ad_breaks.c.start_pdt.desc()).limit(limit)
        with _engine.connect() as conn:
            rows = conn.execute(q).mappings().fetchall()
        out = []
        for r in rows:
            s = r["start_pdt"].replace(tzinfo=timezone.utc) if r["start_pdt"] else None
            e = r["end_pdt"].replace(tzinfo=timezone.utc) if r["end_pdt"] else None
            out.append({"id": r["id"], "start": s.isoformat() if s else None,
                        "end": e.isoformat() if e else None, "source": r["source"],
                        "planned_duration": r["planned_duration"], "closed_by": r["closed_by"],
                        "duration": (e - s).total_seconds() if s and e else None})
        return out
    except Exception as exc:  # noqa: BLE001
        log.warning("load_ad_breaks failed: %s", exc)
        return []


# --- delivery tracking --------------------------------------------------------------

def upsert_tracking(row: dict) -> None:
    if _engine is None:
        return
    aired = row.get("aired_from")
    values = {"channel_id": row.get("channel_id") or "", "data": json.dumps(row),
              "aired_at": _naive(datetime.fromisoformat(aired)) if aired else None}
    try:
        with _engine.begin() as conn:
            oid = row["overlay_id"]
            if conn.execute(select(tracking.c.overlay_id).where(tracking.c.overlay_id == oid)).first():
                conn.execute(update(tracking).where(tracking.c.overlay_id == oid).values(**values))
            else:
                conn.execute(insert(tracking).values(overlay_id=oid, **values))
    except Exception as exc:  # noqa: BLE001
        log.warning("upsert_tracking failed: %s", exc)


def load_tracking(channel_id, since) -> list[dict]:
    """Records for a channel (or all channels) that aired since ``since``, plus
    any that have not aired (skips only)."""
    if _engine is None:
        return []
    try:
        q = select(tracking.c.data).where(
            (tracking.c.aired_at >= _naive(since)) | (tracking.c.aired_at.is_(None)))
        if channel_id:
            q = q.where(tracking.c.channel_id == channel_id)
        with _engine.connect() as conn:
            rows = conn.execute(q).fetchall()
        return [json.loads(r[0]) for r in rows if r[0]]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_tracking failed: %s", exc)
        return []


def delete_tracking(channel_id: str) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(delete(tracking).where(tracking.c.channel_id == channel_id))
            conn.execute(delete(alerts).where(alerts.c.channel_id == channel_id))
    except Exception as exc:  # noqa: BLE001
        log.warning("delete_tracking failed: %s", exc)


def add_alert(a: dict) -> None:
    if _engine is None:
        return
    try:
        with _engine.begin() as conn:
            conn.execute(insert(alerts).values(
                channel_id=a["channel_id"], at=_naive(datetime.fromisoformat(a["at"])),
                kind=a["kind"][:32], severity=a["severity"][:16],
                overlay_id=a.get("overlay_id"), message=a["message"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("add_alert failed: %s", exc)


def load_alerts(channel_id: str, since, limit: int = 200) -> list[dict]:
    if _engine is None:
        return []
    try:
        q = (select(alerts).where(alerts.c.channel_id == channel_id)
             .where(alerts.c.at >= _naive(since)).order_by(alerts.c.at.desc()).limit(limit))
        with _engine.connect() as conn:
            rows = conn.execute(q).mappings().fetchall()
        return [{"at": r["at"].replace(tzinfo=timezone.utc).isoformat(), "channel_id": r["channel_id"],
                 "kind": r["kind"], "severity": r["severity"], "overlay_id": r["overlay_id"],
                 "message": r["message"]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        log.warning("load_alerts failed: %s", exc)
        return []

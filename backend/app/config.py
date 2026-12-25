"""Runtime configuration for the overlay backend.

Every value comes from the environment, loaded from a .env file beside the
backend if one exists, so the same code runs against the local origin simulator
or a real CDN origin without edits.

Secrets have NO defaults on purpose. A password written here would be committed
to the repository, and a default that silently works is a default nobody sets.
Anything secret is declared in SECRETS below and the app refuses to start
without it, naming what is missing. See .env.example.
"""
from __future__ import annotations

import logging
import sys
import logging.handlers
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

# Repo root = .../<repo>/backend/app/config.py -> parents[2]
REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv() -> None:
    """Load backend/.env (then repo-root .env) into the environment.

    Real environment variables already set always win, so a container or a
    systemd unit can override the file without editing it.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # python-dotenv is optional; env vars still work
        return
    for candidate in (BACKEND_ROOT / ".env", REPO_ROOT / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)


_load_dotenv()


class ConfigError(RuntimeError):
    """A required setting is missing, so the process should not start."""


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    # Empty means unset, as for _str: `OVERLAY_VERIFY_TLS=` must not turn
    # certificate checking off.
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _str(name: str, default: str) -> str:
    """An empty value means unset: a .env line such as `OVERLAY_DATA_DIR=` is
    a placeholder, and Path("") would silently be the working directory."""
    value = os.environ.get(name, "").strip()
    return value or default


def _float(name: str, default: float) -> float:
    try:
        return float(_str(name, str(default)))
    except ValueError:
        return default


# Where transcoded overlay segments and uploaded overlay images live. Defaults
# beside the backend rather than in a temp directory, which is wiped on reboot
# and differs per operating system.
DATA_DIR = Path(_str("OVERLAY_DATA_DIR", str(BACKEND_ROOT / "data")))
SEGMENT_DIR = DATA_DIR / "segments"
UPLOAD_DIR = DATA_DIR / "uploads"

# --- environments ------------------------------------------------------------
# TVPS_ENV names one row below: where this deployment's UI is served from and
# which browser origins may call it. Domains are not secrets, so they live here;
# .env only names the row (and may override a value). Same model as RBA's
# RBA_ENV table.


@dataclass(frozen=True)
class Environment:
    name: str
    origin: str                      # scheme://host[:port] the browser uses
    cors_origins: tuple[str, ...]


ENVIRONMENTS: dict[str, Environment] = {
    # Vite dev server (5173) or the local nginx site (8070).
    "local": Environment(
        "local", "http://127.0.0.1:5173",
        ("http://127.0.0.1:5173", "http://localhost:5173",
         "http://127.0.0.1:8070", "http://localhost:8070"),
    ),
    "dev": Environment(
        "dev", "https://tvplus-self-serve-dev.samsungcloud.tv",
        ("https://tvplus-self-serve-dev.samsungcloud.tv",),
    ),
    # Domains not issued yet: TVPS_PUBLIC_ORIGIN must be set in .env, and
    # require_settings() refuses to start until it is.
    "stg": Environment("stg", "", ()),
    "prd": Environment("prd", "", ()),
}

ENV_NAME = os.environ.get("TVPS_ENV", "local").strip().lower() or "local"
ENVIRONMENT = ENVIRONMENTS.get(ENV_NAME)

# The path everything is served under behind nginx: UI at /tvpstudio/, API at
# /tvpstudio/api, playback at /tvpstudio/hls … The backend's own routes stay
# unprefixed; nginx strips the prefix on the way in.
BASE_PATH = "/" + _str("TVPS_BASE_PATH", "/tvpstudio").strip().strip("/")
if BASE_PATH == "/":
    BASE_PATH = ""

PUBLIC_ORIGIN = (os.environ.get("TVPS_PUBLIC_ORIGIN", "").strip()
                 or (ENVIRONMENT.origin if ENVIRONMENT else "")).rstrip("/")

# Where uvicorn binds (systemd passes these through; nginx proxies to them).
HOST = _str("TVPS_HOST", "127.0.0.1")
PORT = _int("TVPS_PORT", 8030)

# Public base URL of THIS service as a viewer reaches it, used when rewriting
# manifests so players fetch our child manifests and overlaid segments from the
# right place. Derived as origin + base path; set PUBLIC_BASE_URL explicitly to
# bypass nginx (e.g. http://<ip>:8030 with no prefix).
PUBLIC_BASE_URL = (os.environ.get("PUBLIC_BASE_URL", "").strip()
                   or f"{PUBLIC_ORIGIN}{BASE_PATH}").rstrip("/")
# The path part of PUBLIC_BASE_URL ("/tvpstudio", or "" without nginx). Overlay
# segments are referenced by path so a player stays on the origin it used for
# the playlist; the path has to carry the prefix or it falls outside nginx.
PUBLIC_PATH = urlsplit(PUBLIC_BASE_URL).path.rstrip("/")

_cors_override = [o.strip().rstrip("/")
                  for o in os.environ.get("TVPS_CORS_ORIGINS", "").split(",") if o.strip()]
CORS_ORIGINS: list[str] = _cors_override or (
    list(ENVIRONMENT.cors_origins) if ENVIRONMENT else [])

# How far behind the live edge we hold our manifest, in segments. This is the
# processing headroom that lets the worker transcode overlay segments before a
# player ever requests them. Kept small so the output window still mirrors the
# origin's live window (a large hold-back on a shallow-window origin would leave
# only 1-2 segments in our output and cause the player to rebuffer).
BUFFER_SEGMENTS = _int("OVERLAY_BUFFER_SEGMENTS", 6)
# Extra hold-back segments when the origin is HEVC (libx265 encoding is heavier,
# so it needs more lead time to avoid buffering during overlay transitions).
HEVC_EXTRA_BUFFER = _int("OVERLAY_HEVC_EXTRA_BUFFER", 3)

# How often the background pre-warm loop re-fetches each origin child playlist and
# queues overlay transcodes for segments that just appeared (seconds).
PREWARM_INTERVAL = _float("OVERLAY_PREWARM_INTERVAL", 1.5)

# An overlay scheduled for at most this many seconds ends at the first segment it misses
# once on air, rather than vanishing for a segment and coming back. Longer ones come back.
# 0: they all do.
STOP_AFTER_MISS_SECONDS = _float("OVERLAY_STOP_AFTER_MISS_SECONDS", 120.0)

# Max concurrent ffmpeg transcodes. Overlay windows fan out one job per variant
# per segment; enough workers to run all variants of a segment in parallel keeps
# the all-variants-ready gate from serializing. By default one per CPU core: measured, more
# than that slows the most urgent segment down for no gain in throughput.
MAX_TRANSCODE_WORKERS = _int("OVERLAY_MAX_WORKERS", max(3, os.cpu_count() or 4))

# httpx timeout (seconds) for fetching origin manifests/segments.
ORIGIN_TIMEOUT = _int("OVERLAY_ORIGIN_TIMEOUT", 15)

FFMPEG = _str("FFMPEG_BIN", "ffmpeg")
FFPROBE = _str("FFPROBE_BIN", "ffprobe")

# Encoder speed/quality for the overlaid (squeezed) segments. The squeeze
# animation + matching the origin codec (esp. HEVC) is CPU-heavy, so default to
# a fast preset; raise quality (slower preset / lower CRF) if you have headroom.
ENCODER_PRESET = _str("OVERLAY_ENCODER_PRESET", "ultrafast")
ENCODER_CRF = _int("OVERLAY_ENCODER_CRF", 28)
# Per-encode thread cap (0 = let ffmpeg choose). Short segments encode fastest
# with a few threads each so several variants can run in parallel without
# oversubscribing the CPU.
ENCODER_THREADS = _int("OVERLAY_ENCODER_THREADS", 1)
# Prepare still art once per segment and use fixed positions while nothing moves: the same
# picture for a half to a quarter of the CPU. 0 goes back to redoing both on every frame.
FAST_GRAPH = _bool("OVERLAY_FAST_GRAPH", True)
# Keep each overlaid segment within the bitrate its variant declares. Players choose a
# quality from the declared figure, so a larger segment downloads slower than they planned.
BITRATE_CAP = _bool("OVERLAY_BITRATE_CAP", True)
# Optional hardware video encoder for the overlay segments. "none" uses the
# software libx264/libx265 path; "nvenc" (NVIDIA) / "qsv" (Intel Quick Sync)
# offload the encode to the GPU to cut transcode time on a slow CPU. Both accept
# CPU-filtered frames as-is, so no filter changes are needed, and if the hardware
# encode fails at runtime we automatically retry that segment in software.
# Defaults to software: a server (EC2) has no Quick Sync, and a hardware attempt
# that fails is paid for on every segment before the software retry. Set qsv or
# nvenc in .env on a machine that has the device.
HWACCEL = _str("OVERLAY_HWACCEL", "none").lower()
# Squeeze in/out animation durations (seconds).
SQUEEZE_IN = _float("OVERLAY_SQUEEZE_IN", 0.6)
SQUEEZE_OUT = _float("OVERLAY_SQUEEZE_OUT", 0.6)

# Verify TLS certificates when fetching origin manifests. On by default: an
# unverified fetch is a silent opening for anyone between us and the origin to
# substitute the stream. Set OVERLAY_VERIFY_TLS=0 only for a origin whose chain
# the host genuinely cannot validate, and treat that as temporary.
VERIFY_TLS = _bool("OVERLAY_VERIFY_TLS", True)


# --- retention -------------------------------------------------------------
# Transcoded overlay segments are written per variant per segment and are only
# ever needed while they sit inside the output DVR window. Without a sweep they
# accumulate until the disk fills, so anything older than this is deleted.
SEGMENT_RETENTION_SECONDS = _int("OVERLAY_SEGMENT_RETENTION", 1800)
# How often the sweeper runs (seconds).
RETENTION_INTERVAL = _int("OVERLAY_RETENTION_INTERVAL", 300)
# Free space below which health reports degraded (MB).
MIN_FREE_DISK_MB = _int("OVERLAY_MIN_FREE_DISK_MB", 2048)


# --- S3 + CloudFront -------------------------------------------------------
# Off unless S3_BUCKET is set: segments, art and proof stills then stay on local disk
# and this server delivers the segments itself. With it on, each overlaid segment is
# uploaded as soon as it is transcoded and players fetch it from CDN_BASE_URL.
S3_BUCKET = _str("S3_BUCKET", "")
S3_REGION = _str("S3_REGION", "us-west-2")
# Keeps environments apart when they share a bucket.
S3_PREFIX = _str("S3_PREFIX", f"tvpstudio/{ENV_NAME}").strip("/")
# The CloudFront address in front of the bucket, e.g. https://dxxxx.cloudfront.net
CDN_BASE_URL = _str("CDN_BASE_URL", "").rstrip("/")
# Only for an S3-compatible test server.
S3_ENDPOINT_URL = _str("S3_ENDPOINT_URL", "") or None


# --- MySQL ----------------------------------------------------------------
# Set DB_ENABLED=0 to run purely in-memory (no MySQL required).
DB_ENABLED = _bool("DB_ENABLED", True)
DB_HOST = _str("DB_HOST", "localhost")
DB_PORT = _int("DB_PORT", 3306)
DB_USER = _str("DB_USER", "root")
DB_NAME = _str("DB_NAME", "instream_overlay")
# No default: a password committed to source is a leaked password, and one that
# silently works is one nobody ever sets. Required only when the DB is enabled.
DB_PASS = os.environ.get("DB_PASS")

# name -> why it is needed, checked by require_settings() at startup.
SECRETS = {"DB_PASS": "the MySQL password (set DB_ENABLED=0 to run in-memory)"}


def require_settings() -> None:
    """Fail fast, naming every missing setting at once rather than crashing on
    first use with a driver error that does not say what to fix."""
    missing = []
    if ENVIRONMENT is None:
        missing.append(f"  TVPS_ENV — '{ENV_NAME}' is not one of: {', '.join(ENVIRONMENTS)}")
    elif not PUBLIC_BASE_URL.startswith(("http://", "https://")):
        missing.append(
            f"  TVPS_PUBLIC_ORIGIN — environment '{ENV_NAME}' has no domain yet;"
            " set it to the https:// origin this deployment is served from")
    if S3_BUCKET and not CDN_BASE_URL.startswith(("http://", "https://")):
        missing.append("  CDN_BASE_URL — S3_BUCKET is set, so the https:// CloudFront address"
                       " in front of it is needed (or clear S3_BUCKET)")
    if CDN_BASE_URL and not S3_BUCKET:
        missing.append("  S3_BUCKET — CDN_BASE_URL is set, so the bucket behind it is needed"
                       " (or clear CDN_BASE_URL)")
    if DB_ENABLED:
        for name, why in SECRETS.items():
            if not os.environ.get(name):
                missing.append(f"  {name} — {why}")
    if missing:
        raise ConfigError(
            "Missing required configuration:\n" + "\n".join(missing)
            + f"\n\nSet them in {BACKEND_ROOT / '.env'} (copy .env.example) or"
              " in the environment."
        )


def db_url(include_db: bool = True) -> str:
    from urllib.parse import quote_plus
    auth = f"{quote_plus(DB_USER)}:{quote_plus(DB_PASS or '')}"
    base = f"mysql+pymysql://{auth}@{DB_HOST}:{DB_PORT}"
    return f"{base}/{DB_NAME}" if include_db else base


LOG_LEVEL = _str("OVERLAY_LOG_LEVEL", "INFO").upper()
# Logs live in <repo>/logs by default (sibling of backend/ and frontend/).
LOG_DIR = Path(_str("OVERLAY_LOG_DIR", str(REPO_ROOT / "logs")))


def _whoami() -> str:
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_name
    except Exception:  # noqa: BLE001 (Windows has no pwd)
        return "this user"


def ensure_dirs() -> None:
    """Create the data folders, or stop with a message that says what to fix.
    The log folder is optional: without it, logs still go to stdout (journald)."""
    for d in (SEGMENT_DIR, UPLOAD_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(
                f"OVERLAY_DATA_DIR ({DATA_DIR}) is not writable by {_whoami()}: {exc.strerror}. "
                f"Set OVERLAY_DATA_DIR in backend/.env to a folder that user owns "
                f"(deploy/install.sh uses /var/lib/tvpstudio).") from None
    _log_dir_ok()


_LOG_DIR_WARNED = False


def _log_dir_ok() -> bool:
    global _LOG_DIR_WARNED
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        probe = LOG_DIR / ".write-test"
        probe.touch()
        probe.unlink()
        return True
    except OSError as exc:
        if not _LOG_DIR_WARNED:
            _LOG_DIR_WARNED = True
            print(f"WARNING: log folder {LOG_DIR} is not writable by {_whoami()} ({exc.strerror}); "
                  f"logging to stdout only. Set OVERLAY_LOG_DIR in backend/.env "
                  f"(deploy/install.sh uses /var/log/tvpstudio).", file=sys.stderr, flush=True)
        return False


def setup_logging() -> logging.Logger:
    """Configure the ``overlay`` logger with a stdout handler (so logs show in
    the uvicorn console) plus a rotating file handler in ``<repo>/logs``. The
    same file handler is attached to uvicorn's loggers so HTTP access/errors
    land in the file too."""
    to_file = _log_dir_ok()
    level = getattr(logging, LOG_LEVEL, logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = None
    if to_file:
        file_handler = logging.handlers.RotatingFileHandler(
            LOG_DIR / "backend.log", maxBytes=5_000_000, backupCount=5)
        file_handler.setFormatter(fmt)

    logger = logging.getLogger("overlay")
    if not any(isinstance(h, logging.StreamHandler) and
               not isinstance(h, logging.handlers.RotatingFileHandler)
               for h in logger.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        logger.addHandler(stream)
    # Avoid duplicate file handlers on reload.
    if file_handler and not any(isinstance(h, logging.handlers.RotatingFileHandler)
                                for h in logger.handlers):
        logger.addHandler(file_handler)
    logger.setLevel(level)
    logger.propagate = False

    # Capture uvicorn's request/error logs in the same file.
    # (Not on "uvicorn" itself: uvicorn.error propagates to it, which wrote every
    # line twice.)
    for name in ("uvicorn.error", "uvicorn.access"):
        ul = logging.getLogger(name)
        if file_handler and not any(isinstance(h, logging.handlers.RotatingFileHandler)
                                    for h in ul.handlers):
            ul.addHandler(file_handler)
    return logger

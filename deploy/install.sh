#!/usr/bin/env bash
#
# Install or upgrade TV Plus STUDIO (Instream-Overlay) on an Ubuntu host. Modelled on
# Rebuffer-Analyzer's deploy/install.sh, so both apps deploy the same way.
#
#   sudo deploy/prereqs-ubuntu.sh     # once, on a fresh host
#   sudo deploy/install.sh            # install, and every upgrade after it
#
# The UI is served under /tvpstudio/ (the API at /tvpstudio/api/, the WebSocket at
# /tvpstudio/ws, HLS playback at /tvpstudio/hls/ …), so it never claims `/` on a host that
# serves other things. nginx listens on 8070 (what the load balancer targets); the backend
# listens on 127.0.0.1:8030 and is reached through nginx only.
#
# Options:
#   --base-path /tvpstudio   the path the UI is served under (default /tvpstudio)
#   --snippet-only           install the nginx locations only, not the :8070 site; then add
#                            `include /etc/nginx/snippets/tvpstudio.conf;` inside the server
#                            block of a site that already owns `/` on this host
#
# Ports 8001 (Metanalyser), 8010 and 8080 (StreamLens) belong to other apps and are never
# taken. On a first install, if 8030 or 8070 is already bound, this script stops and says
# which, so another port can be chosen deliberately (TVPS_PORT / TVPS_FRONTEND_PORT).
#
# Re-running upgrades in place: backend/.env, the data directory and the database are kept;
# the code and the frontend bundle are replaced, migrations run, and the backend restarts.
set -euo pipefail

PREFIX="${PREFIX:-/opt/tvpstudio}"
DATA_DIR="${DATA_DIR:-/var/lib/tvpstudio}"
LOG_DIR="${LOG_DIR:-/var/log/tvpstudio}"
BACKEND_PORT="${TVPS_PORT:-8030}"
FRONTEND_PORT="${TVPS_FRONTEND_PORT:-8070}"
BASE_PATH="${TVPS_BASE_PATH:-/tvpstudio}"
SERVICE_USER="${SERVICE_USER:-tvpstudio}"
SNIPPET_ONLY=0
RESERVED_PORTS="8001 8010 8080"
# The nginx prereqs-ubuntu.sh installs (the same pin as Rebuffer-Analyzer). Another version
# works — nothing here depends on it — but is reported.
NGINX_VERSION="${NGINX_VERSION:-1.30.7}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT=/etc/systemd/system/tvpstudio-backend.service
SITE=/etc/nginx/conf.d/tvpstudio.conf
SNIPPET=/etc/nginx/snippets/tvpstudio.conf
WEBROOT="$PREFIX/www"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
note() { printf '\033[1;33mnote:\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --base-path) BASE_PATH="${2:-}"; shift 2 ;;
    --base-path=*) BASE_PATH="${1#*=}"; shift ;;
    --snippet-only) SNIPPET_ONLY=1; shift ;;
    -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
    *) fail "unknown option: $1 (see --help)" ;;
  esac
done

[ "$(id -u)" -eq 0 ] || fail "Run this as root (sudo)."

# /tvpstudio, /tvpstudio/ and tvpstudio all mean /tvpstudio.
BASE_PATH="/$(printf '%s' "$BASE_PATH" | sed -E 's|^/+||; s|/+$||')"
[ "$BASE_PATH" != "/" ] || fail "--base-path must be a path such as /tvpstudio; TV Plus STUDIO does not take /."
printf '%s' "$BASE_PATH" | grep -Eq '^(/[A-Za-z0-9._-]+)+$' ||
  fail "--base-path '$BASE_PATH' may contain only letters, digits, '.', '_', '-' and '/'."
BACKEND="127.0.0.1:${BACKEND_PORT}"

# systemd manages the backend on a real host. In a container without it, everything else
# still installs and the command to start the backend is printed instead.
HAVE_SYSTEMD=0
[ -d /run/systemd/system ] && HAVE_SYSTEMD=1

log "UI under ${BASE_PATH}/ · nginx :${FRONTEND_PORT} · backend ${BACKEND}"

# --- port check -------------------------------------------------------------
port_in_use() { ss -ltn "( sport = :$1 )" 2>/dev/null | tail -n +2 | grep -q . ; }

for port in "$BACKEND_PORT" "$FRONTEND_PORT"; do
  for reserved in $RESERVED_PORTS; do
    [ "$port" != "$reserved" ] || fail "Port $reserved belongs to another application (Metanalyser / StreamLens) and is never used by TV Plus STUDIO."
  done
done
ports=()
[ -f "$UNIT" ] || ports+=("$BACKEND_PORT")
[ "$SNIPPET_ONLY" -eq 1 ] || [ -f "$SITE" ] || ports+=("$FRONTEND_PORT")
log "Checking ports"
for port in "${ports[@]}"; do
  if port_in_use "$port"; then
    ss -ltnp "( sport = :$port )" || true
    fail "Port $port is already bound. Choose a free port, set TVPS_PORT or TVPS_FRONTEND_PORT, and record it in backend/.env and docs/INFRA_REQUEST.md."
  fi
done
if [ "${#ports[@]}" -eq 0 ]; then
  log "Upgrade: the ports belong to the installed TV Plus STUDIO"
else
  log "Port(s) ${ports[*]} free"
fi

# --- prerequisites ----------------------------------------------------------
for binary in ss rsync curl node npm nginx ffmpeg ffprobe; do
  command -v "$binary" >/dev/null || fail "$binary is not installed. Run deploy/prereqs-ubuntu.sh first."
done

# Python 3.12 exactly: what CI tests and backend/requirements.txt is pinned for. Newer is
# not "better" here — pydantic 2.7's compiled core has no 3.13 wheel and fails to build
# there. Ubuntu 24.04's python3 is 3.12; 22.04 gets python3.12 from deadsnakes (prereqs).
is_312() { "$1" -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))' 2>/dev/null; }
PYTHON="${PYTHON:-}"
if [ -z "$PYTHON" ]; then
  for candidate in python3.12 python3; do
    if command -v "$candidate" >/dev/null && is_312 "$candidate"; then
      PYTHON="$candidate"
      break
    fi
  done
fi
[ -n "$PYTHON" ] || fail "Python 3.12 is not installed. Run deploy/prereqs-ubuntu.sh first."
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null ||
  fail "$PYTHON has no venv module. Install ${PYTHON##*/}-venv (apt-get install ${PYTHON##*/}-venv)."
log "Using $("$PYTHON" -V)"

NODE_MAJOR="$(node --version | sed -E 's/^v([0-9]+).*/\1/')"
[ "$NODE_MAJOR" -ge 20 ] || fail "Node $(node --version) is too old; 20 or newer is needed. Run deploy/prereqs-ubuntu.sh first."
log "Using Node $(node --version)"
NGINX_FOUND="$(nginx -v 2>&1 | sed -nE 's|.*nginx/([0-9.]+).*|\1|p')"
[ "$NGINX_FOUND" = "$NGINX_VERSION" ] ||
  note "nginx ${NGINX_FOUND:-of unknown version} is installed; the standard (deploy/prereqs-ubuntu.sh) is $NGINX_VERSION. Continuing."
log "Using nginx ${NGINX_FOUND:-?}"

# --- backend ----------------------------------------------------------------
id -u "$SERVICE_USER" >/dev/null 2>&1 ||
  useradd --system --home "$PREFIX" --shell /usr/sbin/nologin "$SERVICE_USER"

log "Installing the backend to $PREFIX/backend"
mkdir -p "$PREFIX/backend" "$PREFIX/deploy" "$DATA_DIR" "$LOG_DIR"
# .env is the host's own and is never replaced by the checkout's.
rsync -a --delete --exclude '.venv' --exclude '__pycache__' --exclude 'data' --exclude '.env' \
  --exclude '.pytest_cache' --exclude 'logs' \
  "$REPO_ROOT/backend/" "$PREFIX/backend/"
install -m 755 "$REPO_ROOT/deploy/backup.sh" "$PREFIX/deploy/backup.sh"

# A venv keeps the Python that built it, so one on another version is rebuilt.
if [ -x "$PREFIX/backend/.venv/bin/python" ] && ! is_312 "$PREFIX/backend/.venv/bin/python"; then
  log "Rebuilding the venv on $("$PYTHON" -V)"
  rm -rf "$PREFIX/backend/.venv"
fi
[ -x "$PREFIX/backend/.venv/bin/python" ] || "$PYTHON" -m venv "$PREFIX/backend/.venv"
"$PREFIX/backend/.venv/bin/python" -m pip install --upgrade pip >/dev/null
"$PREFIX/backend/.venv/bin/python" -m pip install -r "$PREFIX/backend/requirements.txt"

ENV_FILE="$PREFIX/backend/.env"
if [ ! -f "$ENV_FILE" ]; then
  # Seeded once from the example, with this host's paths and ports; never overwritten.
  sed -e "s|^TVPS_PORT=.*|TVPS_PORT=${BACKEND_PORT}|" \
      -e "s|^TVPS_HOST=.*|TVPS_HOST=127.0.0.1|" \
      -e "s|^TVPS_BASE_PATH=.*|TVPS_BASE_PATH=${BASE_PATH}|" \
      -e "s|^OVERLAY_DATA_DIR=.*|OVERLAY_DATA_DIR=${DATA_DIR}|" \
      -e "s|^OVERLAY_LOG_DIR=.*|OVERLAY_LOG_DIR=${LOG_DIR}|" \
      "$REPO_ROOT/backend/.env.example" > "$ENV_FILE"
  note "created $ENV_FILE — set TVPS_ENV and the DB_* values, then re-run this script."
fi
# An existing .env keeps its values, but the data and log folders must be set: empty,
# the backend falls back to folders under $PREFIX, which the service user cannot write.
for kv in "OVERLAY_DATA_DIR=${DATA_DIR}" "OVERLAY_LOG_DIR=${LOG_DIR}"; do
  key="${kv%%=*}"
  if ! grep -qE "^${key}=[^[:space:]]" "$ENV_FILE"; then
    if grep -qE "^${key}=" "$ENV_FILE"; then
      sed -i "s|^${key}=.*|${kv}|" "$ENV_FILE"
    else
      printf '%s\n' "$kv" >> "$ENV_FILE"
    fi
    note "set ${kv} in $ENV_FILE (it was empty)"
  fi
done
chmod 600 "$ENV_FILE"
chown -R "$SERVICE_USER:$SERVICE_USER" "$PREFIX/backend" "$DATA_DIR" "$LOG_DIR"

env_value() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -n1; }
log "Environment: $(env_value TVPS_ENV || true)"
# The same check the service makes at startup, as the service user, reading the same file.
CONFIG_OK=1
if ! config_report="$(cd "$PREFIX/backend" && runuser -u "$SERVICE_USER" -- \
      .venv/bin/python -c 'from app import config; config.require_settings(); print(config.PUBLIC_BASE_URL)' 2>&1)"; then
  CONFIG_OK=0
  note "the backend will not start until $ENV_FILE is complete:"
  printf '%s\n' "$config_report" | grep -E '^\s+[A-Z_]+ —' | sed 's/^/        /' || true
else
  log "Public URL: $config_report"
fi

if [ "$CONFIG_OK" -eq 1 ]; then
  log "Applying database migrations"
  (cd "$PREFIX/backend" && runuser -u "$SERVICE_USER" -- .venv/bin/python -m app.migrate) ||
    note "migrations did not run; check the DB_* settings in $ENV_FILE. The backend retries them at startup."
  # Copies existing art and proof stills once; does nothing when S3_BUCKET is empty.
  (cd "$PREFIX/backend" && runuser -u "$SERVICE_USER" -- .venv/bin/python -m app.s3_backfill) ||
    note "some files did not reach S3; check S3_* in $ENV_FILE and the bucket's permissions, then re-run install.sh"
fi

log "Installing the backend service"
sed -e "s|/opt/tvpstudio|${PREFIX}|g" -e "s|/var/lib/tvpstudio|${DATA_DIR}|g" \
    -e "s|/var/log/tvpstudio|${LOG_DIR}|g" \
    -e "s|^User=tvpstudio|User=${SERVICE_USER}|" -e "s|^Group=tvpstudio|Group=${SERVICE_USER}|" \
    -e "s|^Environment=TVPS_PORT=.*|Environment=TVPS_PORT=${BACKEND_PORT}|" \
    "$REPO_ROOT/deploy/tvpstudio-backend.service" > "$UNIT"
chmod 644 "$UNIT"
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  systemctl daemon-reload
  systemctl enable tvpstudio-backend >/dev/null
  if [ "$CONFIG_OK" -eq 1 ]; then systemctl restart tvpstudio-backend; fi
else
  note "systemd is not running here (a container?). Start the backend with:"
  echo "        cd $PREFIX/backend && runuser -u $SERVICE_USER -- .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port $BACKEND_PORT --workers 1"
fi

# --- frontend ---------------------------------------------------------------
# Built for BASE_PATH and with no VITE_API_BASE: the page then calls BASE_PATH/api on
# whatever origin served it — the load balancer's HTTPS name, an IP, localhost — via nginx.
log "Building the frontend for ${BASE_PATH}/"
mkdir -p "$PREFIX/frontend" "$WEBROOT${BASE_PATH}"
rsync -a --delete --exclude 'node_modules' --exclude 'dist' \
  "$REPO_ROOT/frontend/" "$PREFIX/frontend/"
(
  cd "$PREFIX/frontend"
  npm ci --no-audit --no-fund && VITE_BASE_PATH="${BASE_PATH}/" npm run build
)
rsync -a --delete "$PREFIX/frontend/dist/" "$WEBROOT${BASE_PATH}/"
chmod -R a+rX "$WEBROOT"

log "Installing the nginx locations"
mkdir -p "$(dirname "$SNIPPET")" "$(dirname "$SITE")"
sed -e "s|\${TVPS_BASE_PATH}|${BASE_PATH}|g" \
    -e "s|\${TVPS_BACKEND}|${BACKEND}|g" \
    -e "s|\${TVPS_WEBROOT}|${WEBROOT}|g" \
    "$REPO_ROOT/frontend/nginx/tvpstudio-locations.conf.template" > "$SNIPPET"
if [ "$SNIPPET_ONLY" -eq 0 ]; then
  sed -e "s|listen 8070;|listen ${FRONTEND_PORT};|" \
      -e "s|return 302 /tvpstudio/;|return 302 ${BASE_PATH}/;|" \
      "$REPO_ROOT/deploy/tvpstudio-frontend.nginx.conf" > "$SITE"
elif ! grep -rqs "include $SNIPPET;" /etc/nginx/conf.d /etc/nginx/sites-enabled; then
  note "add this line inside the server block that should serve TV Plus STUDIO, then run: sudo nginx -t && sudo systemctl reload nginx"
  echo "        include $SNIPPET;"
fi
nginx -t || fail "nginx rejected its configuration; $SNIPPET is installed, see the error above."
if [ "$HAVE_SYSTEMD" -eq 1 ]; then
  systemctl reload nginx
elif pgrep -x nginx >/dev/null; then
  nginx -s reload
else
  nginx
fi
# A reload returns before the new workers take over; a check made now would describe the old
# configuration.
sleep 3

# --- result -----------------------------------------------------------------
health() {
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(" - ".join(["healthy" if d.get("ok") else "degraded", *d.get("degraded", [])]))' 2>/dev/null || echo "unreadable"
}

status="not answering"
if [ "$HAVE_SYSTEMD" -eq 1 ] && [ "$CONFIG_OK" -eq 1 ]; then
  log "Waiting for the backend"
  for _ in $(seq 1 30); do
    if body="$(curl -sS "http://${BACKEND}/api/health" 2>/dev/null)" && [ -n "$body" ]; then
      status="$(printf '%s' "$body" | health)"
      break
    fi
    sleep 2
  done
fi

log "Done"
host="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo "  Backend  : http://${BACKEND}/api/health  ($status)"
[ "$HAVE_SYSTEMD" -eq 1 ] && echo "  Logs     : journalctl -u tvpstudio-backend -f   ·   $LOG_DIR/backend.log"
if [ "$SNIPPET_ONLY" -eq 0 ]; then
  page="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/" || true)"
  lb="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/healthz" || true)"
  api_code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${FRONTEND_PORT}${BASE_PATH}/api/health" || true)"
  case "$api_code" in
    200) through="healthy" ;;
    503) through="HTTP 503: the backend is up but degraded — see ${BASE_PATH}/health" ;;
    502|504) through="HTTP $api_code: nginx cannot reach the backend at $BACKEND" ;;
    *) through="HTTP ${api_code:-none}" ;;
  esac
  echo "  UI       : http://${host}:${FRONTEND_PORT}${BASE_PATH}/  (HTTP $page)"
  echo "  LB check : http://${host}:${FRONTEND_PORT}${BASE_PATH}/healthz  (HTTP $lb)"
  echo "  API      : http://${host}:${FRONTEND_PORT}${BASE_PATH}/api/health  ($through)"
else
  echo "  UI       : ${BASE_PATH}/ on the site whose server block includes $SNIPPET"
fi
echo "  Backups  : add /etc/cron.d/tvpstudio-backup — see $PREFIX/deploy/backup.sh"

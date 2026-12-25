# TV Plus STUDIO — production deployment

How TV Plus STUDIO (Instream-Overlay) runs on an Ubuntu EC2 instance behind an ALB, in the
**dev**, **stg** and **prd** environments, and how to install, upgrade and verify it. What the
infrastructure team provisions is in [`INFRA_REQUEST.md`](INFRA_REQUEST.md); running it on a
laptop is in [`../SETUP.md`](../SETUP.md). The layout deliberately mirrors Rebuffer-Analyzer
(StreamLens): the same environment model, prefix routing, installer, service hardening and
nginx standard.

- [1. Architecture](#1-architecture)
- [2. Environments](#2-environments)
- [3. Configuration (`backend/.env`)](#3-configuration-backendenv)
- [4. Installing](#4-installing)
- [5. Upgrading and rolling back](#5-upgrading-and-rolling-back)
- [6. Operations](#6-operations)
- [7. Verifying a deployment](#7-verifying-a-deployment)
- [8. Constraints and known gaps](#8-constraints-and-known-gaps)

---

## 1. Architecture

```
Browser ──HTTPS──▶ ALB (/tvpstudio, /tvpstudio/*) ──HTTP 8070──▶ nginx ──127.0.0.1:8030──▶ uvicorn
                                                                  │                         │
                                         /opt/tvpstudio/www ◀─────┘     MySQL (RDS) ◀───────┤
                                         (the built console)            channel origins ◀───┤ (fetch playlists + segments)
                                                                        ffmpeg ◀────────────┘ (overlay segments only)
```

| Piece | Where | Notes |
|---|---|---|
| nginx site | `/etc/nginx/conf.d/tvpstudio.conf`, listening on **8070** | `/healthz` for the ALB, `/` → `/tvpstudio/`, and the include below |
| nginx locations | `/etc/nginx/snippets/tvpstudio.conf` | Rendered from `frontend/nginx/tvpstudio-locations.conf.template`; strips `/tvpstudio` on the way to the backend |
| Console | `/opt/tvpstudio/www/tvpstudio/` | `npm run build` with `VITE_BASE_PATH=/tvpstudio/`. It calls the API on the origin that served it, so the bundle is the same in every environment |
| Backend | `/opt/tvpstudio/backend`, unit `tvpstudio-backend`, user `tvpstudio` | uvicorn on `127.0.0.1:8030`, `--workers 1` |
| Configuration | `/opt/tvpstudio/backend/.env` (mode 600) | Never in git, never overwritten by the installer |
| Data | `/var/lib/tvpstudio/{segments,uploads}` | Transcoded segments (swept after 30 min) and overlay art |
| Logs | journald `tvpstudio-backend`, `/var/log/tvpstudio/backend.log`, `/var/log/nginx/tvpstudio-*.log` | |
| Backups | `/opt/tvpstudio/deploy/backup.sh` | mysqldump, 14 days, optional S3 copy |

The backend's routes are unprefixed (`/api`, `/ws`, `/hls`, `/manifest`, `/rendition`,
`/segment`, `/uploads`). Everything a viewer receives — master and child playlist URLs,
overlay segment paths, art URLs — is built from `PUBLIC_BASE_URL`
(`https://<host>/tvpstudio`), so it routes back through the same prefix.

## 2. Environments

`TVPS_ENV` picks one row of the table in `backend/app/config.py` (the same model as StreamLens's
`RBA_ENV`). Domains are not secrets, so they live in code; `.env` only names the row.

| `TVPS_ENV` | Origin | Public base URL |
|---|---|---|
| `local` | `http://127.0.0.1:5173` (Vite) — also allows `:8070` | `http://127.0.0.1:5173/tvpstudio` |
| `dev` | `https://tvplus-self-serve-dev.samsungcloud.tv` | `https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio` |
| `stg` | *not issued yet* | set `TVPS_PUBLIC_ORIGIN` |
| `prd` | *not issued yet* | set `TVPS_PUBLIC_ORIGIN` |

- An unknown `TVPS_ENV`, or `stg`/`prd` without a domain, **refuses to start** and names the
  missing setting, rather than publishing playlists that point nowhere.
- When the stg/prd domains are issued, add them to `ENVIRONMENTS` in `config.py` (one line each)
  and drop `TVPS_PUBLIC_ORIGIN` from those hosts' `.env`.
- CORS is pinned to the row's origin. Behind nginx the console and API are one origin, so the
  browser makes no cross-origin calls at all.

## 3. Configuration (`backend/.env`)

`backend/.env.example` documents every value. `install.sh` seeds the host's `.env` from it
**once**, with this host's paths and ports already filled in. What you set per environment:

```ini
# --- dev / stg / prd ---------------------------------------------------------
TVPS_ENV=dev                       # stg | prd
# TVPS_PUBLIC_ORIGIN=https://<stg or prd domain>   # stg/prd only, until added to config.py

DB_ENABLED=1
DB_HOST=<rds endpoint>
DB_PORT=3306
DB_USER=tvpstudio
DB_PASS='<from Secrets Manager>'   # single-quote anything with spaces, quotes or backslashes
DB_NAME=tvpstudio

S3_BUCKET=<bucket>                 # empty, with CDN_BASE_URL empty: everything stays on local disk
S3_REGION=us-west-2                # the bucket's region
CDN_BASE_URL=https://<id>.cloudfront.net
# AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY: only without an IAM role on the instance

OVERLAY_HWACCEL=none               # EC2 has no Quick Sync / NVENC
OVERLAY_BUFFER_SEGMENTS=6          # must stay BELOW the origins' playlist window depth

# Set by install.sh — leave as written:
TVPS_HOST=127.0.0.1
TVPS_PORT=8030
TVPS_BASE_PATH=/tvpstudio
OVERLAY_DATA_DIR=/var/lib/tvpstudio
OVERLAY_LOG_DIR=/var/log/tvpstudio
```

- **Secrets:** `DB_PASS`, and the AWS key pair if the instance has no IAM role (prefer the role). `DB_PASS` has no default; the backend will not start without
  it. Never commit it, never send it in chat or email. The repository's `pre-commit` hook
  refuses a staged `.env` or any secret value from it (§6).
- **systemd reads the file before the app does** (`EnvironmentFile=`), so its quoting rules
  apply: wrap a value containing spaces, quotes or backslashes in single quotes.
- An **empty** value means "use the default" — never "off" and never "the current directory".

### Segments through S3 and CloudFront

With `S3_BUCKET` and `CDN_BASE_URL` set, each overlaid segment is transcoded, uploaded, deleted
from the instance, and only then listed in the playlist with its CloudFront URL. Art and proof
stills are kept in S3 too; `<data>/uploads` is a cache that refills itself. What the bucket and
the distribution need is in `INFRA_REQUEST.md` §4a.

**Switching it on** (between overlay windows, since it restarts the service): set the values, run
`sudo deploy/install.sh` (it copies existing art and proof stills to S3), then check:

```bash
curl -s http://127.0.0.1:8070/tvpstudio/health | python3 -m json.tool      # "s3": {"ok": true, ...}
# During an overlay, with a CloudFront segment URL from the output playlist:
curl -so /dev/null -D - -H 'Origin: https://example.com' \
     -w 'size=%{size_download} total=%{time_total}s\n' '<that URL>'
```

Expect `200`, an `access-control-allow-origin` header, and a time well under the segment's length.
The health check covers the bucket, not CloudFront: a distribution that answers 403 stalls players
on every overlay, so run the second command before the first real one.

**Switching it off:** empty `S3_BUCKET` and `CDN_BASE_URL` and restart; the instance serves the
segments again. Art uploaded meanwhile is still in `<data>/uploads` on that instance.

**When S3 fails:** an upload is tried three times, then that segment airs without the overlay and
an alert is raised.
Viewers keep playing. If S3 or CloudFront is down altogether, segments already listed in the
playlist cannot be downloaded either: players pause until those have passed, then continue on
origin segments by themselves.

**Segment size.** `OVERLAY_BITRATE_CAP=1` (the default, with or without S3) holds an overlaid
segment to the bitrate its variant declares. Set `0` if overlays look too soft in busy scenes.

### Transcoding speed

An overlaid segment airs only if every variant is ready before its turn in the output playlist.
`/tvpstudio/health` reports how that is going, over the last 300 transcodes:

```json
"transcode_timing": {"segments": 300, "fetch": 0.1, "wait": 2.0, "encode": 3.4, "upload": 0.1, "spare": 8.7}
```

Nine in ten took at most this many seconds to download, wait for an encoder, encode and upload.
`spare` is the time left before air that nine in ten had at least; keep it above one segment
length. The per-segment figures are in `/api/channels/<id>/debug`.

| If this is high | Then |
|---|---|
| `wait` | More overlays at once than the CPU can carry: see *Capacity* in `INFRA_REQUEST.md` §1 |
| `encode` | The CPU is too slow or shared with something else |
| `fetch` | The channel's origin is slow |
| `upload` | S3 is slow: check the bucket's region and the VPC gateway endpoint |

- `OVERLAY_MAX_WORKERS`: leave empty for one transcode per core. An `.env` from an earlier
  release has `6`; clear it.
- `OVERLAY_STOP_AFTER_MISS_SECONDS` (120): overlays up to this long end at the first segment they
  miss once on air, instead of vanishing and coming back. `0` lets every overlay carry on.
- `OVERLAY_FAST_GRAPH=0` goes back to the original, slower way of drawing overlays, should one
  ever look wrong.

## 4. Installing

On a fresh instance, as a user with sudo:

```bash
sudo git clone https://github.com/ipiyushrajput/Instream-Overlay.git /srv/instream-overlay
cd /srv/instream-overlay
git checkout <release branch or tag>

sudo deploy/prereqs-ubuntu.sh       # Python 3.12, Node 22, nginx 1.30.7 (pinned), ffmpeg, rsync, mysql-client
sudo deploy/install.sh              # first run: seeds /opt/tvpstudio/backend/.env and stops short of starting

sudo nano /opt/tvpstudio/backend/.env   # TVPS_ENV and the DB_* values (§3)
sudo deploy/install.sh              # second run: migrates the database, starts the service, smoke-tests
```

The checkout is the *source*; the installer copies what runs into `/opt/tvpstudio`, so the
checkout can be updated without touching the running service until `install.sh` is run again.

What `install.sh` does, in order (every step is safe to repeat):

1. Refuses to bind 8001, 8010 or 8080 (Metanalyser / StreamLens). On a first install, stops if
   8030 or 8070 is already bound and says which.
2. Checks for Python **3.12** (exactly — see §8), Node 20+, nginx (reports a version other than
   1.30.7), ffmpeg and ffprobe.
3. Creates the `tvpstudio` system user; copies the backend to `/opt/tvpstudio/backend` (never
   `.env`); builds or reuses the venv; installs `requirements.txt`.
4. Seeds `.env` once; checks it the way the service will (`config.require_settings()`), and if
   something is missing, names it and installs everything else without starting the service.
5. Runs the database migrations (`python -m app.migrate`) and, with S3 on, copies existing art and
   proof stills there (`python -m app.s3_backfill`, which skips what is already copied).
6. Installs and restarts `tvpstudio-backend`.
7. Builds the console for `/tvpstudio/` and publishes it to `/opt/tvpstudio/www`.
8. Renders the nginx snippet and the :8070 site, runs `nginx -t`, reloads.
9. Prints the health of the backend, the console, the ALB check and the API through nginx.

Options: `--base-path /tvpstudio` (a different prefix), `--snippet-only` (add the locations to an
existing site instead of creating the :8070 one). Environment overrides: `PREFIX`, `DATA_DIR`,
`LOG_DIR`, `TVPS_PORT`, `TVPS_FRONTEND_PORT`.

### Database migrations

The schema is owned by Alembic (`backend/alembic/`), run by `python -m app.migrate` — from
`install.sh` before the restart, and again by the backend at startup.

- A **fresh** database is created (`CREATE DATABASE IF NOT EXISTS`, covered by
  `ALL ON tvpstudio.*`) and migrated to head.
- A database built by an **older build** (tables created by `create_all`, no history) is
  stamped at the baseline `0001_initial` — which describes exactly those tables — and kept.
- A new migration: `cd backend && .venv/bin/alembic revision -m "what changed"`, edit it, commit.
- Current migrations: `0001_initial`, `0002_overlay_assets` (overlay library),
  `0003_rules_ad_breaks` (automation rules, detected ad breaks), `0004_tracking_alerts`
  (delivery tracking, alerts), `0005_motion_assets` (animated art and video clips). An upgrade applies the missing ones automatically.

## 5. Upgrading and rolling back

```bash
cd /srv/instream-overlay
sudo git fetch origin && sudo git checkout <new release>
sudo deploy/install.sh
```

`.env`, the data directory and the database are kept; the code and the console bundle are
replaced; migrations run; the service restarts. **A restart drops in-flight transcodes and every
channel's in-memory playlist timeline**, so players reload their playlists: deploy between
overlay windows. Channels and overlays themselves survive (MySQL).

**Rollback:** check out the previous release and run `install.sh` again. If the release you are
leaving added a migration, downgrade first, while its code is still installed:

```bash
cd /opt/tvpstudio/backend && sudo -u tvpstudio .venv/bin/alembic downgrade -1
```

## 6. Operations

| Task | Command |
|---|---|
| Status / logs | `systemctl status tvpstudio-backend` · `journalctl -u tvpstudio-backend -f` · `tail -f /var/log/tvpstudio/backend.log` |
| Restart | `sudo systemctl restart tvpstudio-backend` |
| Health | `curl -s http://127.0.0.1:8070/tvpstudio/health` (JSON; `degraded` names the failing dependency) |
| Per-segment diagnosis | `curl -s "http://127.0.0.1:8070/tvpstudio/api/channels/<id>/debug?variant_index=0"` |
| An ad break is not shown | `curl -s "http://127.0.0.1:8070/tvpstudio/api/channels/<id>/ad-markers"` |
| ffmpeg command per transcode | `OVERLAY_LOG_LEVEL=DEBUG` in `.env`, restart |
| Nightly backup | `/etc/cron.d/tvpstudio-backup`: `25 2 * * * tvpstudio /opt/tvpstudio/deploy/backup.sh >> /var/log/tvpstudio/backup.log 2>&1` (set `BACKUP_S3_URI` to also copy to S3) |
| Restore | `gunzip -c /var/backups/tvpstudio/tvpstudio-<stamp>.sql.gz \| mysql -h <rds> -u tvpstudio -p tvpstudio` |

**Disk.** Transcoded segments older than `OVERLAY_SEGMENT_RETENTION` (1800 s) are swept every
`OVERLAY_RETENTION_INTERVAL` (300 s); with S3 on they are deleted as soon as they are uploaded. Proof stills (`<data>/proof`, about 20 KB per aired
overlay) are kept 30 days; operator text for text overlays sits in `<data>/text` (tiny). The health check reports `disk` degraded below
`OVERLAY_MIN_FREE_DISK_MB` (2048).

**Repository hygiene** (for anyone committing): enable the hooks once per clone with
`git config core.hooksPath .githooks`. `pre-commit` refuses a staged `.env` or a secret value
from `backend/.env`; `commit-msg` strips AI-attribution trailers, so the repository's only
contributor stays its owner. CI (`.github/workflows/ci.yml`) runs the backend tests, migrates a
real MySQL 8 twice, typechecks and builds the console for `/tvpstudio/`, and checks the shell
scripts and the rendered nginx configuration.

**Outbound calls the features make.** Besides channel origins: XMLTV guide URLs used by EPG
rules (fetched every 15 minutes while a rule is enabled) and alert webhook URLs set on a channel.
Both are operator-entered, like origins; the ALB IP restriction is what keeps them to trusted
operators until login arrives.

## 7. Verifying a deployment

From the instance (replace the host for the public checks):

```bash
H=http://127.0.0.1:8070
curl -s -o /dev/null -w '%{http_code}\n' $H/tvpstudio/healthz          # 200  (what the ALB checks)
curl -s $H/tvpstudio/health | python3 -m json.tool                     # "ok": true, "env": "dev"
curl -s -o /dev/null -w '%{http_code}\n' $H/tvpstudio/                 # 200  (console)
curl -s -o /dev/null -w '%{http_code}\n' $H/tvpstudio/channels         # 200  (client route)
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' $H/tvpstudio  # 301 → /tvpstudio/
curl -s -o /dev/null -w '%{http_code}\n' -H 'Connection: Upgrade' -H 'Upgrade: websocket' \
     -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' \
     $H/tvpstudio/ws                                                   # 101
curl -s -o /dev/null -w '%{http_code}\n' $H/api/health                 # 404  (nothing outside the prefix)
```

Then in the console: register a channel, open it, check that the **Output** player plays,
schedule an overlay a minute ahead, and watch it go `scheduled → active → completed` with the
art burned into the output. In the output child playlist, overlay segments must appear as
`/tvpstudio/segment/...` (with S3 on, `https://<id>.cloudfront.net/...`) between
`#EXT-X-DISCONTINUITY` tags.

From a machine **outside** the allowed CIDRs, `https://<host>/tvpstudio/` must not load.

## 8. Constraints and known gaps

- **One instance, one worker.** Each channel's published playlist timeline, the transcode pool
  and the origin cache live in the backend process. A second worker or instance would publish
  a different timeline for the same channel and players would stall. Scaling out needs that
  state moved to shared storage (MySQL/Redis + S3) first.
- **Python 3.12 exactly.** `backend/requirements.txt` pins `pydantic==2.7.1`, whose compiled core
  has no Python 3.13 wheel and fails to build there. `install.sh` therefore never picks 3.13.
- **No login.** The ALB IP restriction is the only gate until the Self-Serve login is
  integrated. The nginx template marks where its `auth_request` goes.
- **`POST /api/overlays/from-url` fetches any URL** an operator gives it (no SSRF guard yet).
  Acceptable only while access is restricted to trusted operators.
- **`OVERLAY_BUFFER_SEGMENTS` must stay below every origin's playlist depth.** At or above it,
  the hold-back consumes the whole window and the output playlist has no segments.
- **Overlays are injected when the output is played.** An overlay whose window passes while no
  player is polling the output is reported `expired` (nothing reached viewers).

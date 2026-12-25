# TV Plus STUDIO — Instream Overlay

A Transmit.Live-style system that burns **in-stream overlays** (L-band, right L, top/bottom band,
PIP, double box, logo, QR code, lower third, ticker, clock) into a **live HLS stream** *without transcoding the whole stream*. Only the segments inside
an operator-selected overlay window get transcoded; every other segment is served straight from
the origin via its absolute URL. The server mirrors the master + child manifests and splices
the overlaid segments in between `#EXT-X-DISCONTINUITY` markers, preserving
`#EXT-X-PROGRAM-DATE-TIME`, durations and sequence numbers so playback stays smooth as the
overlay "pops in and out".

See [`docs/research/transmit-live.md`](docs/research/transmit-live.md) for the research this is
modeled on and [`docs/architecture.md`](docs/architecture.md) for how it works.

## Documentation

| Document | For |
|---|---|
| [`docs/FEATURES.md`](docs/FEATURES.md) | What operators can do: overlay types, library, ad breaks, automation, schedule, tracking, new API |
| [`SETUP.md`](SETUP.md) | Running it on your own machine — Ubuntu and Windows |
| [`docs/PRODUCTION_DEPLOYMENT.md`](docs/PRODUCTION_DEPLOYMENT.md) | Deploying dev / stg / prd on EC2 behind an ALB: install, upgrade, rollback, operations |
| [`docs/INFRA_REQUEST.md`](docs/INFRA_REQUEST.md) | What the infrastructure team provisions: ports, paths, security groups, ALB, RDS |

## What's here

```
backend/    FastAPI server: ingest + manifest mirror/rewrite + ffmpeg overlay transcode pool
            + overlaid-segment serving + status websocket; Alembic migrations
frontend/   React + Vite + hls.js operator console, on Rebuffer-Analyzer's Signal Clarity
            design system (Tailwind theme + shared UI kit); nginx locations template
deploy/     prereqs-ubuntu.sh, install.sh, systemd unit, nginx site, backup.sh, setup-windows.ps1
tools/      gen_origin.py — local multi-variant LIVE HLS origin simulator
docs/       deployment, infrastructure request, research, architecture
.githooks/  pre-commit (secret scan) and commit-msg — enable with git config core.hooksPath .githooks
```

## Environments and URLs

Everything is served under **`/tvpstudio/`**, the same way in every environment:

| `TVPS_ENV` | Console |
|---|---|
| `local` | `http://127.0.0.1:5173/tvpstudio/` (`npm run dev`) |
| `dev` | `https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio/` |
| `stg`, `prd` | domains to be issued — set `TVPS_PUBLIC_ORIGIN` until then |

On a server, nginx listens on **8070** (what the load balancer targets) and forwards
`/tvpstudio/api`, `/tvpstudio/ws`, `/tvpstudio/hls` … to the backend on **127.0.0.1:8030**,
stripping the prefix. The backend's own routes (below) are unprefixed.

## Quick start (local)

```bash
cp backend/.env.example backend/.env          # set DB_PASS, or DB_ENABLED=0
cd backend && python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8030
# in another terminal
cd frontend && npm install && npm run dev     # → http://127.0.0.1:5173/tvpstudio/
python3 tools/gen_origin.py --port 8100       # optional local origin (use OVERLAY_BUFFER_SEGMENTS=2)
```

Windows commands, MySQL, and opening it from another machine are in [`SETUP.md`](SETUP.md).

**Server:** `sudo deploy/prereqs-ubuntu.sh && sudo deploy/install.sh` — see
[`docs/PRODUCTION_DEPLOYMENT.md`](docs/PRODUCTION_DEPLOYMENT.md).

### Tests

```bash
cd backend && .venv/bin/pytest -q             # no database or ffmpeg needed
cd frontend && npm run build                  # typecheck + build for /tvpstudio/
```

CI (`.github/workflows/ci.yml`) also migrates a real MySQL 8 and checks the deploy scripts and
the rendered nginx configuration.

### Use a real origin

Point the console (or `POST /tvpstudio/api/ingest`) at any live HLS master:

```bash
curl -X POST http://127.0.0.1:5173/tvpstudio/api/ingest \
  -H 'Content-Type: application/json' \
  -d '{"master_url":"https://your-cdn.example.com/Stream.m3u8","name":"live"}'
```

## Key API

Backend routes. Behind nginx (and the Vite proxy) every one is reached under
`/tvpstudio`, e.g. `/tvpstudio/api/channels`, `/tvpstudio/hls/{cid}/master.m3u8`.

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/ingest` | register a channel from an origin master; probes variants |
| GET  | `/api/channels` | list channels |
| GET  | `/api/channels/{cid}` | view a channel |
| PUT  | `/api/channels/{cid}` | update name / change origin (re-probes) |
| GET  | `/api/channels/{cid}/status` | live edge, buffer, `min_lead_seconds`, active overlays |
| DELETE | `/api/channels/{cid}` | **stop ingestion** — drops channel, overlays, timelines |
| GET  | `/hls/{cid}/master.m3u8` | our mirrored master (play this) |
| GET  | `/manifest/{cid}/{sess}/{v}.m3u8` | child manifest w/ overlay injection |
| GET  | `/segment/{cid}/{v}/{ov}/{seq}.ts` | a transcoded overlay segment (referenced by path, prefix included) |
| POST | `/api/overlays/upload` | upload an overlay image |
| POST | `/api/overlays` | schedule overlay by absolute PDT window |
| POST | `/api/overlays/relative` | schedule overlay N seconds ahead (clamped to `min_lead_seconds`) |
| GET  | `/api/channels/{cid}/overlays` | list overlays with `status` (scheduled/active/completed/expired) + `injected_count` |
| DELETE | `/api/overlays/{id}` | remove an overlay |
| GET  | `/api/channels/{cid}/debug` | per-segment PDT / coverage / transcode status |
| GET  | `/api/channels/{cid}/insights` | viewer sessions + overlay deliveries for a channel |
| GET  | `/api/health` | database / ffmpeg / ffprobe / free disk; **503** when degraded |
| WS   | `/ws` | per-segment transcode + overlay lifecycle events |

Automation rules, ad breaks, tracking, the overlay library and more: see the endpoint table in
[`docs/FEATURES.md`](docs/FEATURES.md#new-api-endpoints).

### Playback correctness (how the live playlist stays valid)

Each segment's fate (origin vs overlaid) is **frozen the first time it is
published** and never changes on reload — satisfying the HLS rule that a
segment at a given Media Sequence Number is immutable. The live edge **waits**
for an overlay transcode to be ready before publishing that segment (rather than
publishing origin and swapping later), and `EXT-X-DISCONTINUITY-SEQUENCE` is
incremented as discontinuities scroll out, per RFC 8216. Overlay segments are
referenced by path, prefix included (`/tvpstudio/segment/…`); origin segments keep their
absolute origin URLs. This is what eliminates the `levelParsingError` /
buffering you get when a manifest mutates already-published segments.

## Configuration

Everything comes from the environment. `backend/.env` is loaded at startup if
present (real environment variables win over it), so a systemd unit or container
can override without editing the file. **[`backend/.env.example`](backend/.env.example)
is the authoritative list** — copy it to `backend/.env` and edit. `.env` is
gitignored and must never be committed.

| Var | Default | Meaning |
|-----|---------|---------|
| `TVPS_ENV` | `local` | `local` \| `dev` \| `stg` \| `prd` — picks the origin and CORS from the table in `config.py`; an unknown name refuses to start |
| `TVPS_PUBLIC_ORIGIN` | from `TVPS_ENV` | override the environment's origin (required for stg/prd until their domains are added) |
| `TVPS_BASE_PATH` | `/tvpstudio` | the path everything is served under behind nginx |
| `TVPS_HOST` / `TVPS_PORT` | `127.0.0.1` / `8030` | where uvicorn binds |
| `TVPS_CORS_ORIGINS` | from `TVPS_ENV` | comma-separated override |
| `PUBLIC_BASE_URL` | origin + base path | the address a **viewer** reaches; every manifest/segment URL is built from it. Set only to bypass nginx and the prefix |
| `OVERLAY_BUFFER_SEGMENTS` | `6` | how far behind live we hold the output (the transcode headroom). **Must stay below the origin's window depth** — at or above it, the hold-back consumes the whole window and the output manifest comes back empty |
| `OVERLAY_HEVC_EXTRA_BUFFER` | `3` | extra hold-back when the origin is HEVC (libx265 is heavier) |
| `OVERLAY_MAX_WORKERS` | one per CPU core | concurrent ffmpeg transcodes |
| `OVERLAY_FAST_GRAPH` | `1` | draw overlays the cheap way, same picture; `0` = the original way |
| `OVERLAY_HWACCEL` | `none` | `none` \| `qsv` \| `nvenc`; a failed hardware encode retries in software. Servers have no Quick Sync — keep `none` there |
| `OVERLAY_ENCODER_PRESET` | `ultrafast` | x264/x265 preset for the squeezed overlay segments |
| `OVERLAY_ENCODER_CRF` | `28` | encode quality for overlay segments |
| `OVERLAY_ENCODER_THREADS` | `1` | per-encode thread cap (`0` = let ffmpeg choose) |
| `OVERLAY_DATA_DIR` | `backend/data` | overlaid segments + uploads; must persist across reboots |
| `OVERLAY_SEGMENT_RETENTION` | `1800` | transcoded segments older than this (seconds) are swept |
| `OVERLAY_RETENTION_INTERVAL` | `300` | how often the sweeper runs (seconds) |
| `OVERLAY_MIN_FREE_DISK_MB` | `2048` | free space below which `/api/health` reports degraded |
| `OVERLAY_VERIFY_TLS` | `1` | verify origin TLS certs; set `0` only for a chain this host cannot validate |
| `OVERLAY_LOG_LEVEL` | `INFO` | set `DEBUG` to log the full ffmpeg command per transcode |
| `OVERLAY_LOG_DIR` | `<repo>/logs` | rotating `backend.log` location |
| `FFMPEG_BIN` / `FFPROBE_BIN` | `ffmpeg` / `ffprobe` | absolute paths if they are not on the service's PATH |
| `DB_ENABLED` | `1` | set `0` to run purely in-memory (no MySQL) |
| `DB_HOST` / `DB_PORT` | `localhost` / `3306` | MySQL connection |
| `DB_USER` / `DB_NAME` | `root` / `instream_overlay` | MySQL user + database |
| `DB_PASS` | **none — required** | no default on purpose; the app stops at startup and names it if unset |

## Database (MySQL)

Channels and overlays are persisted to MySQL so registered channels survive
restarts. The database is created if missing and its schema is migrated by
**Alembic** at startup (`python -m app.migrate` runs the same thing from
`deploy/install.sh`), so a user granted `ALL PRIVILEGES ON <db>.*` is enough. A
database created by an older build is stamped at the baseline and kept. If MySQL
is unreachable the backend logs a warning and continues in-memory.

> On Ubuntu, `root@localhost` authenticates over the unix socket rather than
> with a password, so the backend cannot log in as root over TCP. Create a
> dedicated user — see [`SETUP.md`](SETUP.md#3-mysql-optional).

The four overlay types are **L-band**,
**top_band**, **bottom_band**, and **pip**, each rendered as an animated
squeeze-back (the main video is scaled into a pocket while the band/ad art
shows in the freed area), encoded to match the origin codec (HEVC or H.264).

## Debugging "my overlay isn't showing"

The backend logs each step under the `overlay.*` loggers — to the uvicorn
console **and** to a rotating file at **`logs/backend.log`** (repo root; on a server
`/var/log/tvpstudio/backend.log`; override with `OVERLAY_LOG_DIR`). uvicorn's own request/error logs are captured there too.
Watch for:

- `ingested channel=… variants=N` and per-variant codec/profile/level.
- `overlay created (relative) … window=… origin_has_pdt=True/False`. If
  **`origin_has_pdt=False`**, your origin omits `#EXT-X-PROGRAM-DATE-TIME`, and
  overlay matching (which is wall-clock based) can't work — you'll also get a
  loud `WARNING`.
- `queued transcode …` → `transcoded … in Nms (bytes)` on success, or
  `transcode FAILED …` with the **ffmpeg stderr** on failure (codec mismatch,
  fMP4/CMAF segments, unreachable origin segment, etc.).
- `child vN: … covered=C overlaid=O waiting=W`. If `covered=0`, the log prints
  the exposed PDT range vs your overlay windows so you can see the mismatch.

There's also a JSON **debug endpoint** that shows, for each origin segment, its
PDT, which overlay covers it, and its transcode status + any error:

```bash
curl "http://127.0.0.1:5173/tvpstudio/api/channels/<channel_id>/debug?variant_index=0" | jq
```

Note: because we hold the output `OVERLAY_BUFFER_SEGMENTS` behind the live edge,
a freshly scheduled overlay near the live edge takes roughly
`buffer × segment_duration` seconds to surface in the output — give it ~20s.

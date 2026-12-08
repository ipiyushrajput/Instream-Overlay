# Setup

Running TV Plus STUDIO (Instream-Overlay) on **your own machine**, on **Ubuntu** or
**Windows**. Every step gives the command for both.

> **Deploying to a server (dev / stg / prd on EC2)?** Use
> [`docs/PRODUCTION_DEPLOYMENT.md`](docs/PRODUCTION_DEPLOYMENT.md) — `deploy/prereqs-ubuntu.sh`
> and `deploy/install.sh` do all of it. What the infra team provisions is in
> [`docs/INFRA_REQUEST.md`](docs/INFRA_REQUEST.md).

- [What runs where](#what-runs-where)
- [1. Prerequisites](#1-prerequisites)
- [2. Get the code](#2-get-the-code)
- [3. MySQL (optional)](#3-mysql-optional)
- [4. Configure `backend/.env`](#4-configure-backendenv)
- [5. Backend](#5-backend)
- [6. Frontend](#6-frontend)
- [7. Try it](#7-try-it)
- [Opening it from another machine](#opening-it-from-another-machine)
- [Git hooks](#git-hooks)
- [Troubleshooting](#troubleshooting)

## What runs where

Everything lives under **`/tvpstudio/`** — the same path as on the servers — so what you test
locally is what gets deployed.

| Piece | Port | URL |
|---|---|---|
| Backend (uvicorn) | **8030** | `http://127.0.0.1:8030/api/health` (unprefixed; you rarely call it directly) |
| Console, development (`npm run dev`) | **5173** | **`http://127.0.0.1:5173/tvpstudio/`** |
| Console, built (`npm run preview`, or nginx) | **8070** | `http://127.0.0.1:8070/tvpstudio/` |
| MySQL (optional) | 3306 | |
| Origin simulator (`tools/gen_origin.py`) | 8100 | `http://127.0.0.1:8100/master.m3u8` |

The console calls `/tvpstudio/api`, `/tvpstudio/ws`, `/tvpstudio/hls` … on whatever served it.
Vite's dev and preview servers forward those to the backend and strip the prefix, exactly as
nginx does on the servers — so nothing in the frontend names a host.

---

## 1. Prerequisites

| Need | Version | Why |
|---|---|---|
| `ffmpeg` + `ffprobe` | any recent | the overlay transcode; health reports degraded without them |
| Python | **3.12** | backend (`pydantic` 2.7 does not build on 3.13) |
| Node | 20 or 22 | console build (Vite 5) |
| MySQL 8 | optional | persistence — or run in memory with `DB_ENABLED=0` |

### Ubuntu

```bash
sudo apt-get update
sudo apt-get install -y ffmpeg git curl build-essential
# Python 3.12: Ubuntu 24.04 has it; on 22.04 use deadsnakes
sudo apt-get install -y python3.12 python3.12-venv python3.12-dev \
  || { sudo add-apt-repository -y ppa:deadsnakes/ppa && sudo apt-get install -y python3.12 python3.12-venv python3.12-dev; }
# Node 22 (Ubuntu's own is too old for Vite 5)
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt-get install -y nodejs

ffmpeg -version | head -1; python3.12 --version; node -v
```

### Windows

```powershell
winget install --id Gyan.FFmpeg --exact
winget install --id Python.Python.3.12 --exact
winget install --id OpenJS.NodeJS.LTS --exact
# open a NEW terminal so PATH picks them up
ffmpeg -version | Select-Object -First 1; py -3.12 --version; node -v
```

Or run `powershell -ExecutionPolicy Bypass -File deploy\setup-windows.ps1`, which installs the
above with winget and does steps 5–6 for you.

## 2. Get the code

```bash
git clone https://github.com/ipiyushrajput/Instream-Overlay.git
cd Instream-Overlay
git config core.hooksPath .githooks      # see "Git hooks" below — both OSes
```

## 3. MySQL (optional)

Skip this and set `DB_ENABLED=0` in step 4 to run in memory (channels are lost on restart).

```bash
# Ubuntu
sudo apt-get install -y mysql-server && sudo systemctl enable --now mysql
sudo mysql <<'SQL'
CREATE DATABASE IF NOT EXISTS instream_overlay CHARACTER SET utf8mb4;
CREATE USER IF NOT EXISTS 'overlay'@'localhost' IDENTIFIED BY 'choose-a-password';
GRANT ALL PRIVILEGES ON instream_overlay.* TO 'overlay'@'localhost';
SQL
```

```powershell
# Windows — the installer asks for a root password; then run the same SQL in
# "MySQL 8.0 Command Line Client"
winget install --id Oracle.MySQL --exact
```

On Ubuntu, `root@localhost` logs in through the unix socket, not a password, so the backend
cannot use it over TCP — hence the dedicated user. The schema is created and migrated by the
backend itself on startup (Alembic).

## 4. Configure `backend/.env`

```bash
cp backend/.env.example backend/.env          # Ubuntu
```
```powershell
Copy-Item backend\.env.example backend\.env   # Windows
```

For a laptop, change only these:

```ini
TVPS_ENV=local
DB_USER=overlay
DB_PASS=choose-a-password        # or DB_ENABLED=0
DB_NAME=instream_overlay
OVERLAY_BUFFER_SEGMENTS=2        # only for the local origin simulator (6-segment window)
# OVERLAY_HWACCEL=qsv            # an Intel machine with Quick Sync; otherwise leave none
```

`.env` is git-ignored — never commit it. An empty value means "use the default".

## 5. Backend

### Ubuntu

```bash
cd backend
python3.12 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8030
```

### Windows

```powershell
cd backend
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8030
```

It logs `starting up: env=local public=http://127.0.0.1:5173/tvpstudio …`. If something
required is missing it stops at once and names it. Logs also go to `logs/backend.log`.

**Tests** (no database or ffmpeg needed): `.venv/bin/pytest -q` /
`.venv\Scripts\python.exe -m pytest -q`.

## 6. Frontend

Same commands on both systems:

```bash
cd frontend
npm install
npm run dev          # → http://127.0.0.1:5173/tvpstudio/
```

To check the production build instead: `npm run build && npm run preview` →
`http://127.0.0.1:8070/tvpstudio/`. Both proxy to the backend on 8030 (`TVPS_PORT` changes it).

## 7. Try it

```bash
python3 tools/gen_origin.py --port 8100        # Windows: py -3.12 tools\gen_origin.py --port 8100
```

Open `http://127.0.0.1:5173/tvpstudio/`, register `http://127.0.0.1:8100/master.m3u8`, and in
the channel console pick a default band and **Schedule overlay**. The rail's health chip shows
`HEALTHY · LOCAL` when the backend, database, ffmpeg and disk are all fine.

## Opening it from another machine

The playlists the backend writes carry absolute URLs built from `TVPS_ENV`'s origin
(`http://127.0.0.1:5173` for `local`), which only works on the machine itself. To open the
console from another computer — e.g. your Windows box at `107.109.131.68`:

```ini
# backend/.env
TVPS_PUBLIC_ORIGIN=http://107.109.131.68:5173     # the address the OTHER machine uses
```

then restart the backend and open `http://107.109.131.68:5173/tvpstudio/`. Allow the port
through the firewall:

```powershell
# Windows, as Administrator
New-NetFirewallRule -DisplayName "TV Plus STUDIO 5173" -Direction Inbound -Protocol TCP -LocalPort 5173 -Action Allow
New-NetFirewallRule -DisplayName "TV Plus STUDIO 8070" -Direction Inbound -Protocol TCP -LocalPort 8070 -Action Allow
```
```bash
sudo ufw allow 5173/tcp    # Ubuntu
```

The backend itself (8030) never needs opening: the console reaches it through Vite.

## Git hooks

`git config core.hooksPath .githooks` (once per clone) enables:
- **pre-commit** — refuses a staged `.env`, or any secret value from `backend/.env` appearing in
  staged content;
- **commit-msg** — strips AI-attribution trailers (`Co-Authored-By: Claude…`,
  `Claude-Session:`), so the repository's only contributor stays its owner.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Backend exits at startup naming `DB_PASS` | `.env` missing or `DB_PASS` empty | set it, or `DB_ENABLED=0` |
| …naming `TVPS_ENV` or `TVPS_PUBLIC_ORIGIN` | unknown env, or stg/prd without a domain | `TVPS_ENV=local` on a laptop |
| `Access denied for user 'root'@'localhost'` (Ubuntu) | root uses the unix socket | create the `overlay` user (step 3) |
| Console loads, every call fails | backend not running on 8030, or `TVPS_PORT` differs between backend and Vite | start the backend; same `TVPS_PORT` for both |
| `pip install` fails building `pydantic-core` | Python 3.13 | use 3.12 (`python3.12` / `py -3.12`) |
| Output playlist has headers but no segments | `OVERLAY_BUFFER_SEGMENTS` ≥ the origin's window depth | lower it (2 for the local simulator) |
| Output plays on this machine, not on another | playlists point at `127.0.0.1` | set `TVPS_PUBLIC_ORIGIN` (above) |
| `/tvpstudio/api-docs` shows JSON 404 | an old Vite config proxying `/tvpstudio/api` without the slash | pull the latest `frontend/vite.config.js` |
| Overlay shows `expired` | its window passed while nothing played the output | keep the Output player open when testing; injection happens as the output is played |

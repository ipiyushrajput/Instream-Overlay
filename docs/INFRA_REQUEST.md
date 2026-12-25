# TV Plus STUDIO (Instream-Overlay) — infrastructure request

What the TV Plus STUDIO team needs provisioned for **dev, stg and prd**, and the values to send
back. The reasoning and the full configuration are in
[`PRODUCTION_DEPLOYMENT.md`](PRODUCTION_DEPLOYMENT.md). The layout follows Rebuffer-Analyzer
(StreamLens), so it can be provisioned the same way.

TV Plus STUDIO burns in-stream overlays (L-band, top/bottom band, PIP) into a live HLS
stream. It is a Python (FastAPI) backend that mirrors live HLS playlists and transcodes
**only** the segments inside an overlay window with ffmpeg, plus a static React console
served by nginx, all under **`/tvpstudio/`**. Per environment:

- **one** EC2 instance runs both nginx and the backend (see §1 — it must not be scaled out);
- it uses one MySQL database;
- it uploads transcoded segments, overlay art and proof stills to S3, and players fetch the
  segments from CloudFront (§4a). Its own disk is only a working cache.

> **There is no login yet.** The Self-Serve login will be integrated later. Until then the
> load balancer **must** restrict access to office/VPN CIDRs (§2). Do not expose the
> environment to the internet without it.

---

## 0. Ports and paths

TV Plus STUDIO lives under **`/tvpstudio/`** on the environment's host name and never claims
`/`, so it can share an ALB and a host name with other sites:

| Environment | URL |
|---|---|
| dev | `https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio/` |
| stg | `https://<stg domain>/tvpstudio/` — *domain to be confirmed* |
| prd | `https://<prd domain>/tvpstudio/` — *domain to be confirmed* |

The browser talks only to nginx. nginx serves the page and forwards the API, the WebSocket and
the HLS playback paths to the backend on the same machine, stripping the `/tvpstudio` prefix.

```
Browser ──HTTPS 443──▶ ALB ──HTTP 8070──▶ EC2: nginx ──127.0.0.1:8030──▶ uvicorn (backend)
                                                                            │
                                                                            ├─TCP 3306──▶ RDS MySQL
                                                                            └─TCP 80/443─▶ internet (channel origins)
```

### Ports

| Port | Who listens | Reachable from |
|---|---|---|
| **8070** | nginx — UI, API, WebSocket, HLS playback | **The ALB's security group only** |
| **8030** | uvicorn backend | **`127.0.0.1` only** — never in a security-group rule |
| 8001, 8010, 8080 | Reserved: Metanalyser (8001) and StreamLens (8010, 8080) | Not used by TV Plus STUDIO, so it can share a host with them |

### Security group rules

| # | From | To | Port | Purpose |
|---|---|---|---|---|
| 1 | ALB security group | EC2 instance | TCP **8070** | The web UI, API, WebSocket and HLS playback |
| 2 | EC2 instance | RDS | TCP **3306** | Database |
| 3 | EC2 instance | Internet, any host | TCP **443** and **80** | Channel origins/CDNs (any host), default overlay art, package installs (§6) |
| 4 | EC2 instance | DNS resolver | 53 | Name resolution |
| 5 | Administrators | EC2 instance | SSH 22 / SSM | Administration |

- **No inbound rule for 8030.** The backend binds to `127.0.0.1`.
- **Long-lived connections:** the WebSocket on `/tvpstudio/ws` stays open for the length of an
  operator's session. Anything between the browser and the instance needs an idle timeout of
  at least **3600 s** and must pass the WebSocket `Upgrade` header.

### Paths (what users and the load balancer call)

| Public path | Answered by (backend on `127.0.0.1:8030`) | What it is |
|---|---|---|
| `/tvpstudio` | nginx | Redirects (301) to `/tvpstudio/` |
| `/tvpstudio/` | nginx (static) | The operator console. Client routes under it: `/channels`, `/insights`, `/channel/{id}`, `/api-docs` |
| `/tvpstudio/healthz` | nginx | **Load balancer health check** — `200 ok`, never reaches the backend or the database |
| `/tvpstudio/health` | backend `/api/health` | Health of the backend, database, ffmpeg and disk as JSON; **503** when degraded |
| `/tvpstudio/api/*` | backend `/api/*` | REST API: ingest, channels, overlays, uploads, insights |
| `/tvpstudio/ws` | backend `/ws` | WebSocket: transcode and overlay events |
| `/tvpstudio/hls/{channel}/master.m3u8` | backend `/hls/...` | The overlaid output stream (master playlist) |
| `/tvpstudio/manifest/*`, `/tvpstudio/rendition/*` | backend, same path unprefixed | Live child and audio/subtitle playlists. **Must not be cached** (see §2) |
| `/tvpstudio/segment/*` | backend `/segment/...` | Transcoded overlay segments (`video/mp2t`), only while S3 is switched off; otherwise players fetch them from CloudFront (§4a) |
| `/tvpstudio/uploads/*` | backend `/uploads/...` | Overlay art |
| `/healthz` | nginx | Health check on the 8070 site itself, outside the prefix |

Every other path on the host (`/`, `/api/*` without the prefix, …) is **not** TV Plus STUDIO's
and must keep going to whatever the ALB's default rule serves today.

### nginx on the instance

The TV Plus STUDIO locations are one file, `/etc/nginx/snippets/tvpstudio.conf`, rendered by
`deploy/install.sh`. Either:
- the installer's own site serves it on **8070** (the default, and what §2 assumes); or
- with `--snippet-only`, the owner of an existing site adds one line inside its `server { }`:
  `include /etc/nginx/snippets/tvpstudio.conf;`

---

## 1. Compute — 1 instance per environment

| Item | Requirement |
|---|---|
| Type | EC2, **compute-optimised**: `c6i.2xlarge` or `c7i.2xlarge` (8 vCPU / 16 GB). Overlay transcoding is CPU-bound — every variant of every overlaid segment is re-encoded in parallel. See *Capacity* below for HEVC |
| Count | **Exactly one per environment.** Each channel's published playlist timeline lives in the backend's memory; two instances behind one target group would serve a player conflicting playlists and it would stall. Stickiness does not fix this (players are not browsers). |
| OS | Ubuntu **24.04 LTS** (22.04 also works; Python 3.12 then comes from deadsnakes), x86-64 |
| Disk | **100 GB gp3** root. Transcoded segments are kept 30 minutes, then swept; the health check reports degraded below 2 GB free |
| IAM | The instance profile from §4 |
| Time | NTP / Amazon Time Sync **enabled** — overlay windows are scheduled by wall-clock PDT |
| Inbound | TCP 8070 from the ALB only; SSH/SSM for administration. Ports 8001, 8010, 8080 stay free for other apps |
| Outbound | Unrestricted HTTPS/HTTP to the internet (§6) and the database |
| Packages | Python **3.12**, Node 22, nginx **1.30.7** (from nginx.org, the same pin as StreamLens), ffmpeg, rsync, MySQL client — `deploy/prereqs-ubuntu.sh` installs them; `deploy/install.sh` installs the application |

**Capacity.** Measured on 2.1 GHz Xeon vCPUs, for a channel with 1080p, 720p and 360p variants
at 30 fps and a band overlay on screen without a break:

| Channel codec | vCPUs in use while the overlay is on | On 8 vCPU | On 16 vCPU |
|---|---|---|---|
| H.264 | about 1.3 | 4 channels at once | 8 channels at once |
| HEVC | about 4 | 1 channel at once | 2 channels at once |

The channel counts are calculated from the measurements, leaving about a third of the CPU free.
More variants or 50/60 fps cost proportionally more. Only channels with an overlay on screen
count: the rest cost next to nothing.

For HEVC overlays on **two channels at once, use a `c7i.4xlarge`** (16 vCPU / 32 GB). The
2xlarge is enough for H.264 and for one HEVC channel at a time.

## 2. Load balancer (ALB)

| Item | Requirement |
|---|---|
| Listener | HTTPS 443 with an ACM certificate for the environment's host name (§0); HTTP → HTTPS redirect |
| Target group | The environment's single instance on port **8070** (HTTP) |
| Listener rule (shared ALB) | Path patterns **`/tvpstudio`** and **`/tvpstudio/*`** → the TV Plus STUDIO target group. With only `/tvpstudio/*`, a visitor who types `/tvpstudio` without the slash falls through to the default target and gets its 404; with both, nginx answers `/tvpstudio` with a redirect to `/tvpstudio/`. |
| Health check | `GET /tvpstudio/healthz` → `200`, interval 30 s. **Not** `/tvpstudio/health`: that one reaches the backend and the database on every probe, and answers 503 for a degraded dependency (e.g. low disk) that should alert, not take the only target out of service |
| Idle timeout | **3600 s** (the status WebSocket on `/tvpstudio/ws`) |
| Stickiness | Not needed (one target) |
| Caching | **None** in front of `/tvpstudio/hls/*`, `/tvpstudio/manifest/*`, `/tvpstudio/rendition/*`: live playlists change every few seconds, and a cached one stalls the player. If a CDN is ever put in front, these paths must be pass-through. |
| Request body | ≥ 32 MB (overlay art uploads) |
| **Access** | **Office / VPN CIDRs only** (security group on the ALB, or a WAF IP allowlist). **Mandatory** until the Self-Serve login is integrated — the application has no authentication of its own yet. |

## 3. Database — MySQL 8.0 (RDS)

| Item | Requirement |
|---|---|
| Engine | MySQL 8.0. May be the **same RDS instance as StreamLens**, with its own schema and user below — the load is small (channels, overlays, viewer sessions) |
| Sizing (if separate) | `db.t4g.medium`, 20 GB gp3, autoscaling on, Multi-AZ for prd |
| Parameters | `time_zone = UTC` |
| Backups | Automated, 14-day retention, point-in-time recovery. `deploy/backup.sh` also dumps nightly on the instance |
| Network | Private subnets; security group allows 3306 from the TV Plus STUDIO instance(s) only |
| Schema/user | Database **`tvpstudio`** (`utf8mb4`); user **`tvpstudio`** with `ALL PRIVILEGES ON tvpstudio.*`. That grant is enough: the application creates and migrates its own schema (Alembic) and touches nothing else |

```sql
CREATE DATABASE IF NOT EXISTS tvpstudio CHARACTER SET utf8mb4;
CREATE USER 'tvpstudio'@'%' IDENTIFIED BY '<from Secrets Manager>';
GRANT ALL PRIVILEGES ON tvpstudio.* TO 'tvpstudio'@'%';
```

## 4. IAM role for the instance

Instance profile `tvpstudio-instance-role`, with no access keys anywhere:
- `AmazonSSMManagedInstanceCore` (administration);
- `CloudWatchAgentServerPolicy` (logs and metrics);
- read access to the one Secrets Manager secret holding the database password, if the password
  is delivered that way;
- the bucket in §4a:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    { "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::<bucket>/tvpstudio/<env>/*" },
    { "Effect": "Allow",
      "Action": "s3:ListBucket",
      "Resource": "arn:aws:s3:::<bucket>" }
  ]
}
```

`ListBucket` is needed: without it S3 answers 403 instead of 404 for a missing file, and the
health check fails.

## 4a. S3 and CloudFront — delivery of overlaid segments

Overlaid segments are uploaded to S3 as soon as they are transcoded and the playlist points
players at CloudFront. Everything the application writes is under `tvpstudio/<env>/`:

| Prefix | Content | Read by | Expiry (lifecycle rule) |
|---|---|---|---|
| `segments/` | Overlaid segments, 1 to 4 MB each | Players, through CloudFront | **1 day** |
| `proof/` | One still per aired overlay, about 20 KB | The instance only | **30 days** |
| `art/` | Uploaded overlay art | The instance only | **Never** |

**Bucket**

| Item | Requirement |
|---|---|
| Region | The same region as the EC2 instance |
| Access | Block all public access: on. Default encryption (SSE-S3) is fine |
| Network | An S3 **gateway endpoint** in the instance's VPC, so uploads do not go through a NAT gateway |

**CloudFront distribution**

| Item | Requirement |
|---|---|
| Origin | The bucket, through **Origin Access Control**. The bucket policy lets this distribution `s3:GetObject` on `tvpstudio/<env>/segments/*` **only**, never `art/` or `proof/` |
| **CORS** | A response headers policy sending `Access-Control-Allow-Origin` (the managed `SimpleCORS` policy does this). **Required**: without it a browser player refuses every overlaid segment |
| Viewer protocol | HTTPS only |
| Methods | GET, HEAD |
| Caching | Managed `CachingOptimized` policy (honours the 1-day `Cache-Control` the application sets; query strings ignored) |
| Error caching | 403 and 404: minimum TTL **1 s** |
| Access | Open to start with. To restrict it later, use a WAF IP allowlist matching the ALB's; the application needs no change |

## 5. Monitoring and logs

| Item | Requirement |
|---|---|
| Health | ALB unhealthy-host alarm on `/tvpstudio/healthz`. Optionally a synthetic check on `/tvpstudio/health` that alerts (does not fail over) on `503` — its JSON names the failing dependency: `database`, `ffmpeg`, `ffprobe`, `s3` or `disk` |
| Logs | CloudWatch agent shipping the journald unit **`tvpstudio-backend`**, `/var/log/tvpstudio/backend.log` (rotating, 5 × 5 MB) and `/var/log/nginx/tvpstudio-*.log`; 30-day retention |
| Host | CPU (transcoding peaks during overlay windows), free disk on `/var/lib/tvpstudio`, memory (the service is capped at 60 % of the machine's) |

## 6. Outbound network from the instance

| Destination | Purpose |
|---|---|
| Any HTTPS/HTTP host | The channels' origins and CDNs — an operator can register a channel on any CDN |
| `d2b0puv2znzrgu.cloudfront.net` | The default overlay art, fetched once at startup (the app still runs without it) |
| S3 in the instance's region, TCP 443 (through the VPC gateway endpoint) | Segments, art and proof stills (§4a) |
| RDS endpoint, TCP 3306 | Database |
| PyPI, the npm registry | Installation and upgrades only |
| `nginx.org` (`/packages/ubuntu`), `deb.nodesource.com`, `ppa.launchpadcontent.net` (deadsnakes, 22.04 only), the Ubuntu mirrors | `deploy/prereqs-ubuntu.sh`: nginx 1.30.7, Node 22, Python 3.12 |
| DNS (VPC resolver) | Name resolution |

## 7. Values to send back to the TV Plus STUDIO team

| Value | Example |
|---|---|
| Application URL per environment | `https://tvplus-self-serve-dev.samsungcloud.tv/tvpstudio/` (dev); **stg and prd domains** |
| Instance ID / private IP per environment | `i-0abc…`, `10.0.0.5` |
| RDS endpoint, port, database, user | `xxxx.rds.amazonaws.com`, `3306`, `tvpstudio`, `tvpstudio` |
| RDS password | Through Secrets Manager / a secure channel — **never email or chat** |
| The CIDRs the ALB allows | So we can confirm who can reach it |
| S3 bucket name and region, per environment | `tvps-dev-media`, `us-west-2` |
| CloudFront address, per environment | `https://dxxxxxxxx.cloudfront.net` |
| CloudWatch log group names | So we can confirm logs arrive |

The application team then fills `/opt/tvpstudio/backend/.env` on the instance
(`TVPS_ENV=dev|stg|prd`, the `DB_*` values, `S3_BUCKET`, `S3_REGION` and `CDN_BASE_URL`, and for stg/prd `TVPS_PUBLIC_ORIGIN` until their
domains are added to the code), runs `deploy/install.sh`, and verifies with §7 of the
deployment guide.

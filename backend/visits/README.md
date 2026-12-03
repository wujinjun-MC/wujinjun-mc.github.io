# Visitor counter backend (`backend/visits`)

A small, dependency-free Python API that counts page loads and approximate
unique visitors for one or more site origins. The résumé page renders the
counts in the **Visitors** section between **Live Status** and **Skills**.

The backend is designed to be deployed independently on more than one server.
Every deployment owns its database and salt, and nothing is synchronized
between servers. Each frontend source is displayed as its own card, so the
page can show several independent counters at once.

- Standard library only: `http.server`, `sqlite3`, `hmac`, `secrets`.
- No cookies, no accounts, no raw IP or User-Agent storage.
- Site separation by exact `Origin` (with a `Referer` fallback).
- TLS, HTTP rate limiting, and request-size limits are handled by nginx.
- Python 3.8+ is sufficient. Confirm `sqlite3` is importable:

```bash
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
```

## Architecture

```
Browser (GitHub Pages)
  ├─ GET  /api/stats ───────────────┐
  └─ POST /api/hit (once per load) ─┤
                                    ▼
                            nginx (443, TLS, 429 limits)
                                    │  proxy_set_header X-Real-IP
                                    ▼
                         visits.service (127.0.0.1:8090)
                                    │
                                    ▼
                    SQLite: counters per origin
```

A page load sends one `POST /api/hit` to each configured source with tracking
enabled. The response contains the updated snapshot, so the card renders
without a second request. Later refreshes use `GET /api/stats` and never
increment anything.

## API

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/api/stats` | `200` snapshot for the requesting origin |
| `POST` | `/api/hit` | `200` updated snapshot after counting one page load |
| `OPTIONS` | `/api/hit`, `/api/stats` | `204` CORS preflight headers |
| `GET` | `/healthz` | `200` `{"ok":true,"schemaVersion":1}` (nginx allows loopback only) |

Snapshot:

```json
{
  "ok": true,
  "schemaVersion": 1,
  "origin": "https://wujinjun-mc.github.io",
  "trackingSince": "2026-12-03",
  "generatedAt": "2026-12-03T01:02:03.456Z",
  "totals": { "views": 12480, "visitors": 3162 },
  "today": { "date": "2026-12-03", "views": 31, "visitors": 12 }
}
```

Errors are JSON too:

```json
{ "ok": false, "error": "origin_not_allowed" }
```

| Status | `error` | Meaning |
| --- | --- | --- |
| `400` | `bad_request` | Invalid `Content-Length` or transfer encoding |
| `403` | `origin_not_allowed` | No allowed exact origin (CORS headers are not echoed) |
| `404` | `not_found` | Unknown path |
| `405` | `method_not_allowed` | Wrong method; `Allow` lists the supported one |
| `413` | `payload_too_large` | Body over 1 KiB |
| `500` | `internal_error` | Database or rendering failure (details stay in the log) |

CORS is strict: the response echoes the exact allowed `Origin` value in
`Access-Control-Allow-Origin` and sends `Vary: Origin`. There is no wildcard
and no `Access-Control-Allow-Credentials`.

### Origin rules

1. `Origin` is used when present.
2. Otherwise a `Referer` whose scheme and host form an allowed origin is used.
3. Otherwise the request gets `403` (except `/healthz`).
4. Origins are normalized: lowercase host, trailing slash and trailing DNS dot
   removed, default ports removed. Paths, queries, fragments, and credentials
   in the allowlist are rejected.

This is what separates different sites: one deployment can serve several
origins, and each gets its own counters. Removing an origin from the allowlist
does not delete its data; re-adding it restores access.

### Client identity

- The client IP comes from the socket by default.
- With `VISITS_TRUST_PROXY=1`, a valid `X-Real-IP` is used (nginx overwrites
  it). An invalid value falls back to the socket address.
- A fingerprint is
  `HMAC-SHA256(salt, origin + "\n" + [day + "\n"] + ip + "\n" + user_agent)`
  truncated to 32 hex characters.
- Daily fingerprints count unique visitors per UTC day. The all-time set counts
  unique visitors across days.
- Raw IPs and User-Agents are never written to the database or application logs.
- Counts are approximate: shared NATs/IPs undercount, and changing IPs or
  User-Agents overcount. Automated traffic may be counted; nginx rate limits
  cap floods.

## Data model

One SQLite database per deployment at `<data_dir>/visits.db`, schema
`PRAGMA user_version = 1`, WAL mode:

| Table | Contents |
| --- | --- |
| `origins` | origin and `tracking_since` date |
| `totals` | cumulative views and all-time unique visitors per origin |
| `days` | views and daily unique visitors per UTC day |
| `visitor_hashes` | all-time HMAC fingerprints (capped) |
| `day_hashes` | daily HMAC fingerprints for dedupe |

- Daily rows older than `VISITS_RETENTION_DAYS` are pruned; cumulative totals
  are not.
- `VISITS_MAX_UNIQUE_HASHES` caps the all-time table. Past the cap, views and
  daily visitors keep counting but all-time unique stops growing.
- The database is meant for a single service process. The HTTP layer serializes
  access through one lock, and SQLite transactions protect against accidental
  concurrent writers.
- A corrupt database or unsupported schema version fails at startup with a
  clear message. Nothing is deleted automatically.

## Configuration

All configuration is environment based.

| Variable | Default | Purpose |
| --- | --- | --- |
| `VISITS_BIND` | `127.0.0.1` | Bind address; keep it on loopback behind nginx |
| `VISITS_PORT` | `8090` | Internal port |
| `VISITS_DATA_DIR` | `<backend>/data` | Database, salt, and WAL files |
| `VISITS_ALLOWED_ORIGINS` | required | Comma-separated exact origins |
| `VISITS_TRUST_PROXY` | `0` | Use `X-Real-IP`; set to `1` behind nginx |
| `VISITS_RETENTION_DAYS` | `90` | Daily bucket retention (1–3650) |
| `VISITS_MAX_UNIQUE_HASHES` | `200000` | All-time fingerprint cap |
| `VISITS_SALT_FILE` | `<data_dir>/salt` | HMAC key; auto-created with mode 0600 |
| `VISITS_LOG_LEVEL` | `INFO` | Standard Python log level |

Relative paths are resolved from the process working directory. The default
data directory is relative to `server.py`.

Validate without starting anything:

```bash
VISITS_ALLOWED_ORIGINS="https://wujinjun-mc.github.io" \
  python3 backend/visits/server.py --check-config
```

`--check-config` prints the effective settings (never the salt value) and does
not create the data directory.

## Local development

1. Run the API with a loopback-only allowlist:

PowerShell:

```powershell
$env:VISITS_ALLOWED_ORIGINS = "http://localhost:8000,http://127.0.0.1:8000"
$env:VISITS_DATA_DIR = (Join-Path $PWD "backend/visits/data")
$env:VISITS_TRUST_PROXY = "0"
python backend/visits/server.py
```

Bash:

```bash
VISITS_ALLOWED_ORIGINS="http://localhost:8000,http://127.0.0.1:8000" \
VISITS_DATA_DIR="$PWD/backend/visits/data" \
VISITS_TRUST_PROXY=0 \
python3 backend/visits/server.py
```

2. Serve the site in another terminal with `python serve.py`.
3. For a real end-to-end check, temporarily set one source endpoint in
   `config/config.js` to `http://127.0.0.1:8090`, open
   `http://localhost:8000/`, and confirm the card counts one hit. Revert the
   endpoint to `""` afterwards.
4. Without a local backend, `http://localhost:8000/?demo=1` renders the fixture
   `data/visits.example.json` and sends no hits.

`backend/visits/data/` is ignored by git. Never commit the database, WAL files,
or the salt.

Tests (stdlib `unittest`):

```bash
python3 -m unittest discover -s backend/visits/tests -v
```

## Deployment (Debian/Ubuntu + systemd + nginx)

The examples use `/opt/visits`, `/var/lib/visits`, `/etc/visits/visits.env`,
and `visits.example.com`. Adjust every path and name.

### 1. User and directories

```bash
sudo useradd --system --home /var/lib/visits --shell /usr/sbin/nologin visits || true
sudo install -d -o visits -g visits -m 0700 /var/lib/visits
sudo install -d -o visits -g visits -m 0755 /opt/visits
sudo install -d -o root -g root -m 0755 /etc/visits
```

### 2. Code and configuration

```bash
sudo install -m 0644 backend/visits/server.py \
  backend/visits/config.py backend/visits/store.py /opt/visits/
sudo install -m 0600 -o root -g root \
  backend/visits/deploy/visits.env.example /etc/visits/visits.env
sudoedit /etc/visits/visits.env
```

Set at least:

```dotenv
VISITS_ALLOWED_ORIGINS=https://wujinjun-mc.github.io
VISITS_DATA_DIR=/var/lib/visits
VISITS_TRUST_PROXY=1
```

Add every site origin that will read this server, for example a custom domain
or `http://localhost:8000` for local preview. The service creates
`/var/lib/visits/salt` on first start.

Check the configuration as the service user:

```bash
sudo -u visits /usr/bin/python3 /opt/visits/server.py --check-config
```

### 3. systemd

```bash
sudo install -m 0644 backend/visits/deploy/visits.service.example \
  /etc/systemd/system/visits.service
sudo systemctl daemon-reload
sudo systemctl enable --now visits
sudo systemctl status visits --no-pager
journalctl -u visits -f
```

The unit validates configuration before starting, runs as `visits`, and only
allows writes under `/var/lib/visits`.

### 4. nginx and TLS

Install nginx, certbot, and the ACME webroot if needed:

```bash
sudo apt update
sudo apt install nginx certbot sqlite3
sudo install -d -m 0755 /var/www/certbot
```

Install the rate-limit zones (`/etc/nginx/conf.d/` is inside `http {}`):

```bash
sudo install -m 0644 backend/visits/deploy/nginx-visits-limits.conf \
  /etc/nginx/conf.d/visits-limits.conf
```

Create DNS records for `visits.example.com` and open ports 80 and 443. The full
site config references a Let's Encrypt certificate, so obtain it with a
temporary HTTP-only config first. Create
`/etc/nginx/sites-available/visits-bootstrap.conf`:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name visits.example.com;

    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }

    location / {
        return 404;
    }
}
```

Enable it, request the certificate, then disable the bootstrap config:

```bash
sudo ln -s /etc/nginx/sites-available/visits-bootstrap.conf \
  /etc/nginx/sites-enabled/visits-bootstrap.conf
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d visits.example.com
sudo rm /etc/nginx/sites-enabled/visits-bootstrap.conf
```

Certbot records the webroot, so renewals keep working through the ACME
location in the full site config below. Test renewal with
`sudo certbot renew --dry-run`.

Install and enable the site:

```bash
sudo install -m 0644 backend/visits/deploy/nginx-visits-site.conf.example \
  /etc/nginx/sites-available/visits.conf
sudoedit /etc/nginx/sites-available/visits.conf
sudo ln -s /etc/nginx/sites-available/visits.conf /etc/nginx/sites-enabled/visits.conf
sudo nginx -t
sudo systemctl reload nginx
```

The example provides:

- HTTP to HTTPS redirect and an ACME webroot location;
- TLS 1.2/1.3, HSTS, and `server_tokens off`;
- `POST /api/hit`: 30 requests/minute per IP, burst 5, 1 KiB body limit;
- `GET /api/stats`: 120 requests/minute per IP, burst 20;
- `GET /healthz`: loopback only;
- `location /`: `404`, so the API host serves nothing else;
- forwarded client IP headers (`X-Real-IP`, `X-Forwarded-For`) that match
  `VISITS_TRUST_PROXY=1`.

Tune the rates in `/etc/nginx/conf.d/visits-limits.conf` for your traffic. A
`429` is expected when a client floods the endpoint; the page shows that source
as unavailable and retries on its normal refresh interval.

### 5. Verify

```bash
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  https://visits.example.com/api/stats

curl -i -X POST -H "Origin: https://wujinjun-mc.github.io" \
  https://visits.example.com/api/hit

# Wrong method: 405 + Allow: POST
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  https://visits.example.com/api/hit

# Unknown origin: 403, no Access-Control-Allow-Origin
curl -i -H "Origin: https://evil.example" \
  https://visits.example.com/api/stats

# Look at the counters (as the service user)
sudo -u visits sqlite3 /var/lib/visits/visits.db \
  "SELECT origin, views, visitors FROM totals ORDER BY views DESC;"
```

## Frontend configuration

Set one source per deployment in `config/config.js`:

```js
visitorStats: {
    enabled: true,
    refreshSeconds: 60,
    respectDoNotTrack: true,
    demoEndpoint: "./data/visits.example.json",
    sources: [
        {
            id: "primary",
            label: "Primary node",
            endpoint: "https://visits.example.com",
            track: true,
            note: "Independent deployment"
        },
        {
            id: "backup",
            label: "Backup node",
            endpoint: "https://visits2.example.com",
            track: true,
            note: "Independent deployment"
        }
    ]
}
```

- `endpoint` is the backend base URL, without a trailing slash. The page calls
  `<endpoint>/api/hit` and `<endpoint>/api/stats`.
- `track: false` displays the source without sending it hits.
- Empty endpoints are skipped. If no endpoint is configured, the section shows
  a neutral empty state and sends no requests.
- `enabled: false` hides the whole section, its navbar item, and the hero link.
- `respectDoNotTrack: true` skips hits (but still displays stats) when the
  browser sends DNT.
- Counts are never merged: each source is an independent deployment and may
  legitimately show a different total.

Add each site origin to every backend's `VISITS_ALLOWED_ORIGINS`. A GitHub
Pages site is HTTPS, so the API endpoint must be HTTPS too; otherwise the
browser blocks it as mixed content.

### Demo mode

`http://localhost:8000/?demo=1` renders the sample sources in
`data/visits.example.json`, shows the **Demo Data** chip, and never contacts a
backend. Reloading the page keeps showing fixture data.

## Multiple servers

There is no synchronization, replication, or shared storage. To run more than
one independent counter:

1. Repeat the deployment on each server with its own domain, database, and
   salt.
2. Add the site origin(s) to each server's allowlist.
3. Add one `sources` entry per server in `config/config.js`.
4. Optionally set `track: false` on a server that should only be displayed.
5. Deploy the updated static page.

Each page load sends one hit to every tracking source, so each server maintains
its own view of the same traffic. Counts can differ if a server is down, rate
limited, or was deployed later. That is expected by design.

One deployment can also serve several sites: the `Origin` header selects the
counter partition, and CORS only allows listed origins.

## Operations

### Backup and restore

Stop writes or use SQLite's online backup:

```bash
sudo -u visits sqlite3 /var/lib/visits/visits.db \
  ".backup '/var/backups/visits.db'"
```

Back up the salt too. It is the HMAC key:

```bash
sudo install -d -m 0700 /var/backups/visits
sudo cp -a /var/lib/visits/salt /var/backups/visits/salt
```

To restore, stop the service, replace `visits.db` (and the salt if you want to
keep dedupe continuity), fix ownership, and start the service:

```bash
sudo systemctl stop visits
sudo install -o visits -g visits -m 0600 /var/backups/visits.db /var/lib/visits/visits.db
sudo install -o visits -g visits -m 0600 /var/backups/visits/salt /var/lib/visits/salt
sudo systemctl start visits
```

Losing the salt does not lose counts, but existing visitors cannot be matched,
so they may be counted as new.

### Updating the service

```bash
sudo install -m 0644 backend/visits/*.py /opt/visits/
sudo systemctl restart visits
sudo systemctl status visits --no-pager
```

If a future release changes `PRAGMA user_version`, back up the database first
and upgrade the code at the same time; older code refuses to start on a newer
schema.

### Retention and origins

- Daily buckets are pruned automatically at startup and when the UTC day
  changes. Cumulative totals are kept.
- To remove a site's data entirely:

```bash
sudo -u visits sqlite3 /var/lib/visits/visits.db \
  "PRAGMA foreign_keys=ON; DELETE FROM origins WHERE origin='https://old.example';"
```

### Logs

Application logs contain method, path, status, and origin only. They never
contain IPs, User-Agents, query strings, or the salt. nginx still logs client
IPs to `/var/log/nginx/visits.access.log`; apply your normal log rotation and
retention policy.

## Security and privacy

- The service binds to loopback and is reachable only through nginx.
- `VISITS_ALLOWED_ORIGINS` is an exact allowlist; unknown origins receive
  `403` without CORS headers.
- No cookies, browser storage, accounts, or credentials are involved.
- Raw IPs and User-Agents are hashed with a per-deployment salt and never
  stored. The salt is created with mode `0600`.
- Rate and connection limits are enforced by nginx; the app also rejects
  oversized bodies and unknown methods.
- A client can spoof `Origin` outside a browser, so a determined attacker can
  still inflate counts. Rate limits reduce casual abuse; a public counter is
  inherently best-effort.
- Do not expose the Python port directly. If `VISITS_TRUST_PROXY=1` while the
  port is public, clients can forge `X-Real-IP`.
- Never commit `/var/lib/visits` contents (database, WAL files, salt) or the
  environment file.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `403 origin_not_allowed` | The exact page origin is missing from `VISITS_ALLOWED_ORIGINS`; schemes and ports must match. |
| Every visitor looks like one | `VISITS_TRUST_PROXY` is `0` behind nginx, so all socket peers are loopback. Set it to `1` and confirm nginx sends `X-Real-IP`. |
| `429` responses | nginx rate/connection limits; raise the rates or burst values if legitimate traffic is affected. |
| `500 internal_error` | `journalctl -u visits`; check `/var/lib/visits` ownership and free space. |
| `database is locked` at startup | A second process is using the same data directory; stop it. |
| Card says unavailable | Open the browser network/console panel; check CORS (origin), HTTPS/mixed content, and the backend status. |
| Empty or zero counts | Call `/api/hit` with curl and an allowed `Origin`; confirm the database row exists. |
| Service will not start | Run `--check-config` as the service user; check the salt file is valid hex and the data directory is writable. |
| Certificate renewal fails | `certbot renew --dry-run`; ensure port 80 or the webroot is reachable. |

## Limits

This is a deliberately small service for a personal site. It is not a
general-purpose analytics platform: there is no bot filtering, attribution,
geographic breakdown, or cross-server merge, and unique visitors are an
approximation. One process per data directory is expected.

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
- TLS is handled by nginx (Mode A) or Cloudflare (Mode B); HTTP rate limiting and request-size limits are handled by nginx.
- Python 3.8+ is sufficient. Confirm `sqlite3` is importable:

```bash
python3 -c "import sqlite3; print(sqlite3.sqlite_version)"
```

## Architecture

Two edge layouts are supported; both reach the same Python service.

Mode A (public IP):

```
Browser (GitHub Pages)
  ├─ GET  /api/stats ───────────────┐
  └─ POST /api/hit (once per load) ─┤
                                    ▼
                            nginx (443, TLS, 429 limits)
                                    │  proxy_set_header X-Real-IP
                                    ▼
                  wujinjunmc-ghio-visits.service (127.0.0.1:8090)
                                    │
                                    ▼
                    SQLite: counters per origin
```

Mode B (no public IP, Cloudflare Tunnel):

```
Browser (GitHub Pages, HTTPS)
  ├─ GET  /api/stats ───────────────┐
  └─ POST /api/hit (once per load) ─┤
                                    ▼
                     Cloudflare edge (public HTTPS)
                                    │  existing Cloudflare Tunnel (outbound)
                                    ▼
                    nginx (127.0.0.1:8080, HTTP, 429 limits)
                                    │  realip restores CF-Connecting-IP
                                    ▼
                  wujinjunmc-ghio-visits.service (127.0.0.1:8090)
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
| `GET` | `/healthz` | `200` `{"ok":true,"schemaVersion":1}` (loopback only; Mode B checks it directly on 8090) |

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

## Deployment modes

| Mode | Use when | Public ports | Public TLS |
| --- | --- | --- | --- |
| A | The host has a public IP | 80/443 (or only 443 after the initial certificate) | nginx + Let's Encrypt |
| B | The host has no public IP | none | Cloudflare edge through an existing Cloudflare Tunnel |

The service setup is shared: complete **Shared service setup** first, then
follow Mode A or Mode B for the edge. The examples use `/opt/wujinjunmc-ghio-visits`,
`/var/lib/wujinjunmc-ghio-visits`, `/etc/wujinjunmc-ghio-visits/visits.env`, and `wujinjunmc-ghio-visits.example.com`. Adjust
every path and name.

## Shared service setup

### 1. User and directories

```bash
sudo useradd --system --home /var/lib/wujinjunmc-ghio-visits --shell /usr/sbin/nologin wujinjunmc-ghio-visits || true
sudo install -d -o wujinjunmc-ghio-visits -g wujinjunmc-ghio-visits -m 0700 /var/lib/wujinjunmc-ghio-visits
sudo install -d -o wujinjunmc-ghio-visits -g wujinjunmc-ghio-visits -m 0755 /opt/wujinjunmc-ghio-visits
sudo install -d -o root -g root -m 0755 /etc/wujinjunmc-ghio-visits
```

### 2. Code and configuration

```bash
sudo install -m 0644 backend/visits/server.py backend/visits/config.py backend/visits/store.py /opt/wujinjunmc-ghio-visits/
sudo install -m 0640 -o root -g wujinjunmc-ghio-visits backend/visits/deploy/visits.env.example /etc/wujinjunmc-ghio-visits/visits.env
sudoedit /etc/wujinjunmc-ghio-visits/visits.env
```

Set at least:

```dotenv
VISITS_ALLOWED_ORIGINS=https://wujinjun-mc.github.io
VISITS_DATA_DIR=/var/lib/wujinjunmc-ghio-visits
VISITS_TRUST_PROXY=1
```

Add every site origin that will read this server, for example a custom domain
or `http://localhost:8000` for local preview. The service creates
`/var/lib/wujinjunmc-ghio-visits/salt` on first start.

Check the configuration as the service user:

```bash
sudo -u wujinjunmc-ghio-visits bash -c "set -a ; source /etc/wujinjunmc-ghio-visits/visits.env ; set +a ; /usr/bin/python3 /opt/wujinjunmc-ghio-visits/server.py --check-config"
```

### 3. systemd

```bash
sudo install -m 0644 backend/visits/deploy/visits.service.example \
  /etc/systemd/system/wujinjunmc-ghio-visits.service
sudo systemctl daemon-reload
sudo systemctl enable --now wujinjunmc-ghio-visits
sudo systemctl status wujinjunmc-ghio-visits --no-pager
journalctl -u wujinjunmc-ghio-visits -f
```

The unit validates configuration before starting, runs as `wujinjunmc-ghio-visits`, and only
allows writes under `/var/lib/wujinjunmc-ghio-visits`.

## Mode A: public IP + nginx TLS

The following steps require a public IP and open ports 80/443.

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
  /etc/nginx/conf.d/wujinjunmc-ghio-visits-limits.conf
```

Create DNS records for `wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com` and open ports 80 and 443. The full
site config references a Let's Encrypt certificate, so obtain it with a
temporary HTTP-only config first. Create
`/etc/nginx/sites-available/wujinjunmc-ghio-visits-bootstrap.conf`:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com;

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
sudo ln -sr /etc/nginx/sites-available/visits-bootstrap.conf \
  /etc/nginx/sites-enabled/wujinjunmc-ghio-visits-bootstrap.conf
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com
sudo rm /etc/nginx/sites-enabled/wujinjunmc-ghio-visits-bootstrap.conf
```

Certbot records the webroot, so renewals keep working through the ACME
location in the full site config below. Test renewal with
`sudo certbot renew --dry-run`.

Install and enable the site:

```bash
sudo install -m 0644 backend/visits/deploy/nginx-visits-site.conf.example \
  /etc/nginx/sites-available/wujinjunmc-ghio-visits.conf
sudoedit /etc/nginx/sites-available/wujinjunmc-ghio-visits.conf
sudo ln -sr /etc/nginx/sites-available/wujinjunmc-ghio-visits.conf /etc/nginx/sites-enabled/wujinjunmc-ghio-visits.conf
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

Tune the rates in `/etc/nginx/conf.d/wujinjunmc-ghio-visits-limits.conf` for your traffic. A
`429` is expected when a client floods the endpoint; the page shows that source
as unavailable and retries on its normal refresh interval.

### 5. Verify (Mode A)

```bash
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  https://wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com/api/stats

curl -i -X POST -H "Origin: https://wujinjun-mc.github.io" \
  https://wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com/api/hit

# Wrong method: 405 + Allow: POST
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  https://wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com/api/hit

# Unknown origin: 403, no Access-Control-Allow-Origin
curl -i -H "Origin: https://evil.example" \
  https://wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com/api/stats

# Look at the counters (as the service user)
sudo -u wujinjunmc-ghio-visits sqlite3 /var/lib/wujinjunmc-ghio-visits/visits.db \
  "SELECT origin, views, visitors FROM totals ORDER BY views DESC;"
```

## Deployment without a public IP (Mode B)

Use this mode when the host cannot accept inbound connections. Cloudflare
terminates public HTTPS, the existing Cloudflare Tunnel connects outbound, and
nginx listens only on loopback. There is no certbot, no public port, and no
nginx TLS.

### 1. Shared setup

Complete the **Shared service setup** steps 1-3. Keep `VISITS_TRUST_PROXY=1`;
nginx will restore the real client IP from `CF-Connecting-IP` and forward it
as `X-Real-IP`.

### 2. nginx origin

Install nginx and the SQLite client if they are not present:

```bash
sudo apt update
sudo apt install nginx sqlite3
```

Install the shared rate-limit zones and the tunnel profile:

```bash
sudo install -m 0644 backend/visits/deploy/nginx-visits-limits.conf \
  /etc/nginx/conf.d/wujinjunmc-ghio-visits-limits.conf
sudo install -m 0644 backend/visits/deploy/nginx-visits-tunnel.conf.example \
  /etc/nginx/sites-available/wujinjunmc-ghio-visits-tunnel.conf
sudoedit /etc/nginx/sites-available/wujinjunmc-ghio-visits-tunnel.conf
sudo ln -sr /etc/nginx/sites-available/wujinjunmc-ghio-visits-tunnel.conf \
  /etc/nginx/sites-enabled/wujinjunmc-ghio-visits-tunnel.conf
# Remove the Mode A profile if it is enabled on this host.
sudo rm -f /etc/nginx/sites-enabled/wujinjunmc-ghio-visits.conf
sudo nginx -t
sudo systemctl reload nginx
```

The profile:

- listens on `127.0.0.1:8080` only;
- trusts `CF-Connecting-IP` from loopback and rewrites `$remote_addr` before
  the rate limits and `X-Real-IP`;
- proxies only `/api/hit` and `/api/stats`;
- returns `404` for `/healthz` and every other path.

Verify the listener is not public:

```bash
ss -ltnp | grep 8080
# expected: 127.0.0.1:8080
```

The standard Debian/Ubuntu nginx package includes the realip module. Check it
with:

```bash
nginx -V 2>&1 | grep -o with-http_realip_module
```

If the directive is unavailable, install the standard nginx package; without
realip, rate limiting falls back to the tunnel's loopback address.

### 3. Existing Cloudflare Tunnel

The tunnel already exists; add the public hostname or ingress rule.

Dashboard-managed tunnel:

1. Cloudflare Zero Trust -> Networks -> Tunnels -> select the tunnel.
2. Public Hostname -> Add:
   - Subdomain: `wujinjunmc-ghio-visits`
   - Domain: your Cloudflare zone
   - Path: leave empty (recommended)
   - Service type: `HTTP`
   - URL: `127.0.0.1:8080`
3. Save. Cloudflare creates the proxied DNS record.

Locally-managed tunnel: add this rule to `/etc/cloudflared/config.yml` before
the final catch-all, keep any existing routes, and restart the connector:

```yaml
- hostname: wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com
  service: http://127.0.0.1:8080
- service: http_status:404
```

If the hostname has no DNS record yet, create the proxied route:

```bash
cloudflared tunnel route dns <TUNNEL-NAME-OR-UUID> wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com
```

Alternatively create a proxied CNAME to `<TUNNEL-UUID>.cfargotunnel.com` in
the Cloudflare DNS dashboard. Dashboard-managed tunnels create this record
when you save the Public Hostname.

The optional `path: ^/api/` form in
`backend/visits/deploy/cloudflared-config.yml.example` can reject non-API
paths at the tunnel as well. Use a dedicated hostname rather than a path
prefix so the nginx exact locations and the frontend endpoint stay simple.
The hostname must be on a Cloudflare-managed zone and covered by an edge
certificate; a first-level subdomain such as `wujinjunmc-ghio-wujinjunmc-ghio-visits.example.com` is covered
by Universal SSL, while deeper names may require Total TLS.

Outbound transport:

- `cloudflared` uses QUIC/UDP 7844 by default.
- If outbound UDP is blocked, set `protocol: http2` in the connector config
  (or `--protocol http2` in the service command) and restart it.
- Check the connector with `journalctl -u cloudflared -f` (the service name
  may differ) and the tunnel status in the dashboard.

### 4. Cloudflare edge settings

- Public HTTPS is provided by Cloudflare; do not install or renew certbot for
  this hostname.
- Enable SSL/TLS -> Edge Certificates -> Always Use HTTPS.
- API responses already send `Cache-Control: no-store`. If a Cache Rule or
  "Cache Everything" is configured, bypass `/api/*`.
- Do not put Cloudflare Access in front of `/api/*`; the frontend fetch cannot
  complete an interactive login/challenge.
- If WAF, Bot Fight Mode, or Under Attack Mode challenges `/api/*`, add a skip
  rule for that hostname/path. The API must stay reachable without an
  interactive challenge.
- HSTS can be enabled at the Cloudflare edge; nginx does not terminate public
  TLS in this mode.

### 5. Verify (Mode B)

Local origin checks:

```bash
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  http://127.0.0.1:8080/api/stats

curl -i -X POST -H "Origin: https://wujinjun-mc.github.io" \
  http://127.0.0.1:8080/api/hit

# Simulate the edge header. Only local callers can do this.
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  -H "CF-Connecting-IP: 203.0.113.7" \
  http://127.0.0.1:8080/api/hit
```

The access log should show `203.0.113.7` for the simulated request. Two
different `CF-Connecting-IP` values with the same User-Agent should produce
two visitors; repeating one value should only increment views.

Public endpoint checks through the tunnel:

```bash
curl -i -H "Origin: https://wujinjun-mc.github.io" \
  https://wujinjunmc-ghio-visits.example.com/api/stats

curl -i -X POST -H "Origin: https://wujinjun-mc.github.io" \
  https://wujinjunmc-ghio-visits.example.com/api/hit

# Unknown origin: 403, no Access-Control-Allow-Origin
curl -i -H "Origin: https://evil.example" \
  https://wujinjunmc-ghio-visits.example.com/api/stats

# Not exposed through the tunnel: both 404
curl -i https://wujinjunmc-ghio-visits.example.com/healthz
curl -i https://wujinjunmc-ghio-visits.example.com/
```

Health stays local:

```bash
curl -s http://127.0.0.1:8090/healthz
```

Rate limiting (expect some 429 responses after the burst):

```bash
for i in $(seq 1 40); do
  curl -s -o /dev/null -w "%{http_code}\n" \
    -H "Origin: https://wujinjun-mc.github.io" \
    https://wujinjunmc-ghio-visits.example.com/api/hit
done
```

Frontend: set `config.visitorStats.sources[0].endpoint` to
`https://wujinjunmc-ghio-visits.example.com`, add the site origin to
`VISITS_ALLOWED_ORIGINS` if it is not already listed, reload the page, and
confirm the card updates. Multiple sources remain independent.

### 6. Docker or remote cloudflared

If `cloudflared` runs in Docker without host networking, `127.0.0.1` inside the
container is not this host. Run the connector with host networking, or bind
nginx to a private address, allow only the tunnel host/Docker bridge in the
firewall, and change `set_real_ip_from` to that peer address. The security
model in this guide assumes only the tunnel can reach the origin listener.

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
            endpoint: "https://wujinjunmc-ghio-visits.example.com",
            track: true,
            note: "Independent deployment"
        },
        {
            id: "backup",
            label: "Backup node",
            endpoint: "https://wujinjunmc-ghio-visits2.example.com",
            track: true,
            note: "Independent deployment"
        }
    ]
}
```

- `endpoint` is the backend base URL, without a trailing slash. The page calls
  `<endpoint>/api/hit` and `<endpoint>/api/stats`.
- Use the public HTTPS hostname in either mode. In Mode B that is the
  Cloudflare Tunnel hostname, never `http://127.0.0.1:8080`.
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

In Mode B, each server can have its own Cloudflare Tunnel hostname; no data is
shared between tunnels.

One deployment can also serve several sites: the `Origin` header selects the
counter partition, and CORS only allows listed origins.

## Operations

### Backup and restore

Stop writes or use SQLite's online backup:

```bash
sudo -u wujinjunmc-ghio-visits sqlite3 /var/lib/wujinjunmc-ghio-visits/visits.db \
  ".backup '/var/backups/wujinjunmc-ghio-visits.db'"
```

Back up the salt too. It is the HMAC key:

```bash
sudo install -d -m 0700 /var/backups/wujinjunmc-ghio-visits
sudo cp -a /var/lib/wujinjunmc-ghio-visits/salt /var/backups/visits/salt
```

To restore, stop the service, replace `visits.db` (and the salt if you want to
keep dedupe continuity), fix ownership, and start the service:

```bash
sudo systemctl stop wujinjunmc-ghio-visits
sudo install -o wujinjunmc-ghio-visits -g wujinjunmc-ghio-visits -m 0600 /var/backups/visits.db /var/lib/wujinjunmc-ghio-visits/visits.db
sudo install -o wujinjunmc-ghio-visits -g wujinjunmc-ghio-visits -m 0600 /var/backups/visits/salt /var/lib/wujinjunmc-ghio-visits/salt
sudo systemctl start wujinjunmc-ghio-visits
```

Losing the salt does not lose counts, but existing visitors cannot be matched,
so they may be counted as new.

### Updating the service

```bash
sudo install -m 0644 backend/visits/*.py /opt/wujinjunmc-ghio-visits/
sudo systemctl restart wujinjunmc-ghio-visits
sudo systemctl status wujinjunmc-ghio-visits --no-pager
```

If a future release changes `PRAGMA user_version`, back up the database first
and upgrade the code at the same time; older code refuses to start on a newer
schema.

### Retention and origins

- Daily buckets are pruned automatically at startup and when the UTC day
  changes. Cumulative totals are kept.
- To remove a site's data entirely:

```bash
sudo -u wujinjunmc-ghio-visits sqlite3 /var/lib/wujinjunmc-ghio-visits/visits.db \
  "PRAGMA foreign_keys=ON; DELETE FROM origins WHERE origin='https://old.example';"
```

### Logs

Application logs contain method, path, status, and origin only. They never
contain IPs, User-Agents, query strings, or the salt. nginx still logs client
IPs to `/var/log/nginx/wujinjunmc-ghio-visits.access.log` (Mode A) or
`/var/log/nginx/wujinjunmc-ghio-visits-tunnel.access.log` (Mode B); apply your normal log
rotation and retention policy.

## Security and privacy

- The service binds to loopback and is reachable only through nginx.
- Mode B opens no inbound port: nginx listens on `127.0.0.1:8080` and the
  existing Cloudflare Tunnel connects outbound to Cloudflare.
- Mode B trusts `CF-Connecting-IP` only because nginx's peer is the local
  tunnel. Do not bind that listener to a public interface; local processes can
  spoof the header by design.
- Do not put Cloudflare Access or an interactive challenge in front of
  `/api/*`; the browser fetch cannot complete a login flow.
- Never commit `cloudflared` credentials, tokens, or local tunnel config.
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
- Never commit `/var/lib/wujinjunmc-ghio-visits` contents (database, WAL files, salt) or the
  environment file.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `403 origin_not_allowed` | The exact page origin is missing from `VISITS_ALLOWED_ORIGINS`; schemes and ports must match. |
| Every visitor looks like one | `VISITS_TRUST_PROXY` is `0`, or Mode B is missing `CF-Connecting-IP`/realip. Set it to `1`; in Mode B confirm `real_ip_header CF-Connecting-IP` and the access log. |
| `429` responses | nginx rate/connection limits; raise the rates or burst values if legitimate traffic is affected. |
| `500 internal_error` | `journalctl -u wujinjunmc-ghio-visits`; check `/var/lib/wujinjunmc-ghio-visits` ownership and free space. |
| `database is locked` at startup | A second process is using the same data directory; stop it. |
| Card says unavailable | Open the browser network/console panel; check CORS (origin), HTTPS/mixed content, and the backend status. |
| Empty or zero counts | Call `/api/hit` with curl and an allowed `Origin`; confirm the database row exists. |
| Service will not start | Run `--check-config` as the service user; check the salt file is valid hex and the data directory is writable. |
| Certificate renewal fails (Mode A) | `certbot renew --dry-run`; ensure port 80 or the webroot is reachable. |
| Cloudflare 502/1033 | The tunnel or nginx is down; check `systemctl status cloudflared nginx` and `journalctl -u cloudflared`. |
| Cloudflare 403/1020 or challenge | WAF/Bot Fight/Under Attack Mode is challenging `/api/*`, or the origin allowlist is wrong; add a skip rule for the API hostname/path or fix `VISITS_ALLOWED_ORIGINS`. |
| `/healthz` or `/` returns 404 through the tunnel | Expected in Mode B; check health directly on `127.0.0.1:8090`. |
| Stale counts through the tunnel | A Cloudflare Cache Rule is caching the API; bypass `/api/*`, or confirm `Cache-Control: no-store` reaches the edge. |
| `nginx -t` rejects `set_real_ip_from`/`real_ip_header` | The nginx build lacks the realip module; install the standard Debian/Ubuntu nginx package. |
| Mode B counts every visitor as one | `CF-Connecting-IP` is missing, realip is not active, or `VISITS_TRUST_PROXY=0`; check the nginx access log for the restored IP. |
| `cloudflared` cannot reach the origin | If the connector runs in Docker without host networking, `127.0.0.1:8080` is not this host; use host networking or bind/adjust `set_real_ip_from` and the firewall. |
| QUIC connection fails | Outbound UDP 7844 is blocked; set `protocol: http2` (TCP 7844) and restart the connector. |
| Certificate error for a deeper hostname | Use a first-level subdomain or enable Cloudflare Total TLS. |

## Limits

This is a deliberately small service for a personal site. It is not a
general-purpose analytics platform: there is no bot filtering, attribution,
geographic breakdown, or cross-server merge, and unique visitors are an
approximation. One process per data directory is expected. Mode B additionally
depends on the Cloudflare edge and the existing tunnel being available.

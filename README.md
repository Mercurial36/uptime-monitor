# Uptime Monitor

A lightweight, self-hosted API & website uptime monitor.

**Stack:** Python + FastAPI + SQLite + a single-file HTML dashboard. No external services, no build step — one process does everything.

![dashboard](dashboard-preview.png)

## Features

- Periodic HTTP checks (HEAD request, redirects followed, 10s timeout)
- Per-target check intervals (1 min / 5 min / 15 min / 1 hour)
- Up/down status, HTTP status code, and latency per check
- 24h uptime percentage and average latency per target
- Visual pip strip of the last 24h of checks with expandable history table
- Pause/resume and delete targets from the dashboard
- 7-day check retention, automatic cleanup
- REST API for everything the dashboard does

## Quick start

Requires Python 3.9+.

```bash
pip install -r requirements.txt
python app.py
```

Open **http://localhost:8000** — the dashboard is served at `/`, and the API is documented at http://localhost:8000/docs.

Add your first target from the dashboard form (name, URL, interval) or via the API:

```bash
curl -X POST http://localhost:8000/api/targets \
  -H "Content-Type: application/json" \
  -d '{"name": "My site", "url": "https://example.com", "interval_seconds": 300}'
```

## Configuration

Constants at the top of [app.py](app.py):

| Constant | Default | Meaning |
|---|---|---|
| `CHECK_INTERVAL_SECONDS` | `60` | How often the checker loop ticks |
| `HTTP_TIMEOUT_SECONDS` | `10` | Per-check request timeout |
| `CHECKERS` | `10` | Max concurrent checks |

Data lives in `monitor.db` (SQLite, created automatically). Checks older than 7 days are pruned on every tick.

## REST API

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/status` | All targets with current state, 24h uptime/latency, recent checks |
| `GET` | `/api/targets` | List targets |
| `POST` | `/api/targets` | Add target — `{name, url, interval_seconds}` |
| `PATCH` | `/api/targets/{id}` | Update — `{"enabled": bool}` and/or `{"interval_seconds": int}` |
| `DELETE` | `/api/targets/{id}` | Delete target and its check history |
| `GET` | `/api/targets/{id}/checks?hours=24` | Raw check history for one target |

A check is recorded **up** when the response status is `< 400`; connection errors, timeouts, and 4xx/5xx responses are recorded as **down**.

## HTTPS / TLS interception

The checker verifies TLS certificates using `ca_bundle.pem` (with certifi as fallback). If you run behind a corporate proxy or antivirus that intercepts TLS (e.g. AVG Web Shield), regenerate the bundle by exporting your system's trusted root certificates and appending certifi's bundle:

```bash
# Windows: export the Root store to PEM (e.g. via certutil or PowerShell),
# then concatenate with certifi's bundle:
python -c "import certifi; print(certifi.where())"
cat system_roots.pem "$(python -c 'import certifi; print(certifi.where())')" > ca_bundle.pem
```

If certificate verification fails for all your targets, this is usually the cause.

## Notes & limitations

- Checks use `HEAD` by default; some servers reject HEAD — points to watch if you monitor APIs that don't support it.
- A single instance is fine for dozens of targets; the checker is asyncio-based with bounded concurrency.
- No authentication — bind to localhost or put it behind a reverse proxy if exposed.
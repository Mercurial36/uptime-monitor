import asyncio
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl

DB_PATH = Path(__file__).parent / "monitor.db"
DASHBOARD_PATH = Path(__file__).parent / "dashboard.html"
CA_BUNDLE_PATH = Path(__file__).parent / "ca_bundle.pem"
CHECK_INTERVAL_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 10
CHECKERS = 10


def ssl_verify() -> str:
    # On networks with TLS-intercepting AV/proxies, certifi alone can't verify;
    # ca_bundle.pem (Windows root store + certifi) covers those CAs.
    try:
        import certifi
        certifi.where()
    except ImportError:
        return True
    return str(CA_BUNDLE_PATH) if CA_BUNDLE_PATH.exists() else certifi.where()

# ---------------------------------------------------------------- database

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db() -> None:
    with db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                interval_seconds INTEGER NOT NULL DEFAULT 60,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS checks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_id INTEGER NOT NULL REFERENCES targets(id) ON DELETE CASCADE,
                ts REAL NOT NULL,
                up INTEGER NOT NULL,
                status_code INTEGER,
                latency_ms REAL
            );
            CREATE INDEX IF NOT EXISTS idx_checks_target_ts ON checks(target_id, ts);
            """
        )


# ---------------------------------------------------------------- checker

async def run_check(client: httpx.AsyncClient, target: sqlite3.Row) -> None:
    start = time.perf_counter()
    up, status_code, latency_ms = 0, None, None
    try:
        resp = await client.head(target["url"], follow_redirects=True)
        status_code = resp.status_code
        up = 1 if resp.status_code < 400 else 0
    except httpx.HTTPError:
        pass
    latency_ms = round((time.perf_counter() - start) * 1000, 1)
    with db() as conn:
        conn.execute(
            "INSERT INTO checks (target_id, ts, up, status_code, latency_ms) VALUES (?,?,?,?,?)",
            (target["id"], time.time(), up, status_code, latency_ms),
        )
        conn.execute(
            "DELETE FROM checks WHERE target_id = ? AND ts < ?",
            (target["id"], time.time() - 7 * 24 * 3600),
        )


async def checker_loop() -> None:
    while True:
        try:
            await _check_once()
        except Exception as exc:
            print(f"checker loop error: {exc!r}", flush=True)
        await asyncio.sleep(max(1.0, CHECK_INTERVAL_SECONDS - (time.monotonic() - _LOOP_START[0])))


_LOOP_START = [time.monotonic()]


async def _check_once() -> None:
    _LOOP_START[0] = time.monotonic()
    now = time.time()
    with db() as conn:
        targets = conn.execute(
            "SELECT * FROM targets WHERE enabled = 1"
        ).fetchall()
        due = [
            t for t in targets
            if now - (
                conn.execute(
                    "SELECT MAX(ts) FROM checks WHERE target_id = ?", (t["id"],)
                ).fetchone()[0] or 0
            ) >= t["interval_seconds"]
        ]
    async with httpx.AsyncClient(
        timeout=HTTP_TIMEOUT_SECONDS,
        verify=ssl_verify(),
        trust_env=False,
        proxies={},
    ) as client:
        sem = asyncio.Semaphore(CHECKERS)

        async def guarded(t: sqlite3.Row) -> None:
            async with sem:
                await run_check(client, t)

        if due:
            await asyncio.gather(*(guarded(t) for t in due), return_exceptions=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    task = asyncio.create_task(checker_loop())
    yield
    task.cancel()


app = FastAPI(title="Uptime Monitor", lifespan=lifespan)

# ---------------------------------------------------------------- models

class TargetIn(BaseModel):
    name: str
    url: str
    interval_seconds: int = CHECK_INTERVAL_SECONDS


class TargetOut(BaseModel):
    id: int
    name: str
    url: str
    interval_seconds: int
    enabled: bool


# ---------------------------------------------------------------- routes

@app.get("/")
async def dashboard() -> FileResponse:
    return FileResponse(DASHBOARD_PATH)


@app.get("/api/targets")
async def list_targets() -> list[dict]:
    with db() as conn:
        rows = conn.execute("SELECT * FROM targets ORDER BY id").fetchall()
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "url": r["url"],
            "interval_seconds": r["interval_seconds"],
            "enabled": bool(r["enabled"]),
        }
        for r in rows
    ]


@app.post("/api/targets", status_code=201)
async def add_target(body: TargetIn) -> TargetOut:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO targets (name, url, interval_seconds, enabled, created_at) VALUES (?,?,?,1,?)",
            (body.name.strip(), str(body.url), body.interval_seconds,
             datetime.now(timezone.utc).isoformat()),
        )
        return TargetOut(
            id=cur.lastrowid, name=body.name.strip(), url=str(body.url),
            interval_seconds=body.interval_seconds, enabled=True,
        )


@app.patch("/api/targets/{target_id}")
async def update_target(target_id: int, body: dict) -> TargetOut:
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM targets WHERE id = ?", (target_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Target not found")
        enabled = int(bool(body.get("enabled", row["enabled"])))
        interval = int(body.get("interval_seconds", row["interval_seconds"]))
        if interval < 10:
            raise HTTPException(400, "interval_seconds must be >= 10")
        conn.execute(
            "UPDATE targets SET enabled = ?, interval_seconds = ? WHERE id = ?",
            (enabled, interval, target_id),
        )
    return TargetOut(
        id=target_id, name=row["name"], url=row["url"],
        interval_seconds=interval, enabled=bool(enabled),
    )


@app.delete("/api/targets/{target_id}", status_code=204)
async def delete_target(target_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM checks WHERE target_id = ?", (target_id,))
        conn.execute("DELETE FROM targets WHERE id = ?", (target_id,))


@app.get("/api/targets/{target_id}/checks")
async def target_checks(target_id: int, hours: int = 24) -> dict:
    hours = min(max(hours, 1), 24 * 7)
    since = time.time() - hours * 3600
    with db() as conn:
        rows = conn.execute(
            "SELECT ts, up, status_code, latency_ms FROM checks "
            "WHERE target_id = ? AND ts >= ? ORDER BY ts",
            (target_id, since),
        ).fetchall()
        target = conn.execute(
            "SELECT * FROM targets WHERE id = ?", (target_id,)
        ).fetchone()
    if not target:
        raise HTTPException(404, "Target not found")
    checks = [dict(r) for r in rows]
    up_count = sum(c["up"] for c in checks)
    latencies = [c["latency_ms"] for c in checks if c["up"] and c["latency_ms"] is not None]
    return {
        "target": {
            "id": target["id"], "name": target["name"], "url": target["url"],
            "interval_seconds": target["interval_seconds"],
            "enabled": bool(target["enabled"]),
        },
        "uptime_pct": round(up_count / len(checks) * 100, 2) if checks else None,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
        "checks": checks,
    }


@app.get("/api/status")
async def overview() -> list[dict]:
    since = time.time() - 24 * 3600
    with db() as conn:
        targets = conn.execute("SELECT * FROM targets ORDER BY id").fetchall()
        out = []
        for t in targets:
            checks = conn.execute(
                "SELECT up, status_code, latency_ms, ts FROM checks "
                "WHERE target_id = ? AND ts >= ? ORDER BY ts",
                (t["id"], since),
            ).fetchall()
            up_count = sum(c["up"] for c in checks)
            recent = checks[-30:]
            latencies = [c["latency_ms"] for c in checks if c["up"] and c["latency_ms"] is not None]
            out.append({
                "id": t["id"],
                "name": t["name"],
                "url": t["url"],
                "interval_seconds": t["interval_seconds"],
                "enabled": bool(t["enabled"]),
                "checks_24h": len(checks),
                "uptime_pct": round(up_count / len(checks) * 100, 2) if checks else None,
                "avg_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
                "current_up": bool(recent[-1]["up"]) if recent else None,
                "current_status": recent[-1]["status_code"] if recent else None,
                "current_latency_ms": recent[-1]["latency_ms"] if recent else None,
                "recent": [
                    {"ts": c["ts"], "up": bool(c["up"]),
                     "status_code": c["status_code"], "latency_ms": c["latency_ms"]}
                    for c in recent
                ],
            })
    return out


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
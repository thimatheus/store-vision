"""Painel na Vercel: recebe os eventos da loja e mostra os números. Nenhuma imagem sobe.

Variáveis de ambiente: DATABASE_URL (Postgres), INGEST_TOKEN, DASHBOARD_PASSWORD,
opcionais DASHBOARD_USER, STORE_TIMEZONE, DAILY_RESET_TIME.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qsl, urlencode

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from psycopg.rows import dict_row
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from summary import business_day_start, from_iso, history, summarize, to_iso  # noqa: E402

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_uuid TEXT PRIMARY KEY,
    store_id   TEXT NOT NULL,
    timestamp  TEXT NOT NULL,
    camera_id  TEXT NOT NULL,
    evento     TEXT NOT NULL,
    track_id   INTEGER NOT NULL,
    confianca  REAL NOT NULL,
    zone_id    TEXT,
    duration_s REAL,
    is_staff   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE TABLE IF NOT EXISTS coverage (
    store_id TEXT NOT NULL, start TEXT NOT NULL, "end" TEXT NOT NULL,
    PRIMARY KEY (store_id, start)
);
CREATE TABLE IF NOT EXISTS photos (
    event_uuid TEXT PRIMARY KEY, created TEXT NOT NULL, jpeg BYTEA NOT NULL
);
CREATE TABLE IF NOT EXISTS adjustments (timestamp TEXT NOT NULL, occupancy INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS agent (
    id INTEGER PRIMARY KEY, store_id TEXT NOT NULL, seen TEXT NOT NULL,
    heartbeat_s REAL NOT NULL, cameras TEXT NOT NULL
);
"""

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
_schema_ready = False


def database():
    global _schema_ready
    url = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL")
    if not url:
        raise HTTPException(500, "DATABASE_URL não configurada")
    conn = psycopg.connect(url, row_factory=dict_row, connect_timeout=10,
                           prepare_threshold=None)  # compatível com pooler
    if not _schema_ready:
        conn.execute(SCHEMA)
        conn.commit()
        _schema_ready = True
    return conn


def _equal(a: str, b: str) -> bool:
    return secrets.compare_digest(a.encode(), b.encode())


@app.middleware("http")
async def auth(request: Request, call_next):
    path = request.url.path
    if path == "/healthz":
        return await call_next(request)
    header = request.headers.get("authorization", "")
    # O computador da loja envia com o token; quem vê o painel usa a senha.
    if path == "/api/ingest" or (path == "/api/photo" and request.method == "POST"):
        token = os.environ.get("INGEST_TOKEN", "")
        if len(token) < 16 or not _equal(header, f"Bearer {token}"):
            return Response(status_code=401)
    else:
        password = os.environ.get("DASHBOARD_PASSWORD", "")
        if len(password) < 8:  # sem senha, nada é exposto na internet
            return Response("Defina DASHBOARD_PASSWORD (8+ caracteres).", status_code=503)
        user = os.environ.get("DASHBOARD_USER", "admin")
        expected = base64.b64encode(f"{user}:{password}".encode()).decode()
        if not _equal(header, f"Basic {expected}"):
            return Response(status_code=401,
                            headers={"WWW-Authenticate": 'Basic realm="store-vision"'})
    return await call_next(request)


class RestorePath:
    """A regra do vercel.json pode entregar o destino (/api/index) em vez do endereço
    pedido; o original vem no parâmetro vpath e é recolocado aqui, antes da autenticação."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            query = parse_qsl(scope.get("query_string", b"").decode(), keep_blank_values=True)
            original = next((v for k, v in query if k == "vpath"), None)
            if original is not None:
                scope = dict(scope)
                if scope["path"].rstrip("/") in ("/api/index", "/api/index.py"):
                    scope["path"] = "/" + original.lstrip("/")
                    scope["raw_path"] = scope["path"].encode()
                scope["query_string"] = urlencode([p for p in query if p[0] != "vpath"]).encode()
        await self.inner(scope, receive, send)


app.add_middleware(RestorePath)


@app.exception_handler(404)
async def not_found(request: Request, exc):
    # Mostrar o caminho recebido facilita diagnosticar o roteamento da hospedagem.
    return JSONResponse({"detail": "Not Found", "path": request.url.path}, status_code=404)


class Event(BaseModel):
    event_uuid: str = Field(max_length=64)
    timestamp: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
    camera_id: str = Field(max_length=64)
    evento: Literal["in", "out", "zone_dwell"]
    track_id: int
    confianca: float
    zone_id: str | None = Field(None, max_length=64)
    duration_s: float | None = None
    is_staff: int = 0


class Interval(BaseModel):
    start: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")
    end: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z$")


class Ingest(BaseModel):
    store_id: str = Field(max_length=64)
    heartbeat_s: float = 600
    events: list[Event] = Field(default=[], max_length=1000)
    cameras: list[dict] = Field(default=[], max_length=32)
    coverage: list[Interval] = Field(default=[], max_length=1000)


@app.post("/api/ingest")
def ingest(body: Ingest):
    with database() as conn:
        with conn.cursor() as cur:
            if body.events:
                # Reenvio não duplica; só a marca de funcionário pode mudar depois.
                cur.executemany(
                    "INSERT INTO events (event_uuid, store_id, timestamp, camera_id, evento,"
                    " track_id, confianca, zone_id, duration_s, is_staff)"
                    " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT (event_uuid) DO UPDATE SET is_staff = EXCLUDED.is_staff",
                    [(e.event_uuid, body.store_id, e.timestamp, e.camera_id, e.evento,
                      e.track_id, e.confianca, e.zone_id, e.duration_s, e.is_staff)
                     for e in body.events])
            if body.coverage:
                cur.executemany(
                    'INSERT INTO coverage (store_id, start, "end") VALUES (%s,%s,%s)'
                    ' ON CONFLICT (store_id, start) DO UPDATE'
                    ' SET "end" = GREATEST(coverage."end", EXCLUDED."end")',
                    [(body.store_id, i.start, i.end) for i in body.coverage])
            cur.execute(
                "INSERT INTO agent (id, store_id, seen, heartbeat_s, cameras)"
                " VALUES (1,%s,%s,%s,%s) ON CONFLICT (id) DO UPDATE SET store_id=EXCLUDED.store_id,"
                " seen=EXCLUDED.seen, heartbeat_s=EXCLUDED.heartbeat_s, cameras=EXCLUDED.cameras",
                (body.store_id, to_iso(datetime.now(timezone.utc)), body.heartbeat_s,
                 json.dumps(body.cameras)))
    return {"ok": True, "received": len(body.events)}


class Photo(BaseModel):
    event_uuid: str = Field(pattern=r"^[0-9a-f-]{36}$")
    jpeg: str = Field(max_length=300_000)  # base64


@app.post("/api/photo")
def save_photo(body: Photo):
    try:
        data = base64.b64decode(body.jpeg, validate=True)
    except ValueError:
        raise HTTPException(400, "foto inválida") from None
    if not data.startswith(b"\xff\xd8"):
        raise HTTPException(400, "não é JPEG")
    now = datetime.now(timezone.utc)
    keep = max(1, int(os.environ.get("PHOTO_DAYS", "7")))
    with database() as conn:
        conn.execute("INSERT INTO photos (event_uuid, created, jpeg) VALUES (%s,%s,%s)"
                     " ON CONFLICT (event_uuid) DO NOTHING", (body.event_uuid, to_iso(now), data))
        conn.execute("DELETE FROM photos WHERE created < %s", (to_iso(now - timedelta(days=keep)),))
    return {"ok": True}


@app.get("/api/photo/{event_uuid}")
def photo(event_uuid: str):
    with database() as conn:
        row = conn.execute("SELECT jpeg FROM photos WHERE event_uuid=%s", (event_uuid,)).fetchone()
    if not row:
        raise HTTPException(404)
    return Response(bytes(row["jpeg"]), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/events")
def day_events(date: str | None = None):
    """Entradas e saídas de um dia de operação, da mais recente para a mais antiga."""
    tz = os.environ.get("STORE_TIMEZONE", "America/Sao_Paulo")
    reset = os.environ.get("DAILY_RESET_TIME", "04:00")
    start = business_day_start(datetime.now(timezone.utc), tz, reset)
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "data inválida") from None
        start = start.replace(year=day.year, month=day.month, day=day.day)
    with database() as conn:
        rows = conn.execute(
            "SELECT e.event_uuid, e.timestamp, e.evento, e.is_staff,"
            " p.event_uuid IS NOT NULL AS photo FROM events e"
            " LEFT JOIN photos p ON p.event_uuid = e.event_uuid"
            " WHERE e.evento IN ('in','out') AND e.timestamp >= %s AND e.timestamp < %s"
            " ORDER BY e.timestamp DESC LIMIT 500",
            (to_iso(start), to_iso(start + timedelta(days=1)))).fetchall()
    return {"date": start.date().isoformat(), "events": rows}


@app.get("/api/status")
def status():
    tz = os.environ.get("STORE_TIMEZONE", "America/Sao_Paulo")
    now = datetime.now(timezone.utc)
    start = business_day_start(now, tz, os.environ.get("DAILY_RESET_TIME", "04:00"))
    since = (to_iso(start),)
    with database() as conn:
        events = conn.execute("SELECT * FROM events WHERE timestamp >= %s", since).fetchall()
        adjustments = conn.execute(
            "SELECT * FROM adjustments WHERE timestamp >= %s", since).fetchall()
        agent = conn.execute("SELECT * FROM agent WHERE id=1").fetchone()
    cameras, seen_s, stale, fresh = [], None, True, False
    if agent:
        seen_s = round((now - from_iso(agent["seen"])).total_seconds())
        # A loja envia pelo menos a cada heartbeat_s: passou disso, algo está errado.
        stale = seen_s > agent["heartbeat_s"] + 90
        fresh = not stale
        cameras = json.loads(agent["cameras"])
        if stale:  # informação velha não pode aparecer como "online"
            for camera in cameras:
                camera.update(online=False, fps=0, people=0)
    return {"store_id": agent["store_id"] if agent else "sem dados ainda",
            "debug_stream": False, "refresh_s": 30, "cameras": cameras,
            "summary": summarize(events, adjustments, tz, start),
            # "fresh": o último envio está em dia, e o painel pode seguir contando o tempo.
            "agent": {"seen": agent["seen"] if agent else None, "seen_s": seen_s,
                      "stale": stale, "fresh": fresh}}


@app.get("/api/history")
def days_history(days: int = 30):
    days = min(max(days, 1), 90)
    tz = os.environ.get("STORE_TIMEZONE", "America/Sao_Paulo")
    reset = os.environ.get("DAILY_RESET_TIME", "04:00")
    now = datetime.now(timezone.utc)
    since = business_day_start(now, tz, reset) - timedelta(days=days - 1)
    with database() as conn:
        events = conn.execute("SELECT * FROM events WHERE timestamp >= %s",
                              (to_iso(since),)).fetchall()
        coverage = conn.execute('SELECT start, "end" FROM coverage WHERE "end" >= %s',
                                (to_iso(since),)).fetchall()
        agent = conn.execute("SELECT * FROM agent WHERE id=1").fetchone()
    street = {(c["id"], z["id"]) for c in (json.loads(agent["cameras"]) if agent else [])
              for z in c.get("zones", []) if z.get("street")}
    # Ex.: STORE_HOURS=10:00-22:00
    hours = os.environ.get("STORE_HOURS", "").replace(" ", "")
    hours = tuple(hours.split("-")) if hours else None
    # Com o envio em dia, o que falta depois do último sinal só ainda não chegou.
    limit = now
    if agent and (now - from_iso(agent["seen"])).total_seconds() <= agent["heartbeat_s"] + 90:
        limit = from_iso(agent["seen"])
    days_list = history(events, tz, reset, street, limit, coverage, hours, since)
    return {"days": days_list, "store_hours": "-".join(hours) if hours else None}


class Occupancy(BaseModel):
    value: int = Field(ge=0, le=10000)


@app.post("/api/occupancy")
def occupancy(body: Occupancy, request: Request):
    if request.headers.get("x-store-vision") != "1":
        raise HTTPException(403)
    with database() as conn:
        conn.execute("INSERT INTO adjustments (timestamp, occupancy) VALUES (%s,%s)",
                     (to_iso(datetime.now(timezone.utc)), body.value))
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "dashboard.html")


@app.get("/static/chart.js")
def chart():
    return FileResponse(ROOT / "static" / "chart.umd.min.js", media_type="text/javascript")


@app.get("/healthz")
def healthz():
    return JSONResponse({"ok": True})

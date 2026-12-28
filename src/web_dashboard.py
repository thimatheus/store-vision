"""Painel local: totais do dia, movimento por hora, saúde das câmeras."""
from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .config import AppConfig

log = logging.getLogger(__name__)
STATIC = Path(__file__).resolve().parents[1] / "cloud" / "static"


class Occupancy(BaseModel):
    value: int = Field(ge=0, le=10000)


def bind_host(cfg: AppConfig) -> str:
    """Sem senha, o painel não é exposto na rede."""
    if not cfg.dashboard.password and cfg.dashboard.host not in ("127.0.0.1", "localhost"):
        log.warning("dashboard.password vazio: painel disponível apenas em http://127.0.0.1:%d",
                    cfg.dashboard.port)
        return "127.0.0.1"
    return cfg.dashboard.host


def create_app(cfg: AppConfig, database, processor, sync_worker=None) -> FastAPI:
    app = FastAPI(title="store-vision", docs_url=None, redoc_url=None, openapi_url=None)
    expected = base64.b64encode(
        f"{cfg.dashboard.username}:{cfg.dashboard.password}".encode()).decode()

    @app.middleware("http")
    async def auth(request: Request, call_next):
        if cfg.dashboard.password and request.url.path != "/healthz":
            header = request.headers.get("authorization", "")
            if not secrets.compare_digest(header.encode(), f"Basic {expected}".encode()):
                return Response(status_code=401,
                                headers={"WWW-Authenticate": 'Basic realm="store-vision"'})
        return await call_next(request)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "dashboard.html")

    @app.get("/static/chart.js")
    def chart():
        return FileResponse(STATIC / "chart.umd.min.js", media_type="text/javascript")

    @app.get("/api/status")
    def status():
        summary = database.day_summary(cfg.site.timezone, cfg.site.daily_reset_time)
        sync = {"enabled": cfg.sync.enabled, "pending": database.pending_count()}
        if sync_worker is not None:
            sync.update(last_success=sync_worker.last_success, last_error=sync_worker.last_error)
        return {"store_id": cfg.site.store_id, "debug_stream": cfg.dashboard.debug_stream,
                "summary": summary, "cameras": processor.status(), "sync": sync}

    @app.post("/api/occupancy")
    def occupancy(body: Occupancy, request: Request):
        # Cabeçalho próprio: um site externo não consegue enviá-lo sem CORS.
        if request.headers.get("x-store-vision") != "1":
            raise HTTPException(403)
        database.set_occupancy(body.value)
        return {"ok": True}

    @app.get("/healthz")
    def healthz():
        cameras = processor.status()
        alive = time.monotonic() - processor.heartbeat < 60
        return JSONResponse(
            {"ok": alive, "cameras_online": sum(c["online"] for c in cameras),
             "cameras_total": len(cameras)}, status_code=200 if alive else 503)

    @app.get("/stream/{camera_id}")
    async def stream(camera_id: str, request: Request):
        if not cfg.dashboard.debug_stream or camera_id not in processor.cameras:
            raise HTTPException(404)

        async def frames():
            last = None
            while not processor.stop_event.is_set() and not await request.is_disconnected():
                jpeg = processor.watch(camera_id)
                if jpeg is not None and jpeg is not last:
                    last = jpeg
                    yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                await asyncio.sleep(0.1)

        return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame")

    return app

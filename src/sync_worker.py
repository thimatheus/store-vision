"""Envio ao webhook. Um evento só vira synced=1 depois de HTTP 200.

format=totals: envia o total de clientes de cada hora que mudou. O destino grava
por cima (loja + início), então reenvios não duplicam nada.
format=events: envia os eventos brutos em lote.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from .config import CloudConfig, SyncConfig
from .database import from_iso, to_iso
from .report import build_report, pending_slots

log = logging.getLogger(__name__)


class SyncWorker(threading.Thread):
    def __init__(self, cfg: SyncConfig, store_id: str, database, retention_days: int,
                 transport: httpx.AsyncBaseTransport | None = None,
                 tz: str = "America/Sao_Paulo",
                 offline_cameras: Callable[[], list[str]] = lambda: [],
                 reset_time: str = "04:00", street_zones: set | None = None):
        super().__init__(name="sync", daemon=True)
        self.cfg = cfg
        self.store_id = store_id
        self.db = database
        self.retention_days = retention_days
        self._transport = transport
        self._stop_requested = threading.Event()
        self.last_success: float | None = None
        self.last_error: str | None = None
        self.tz = ZoneInfo(tz)
        self.offline_cameras = offline_cameras
        self.reset_time = reset_time
        self.street_zones = street_zones or set()
        self._last_post = float("-inf")
        self._last_offline: list[str] = []

    def stop(self) -> None:
        self._stop_requested.set()

    def run(self) -> None:
        asyncio.run(self._main())

    def _client(self) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.cfg.token}"} if self.cfg.token else {}
        return httpx.AsyncClient(timeout=self.cfg.timeout_s, headers=headers,
                                 transport=self._transport)

    async def _post(self, client: httpx.AsyncClient, body: dict) -> None:
        response = await client.post(self.cfg.url, json=body)
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        self._last_post = time.monotonic()
        self.last_success, self.last_error = time.time(), None

    async def send_totals(self, client: httpx.AsyncClient,
                          now: datetime | None = None) -> int:
        """Envia as horas alteradas (ou um sinal de vida). Devolve quantos eventos confirmou."""
        now = now or datetime.now(timezone.utc)
        events = self.db.fetch_unsynced(self.cfg.batch_size)
        offline = sorted(self.offline_cameras())
        # Sinal de vida: distingue "ninguém entrou" de "sistema ou câmera parados".
        due = (time.monotonic() - self._last_post >= self.cfg.heartbeat_s
               or offline != self._last_offline)
        if not events and not due:
            return 0
        moments = [from_iso(e["timestamp"]) for e in events] + ([now] if due else [])
        hours = sorted({m.replace(minute=0, second=0, microsecond=0) for m in moments})
        periods = []
        for start in hours:
            end = start + timedelta(hours=1)
            entries, exits = self.db.period_totals(start, end)
            periods.append({"inicio": start.astimezone(self.tz).isoformat(),
                            "fim": end.astimezone(self.tz).isoformat(),
                            "entrantes": entries, "saidas": exits})
        await self._post(client, {
            "store_id": self.store_id, "gerado_em": now.astimezone(self.tz).isoformat(),
            "cameras_offline": offline, "periodos": periods})
        self._last_offline = offline
        self.db.mark_synced(events)
        return len(events)

    async def send_report(self, client: httpx.AsyncClient,
                          now: datetime | None = None) -> int:
        """Envia os relatórios cujo horário chegou. Devolve quantos foram aceitos."""
        now = now or datetime.now(timezone.utc)
        saved = self.db.get_meta("report_sent")
        last = from_iso(saved).astimezone(self.tz) if saved else None
        sent = 0
        for start, slot, final in pending_slots(self.cfg.send_times, self.tz.key,
                                                self.reset_time, last, now):
            await self._post(client, build_report(
                self.db, self.store_id, self.tz.key, start, final, self.street_zones,
                sorted(self.offline_cameras()), now))
            self.db.set_meta("report_sent", to_iso(slot))
            self.db.mark_synced_before(slot)  # libera a limpeza por retention_days
            sent += 1
        return sent

    async def send_batch(self, client: httpx.AsyncClient) -> int:
        """Envia um lote; devolve quantos foram confirmados. Lança exceção se falhar."""
        events = self.db.fetch_unsynced(self.cfg.batch_size)
        if not events:
            return 0
        await self._post(client, {"store_id": self.store_id, "events": events})
        self.db.mark_synced(events)
        return len(events)

    async def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self._stop_requested.is_set() and time.monotonic() < end:
            await asyncio.sleep(min(0.25, seconds))

    async def _main(self) -> None:
        failures = 0
        next_purge = 0.0
        async with self._client() as client:
            # Dá tempo de as câmeras conectarem antes de anunciar alguma como offline.
            await self._sleep(min(self.cfg.interval_s, 15))
            while not self._stop_requested.is_set():
                wait = self.cfg.interval_s
                try:
                    if time.monotonic() >= next_purge:
                        next_purge = time.monotonic() + 3600
                        self.db.purge(self.retention_days)
                    if self.cfg.enabled:
                        send = {"totals": self.send_totals, "events": self.send_batch,
                                "report": self.send_report}[self.cfg.format]
                        sent = await send(client)
                        failures = 0
                        if self.cfg.format != "report" and sent == self.cfg.batch_size:
                            wait = 0.05  # há fila acumulada: esvaziar
                except Exception as exc:
                    failures += 1
                    self.last_error = f"{type(exc).__name__}: {exc}"[:200]
                    wait = min(self.cfg.interval_s * 2 ** min(failures, 6), 300)
                    log.warning("sincronização falhou (%s); nova tentativa em %.0fs",
                                self.last_error, wait)
                await self._sleep(wait)


class CloudWorker(threading.Thread):
    """Sobe os eventos e a saúde das câmeras para o painel na nuvem.

    Envia só quando algo muda (e um sinal de vida a cada heartbeat_s), para caber
    nos limites de um plano de hospedagem pequeno.
    """

    def __init__(self, cfg: CloudConfig, store_id: str, database,
                 camera_status: Callable[[], list[dict]],
                 transport: httpx.BaseTransport | None = None):
        super().__init__(name="cloud", daemon=True)
        self.cfg = cfg
        self.store_id = store_id
        self.db = database
        self.camera_status = camera_status
        self._transport = transport
        self._stop_requested = threading.Event()
        self._last_post = float("-inf")
        self._last_shape: list | None = None

    def stop(self) -> None:
        self._stop_requested.set()

    def client(self) -> httpx.Client:
        return httpx.Client(timeout=self.cfg.timeout_s, transport=self._transport,
                            headers={"Authorization": f"Bearer {self.cfg.token}"})

    def push(self, client: httpx.Client) -> int:
        """Devolve quantos eventos foram confirmados. Lança exceção se falhar."""
        events = self.db.fetch_cloud_unsynced(500)
        cameras = self.camera_status()
        # O que muda o que se vê no painel: câmera caiu/voltou, caixa ocupado/vazio.
        shape = [(c["id"], c["online"], [bool(z["count"]) for z in c["zones"] if not z["street"]]) for c in cameras]
        # "idle" fica de fora de propósito: alternar ritmo não justifica um envio.
        if (not events and shape == self._last_shape
                and time.monotonic() - self._last_post < self.cfg.heartbeat_s):
            return 0
        coverage = self.db.fetch_coverage_unsent()  # vai junto, sem provocar envio
        response = client.post(self.cfg.url.rstrip("/") + "/api/ingest", json={
            "store_id": self.store_id, "heartbeat_s": self.cfg.heartbeat_s,
            "events": events, "cameras": cameras, "coverage": coverage})
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        self.db.mark_synced(events, "cloud_synced")
        self.db.mark_coverage_sent(coverage)
        self._last_post, self._last_shape = time.monotonic(), shape
        return len(events)

    def push_photos(self, client: httpx.Client, limit: int = 10,
                    folder: Path = Path("data/cruzamentos")) -> int:
        """Sobe as fotos de eventos já confirmados; a cópia local só sai depois do HTTP 200."""
        sent = 0
        for path in sorted(folder.glob("*__*.jpg")):
            if sent >= limit:
                break
            event_uuid = path.stem.rsplit("__", 1)[1]
            arrived = self.db.cloud_state(event_uuid)
            if arrived is None and time.time() - path.stat().st_mtime > 3600:
                path.unlink(missing_ok=True)  # o evento nunca foi gravado
            if not arrived:
                continue
            response = client.post(self.cfg.url.rstrip("/") + "/api/photo", json={
                "event_uuid": event_uuid,
                "jpeg": base64.b64encode(path.read_bytes()).decode()})
            if response.status_code != 200:
                raise RuntimeError(f"HTTP {response.status_code}")
            path.unlink(missing_ok=True)
            sent += 1
        return sent

    def run(self) -> None:
        failures = 0
        # Dá tempo de as câmeras conectarem.
        self._stop_requested.wait(min(self.cfg.interval_s, 15))
        with self.client() as client:
            while not self._stop_requested.is_set():
                wait = self.cfg.interval_s
                try:
                    if self.push(client) == 500:
                        wait = 0.1  # histórico acumulado
                    failures = 0
                    if self.cfg.photos:
                        try:  # falha de foto não pode atrasar a contagem
                            self.push_photos(client)
                        except Exception as exc:
                            log.warning("envio de foto falhou (%s: %s)",
                                        type(exc).__name__, str(exc)[:150])
                except Exception as exc:
                    failures += 1
                    wait = min(self.cfg.interval_s * 2 ** min(failures, 6), 300)
                    log.warning("envio à nuvem falhou (%s: %s); nova tentativa em %.0fs",
                                type(exc).__name__, str(exc)[:150], wait)
                self._stop_requested.wait(wait)

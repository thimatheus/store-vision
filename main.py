"""Orquestrador do store-vision."""
from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

# pythonw.exe (inicialização automática no Windows) não tem console.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

ROOT = Path(__file__).resolve().parent
log = logging.getLogger("store-vision")


def setup_logging(level: str) -> None:
    (ROOT / "data" / "logs").mkdir(parents=True, exist_ok=True)
    handlers = [
        logging.StreamHandler(),
        RotatingFileHandler(ROOT / "data" / "logs" / "store-vision.log",
                            maxBytes=5_000_000, backupCount=3, encoding="utf-8"),
    ]
    logging.basicConfig(level=level, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)


def run(config_path: Path) -> int:
    import uvicorn

    from src.camera_stream import RTSPStreamReader
    from src.config import load_config
    from src.database import Database
    from src.system import AlreadyRunning, SingleInstance, apply_resource_limits, keep_awake

    cfg = load_config(config_path)
    os.chdir(ROOT)  # caminhos relativos do config partem da pasta do projeto
    try:
        lock = SingleInstance("data/store-vision.lock")  # noqa: F841 (manter aberto)
    except AlreadyRunning as exc:
        log.error("%s", exc)
        return 3
    stop_flag = Path("data/stop.flag")
    stop_flag.unlink(missing_ok=True)

    cores = apply_resource_limits(cfg.performance.max_cpu_cores, cfg.performance.low_priority)
    if cfg.performance.keep_awake:
        keep_awake()

    cameras = [c for c in cfg.cameras if c.enabled]
    if not cameras:
        log.error("nenhuma câmera com enabled: true")
        return 2
    for cam in cameras:
        if not cam.line and not cam.zones:
            log.warning("câmera '%s' sem calibração: nada será contado nela", cam.id)

    stop = threading.Event()
    signals = [signal.SIGINT, signal.SIGTERM] + ([signal.SIGBREAK] if os.name == "nt" else [])
    for sig in signals:
        signal.signal(sig, lambda *_: stop.set())

    # Importados depois de ajustar os núcleos, para o torch respeitar o limite.
    import cv2

    from src.detector import PersonDetector
    from src.processor import CameraPipeline, Processor
    from src.sync_worker import CloudWorker, SyncWorker
    from src.web_dashboard import bind_host, create_app

    cv2.setNumThreads(1)
    log.info("usando até %d núcleos de CPU", cores)
    database = Database(cfg.storage.database_path)
    detector = PersonDetector(cfg.model, threads=cores)
    readers = {c.id: RTSPStreamReader(c.id, c.source).start() for c in cameras}
    counting = cfg.counting
    if cfg.cloud.enabled and cfg.cloud.photos:  # para enviar, é preciso fotografar
        counting = counting.model_copy(update={"snapshots": True})
    processor = Processor(detector,
                          [CameraPipeline(c, counting, database, cfg.staff) for c in cameras],
                          readers, cfg.dashboard.debug_stream, cfg.motion)
    doors = {c.id for c in cameras if c.line}
    sync = SyncWorker(
        cfg.sync, cfg.site.store_id, database, cfg.storage.retention_days,
        tz=cfg.site.timezone, reset_time=cfg.site.daily_reset_time,
        street_zones={(c.id, z.id) for c in cameras for z in c.zones if z.street},
        offline_cameras=lambda: [s["id"] for s in processor.status()
                                 if s["id"] in doors and not s["online"]])
    threads = [processor, sync]
    cloud = None
    if cfg.cloud.enabled:
        cloud = CloudWorker(cfg.cloud, cfg.site.store_id, database, processor.status)
        threads.append(cloud)
    server = web = None
    if cfg.dashboard.enabled:
        server = uvicorn.Server(uvicorn.Config(
            create_app(cfg, database, processor, sync), host=bind_host(cfg),
            port=cfg.dashboard.port, log_level="warning", log_config=None,
            timeout_graceful_shutdown=3))
        web = threading.Thread(target=server.run, name="web", daemon=True)
        threads.append(web)

    for thread in threads:
        thread.start()
    if web:
        log.info("no ar: painel local em http://127.0.0.1:%d", cfg.dashboard.port)
    if cloud:
        log.info("no ar: enviando para %s", cfg.cloud.url)

    code = 0
    watched = doors or {c.id for c in cameras}  # sem estas imagens, não há contagem
    next_mark = 0.0
    while not stop.wait(1.0):
        if time.monotonic() >= next_mark:
            next_mark = time.monotonic() + 30
            if watched <= {s["id"] for s in processor.status() if s["online"]}:
                database.touch_coverage()
            else:
                next_mark = time.monotonic() + 5
        if stop_flag.exists():
            break
        dead = [t.name for t in threads if not t.is_alive()]
        if dead:  # sair com erro para o supervisor/Docker reiniciar
            log.error("thread parou inesperadamente: %s", ", ".join(dead))
            code = 1
            break

    log.info("encerrando...")
    if server:
        server.should_exit = True
    processor.stop_event.set()
    sync.stop()
    if cloud:
        cloud.stop()
    processor.join(10)  # grava permanências em aberto
    for reader in readers.values():
        reader.stop()
    sync.join(cfg.sync.timeout_s + 2)
    if cloud:
        cloud.join(cfg.cloud.timeout_s + 2)
    if web:
        web.join(5)
    database.close()
    log.info("encerrado")
    return code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()
    setup_logging(args.log_level.upper())
    if not args.config.exists():
        log.error("não encontrei %s (copie config/config.example.yaml)", args.config)
        return 2
    try:
        return run(args.config.resolve())
    except Exception:
        log.exception("falha fatal")
        return 1


if __name__ == "__main__":
    sys.exit(main())

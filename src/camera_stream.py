"""Leitura RTSP sem acúmulo de buffer, com reconexão e watchdog."""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass

# Precisa estar definido antes de o OpenCV abrir o primeiro stream.
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import cv2  # noqa: E402

log = logging.getLogger(__name__)


def mask_url(url: str) -> str:
    return re.sub(r"(://[^:/@]+):[^@]*@", r"\1:***@", url)


def open_capture(url: str):
    params = [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000]
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, params)


@dataclass(frozen=True)
class Frame:
    image: object
    seq: int
    timestamp: float  # time.monotonic()


class RTSPStreamReader:
    """Uma thread lê sem parar e guarda apenas o frame mais recente.

    cap.read() pode travar quando o Wi-Fi cai. Como não é seguro liberar um
    VideoCapture a partir de outra thread, o watchdog abandona a thread presa
    (que libera o próprio capture quando voltar) e inicia outra.
    """

    def __init__(self, camera_id: str, url: str, capture_factory=open_capture,
                 stall_timeout: float = 12.0, backoff_initial: float = 1.0,
                 backoff_max: float = 10.0):
        self.camera_id = camera_id
        self.url = url
        self._factory = capture_factory
        self._stall_timeout = stall_timeout
        self._backoff_initial = backoff_initial
        self._backoff_max = backoff_max
        # Arquivo de vídeo (testes): respeitar o FPS original e repetir.
        self._is_file = "://" not in url
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._frame: Frame | None = None
        self._seq = 0
        self._generation = 0
        self._heartbeat = time.monotonic()
        self._connected = False
        self.reconnects = 0
        self._threads: list[threading.Thread] = []

    def start(self) -> "RTSPStreamReader":
        self._spawn()
        watchdog = threading.Thread(target=self._watchdog, daemon=True,
                                    name=f"watchdog-{self.camera_id}")
        watchdog.start()
        self._threads.append(watchdog)
        return self

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        deadline = time.monotonic() + timeout
        for t in list(self._threads):
            t.join(max(0.0, deadline - time.monotonic()))

    def latest(self) -> Frame | None:
        with self._lock:
            return self._frame

    def status(self) -> dict:
        with self._lock:
            frame = self._frame
            connected = self._connected
        age = time.monotonic() - frame.timestamp if frame else None
        online = connected and age is not None and age < 5.0
        return {"online": online, "last_frame_age_s": None if age is None else round(age, 1),
                "reconnects": self.reconnects}

    def _spawn(self) -> None:
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._heartbeat = time.monotonic()
        t = threading.Thread(target=self._run, args=(generation,), daemon=True,
                             name=f"rtsp-{self.camera_id}-{generation}")
        self._threads = [x for x in self._threads if x.is_alive()] + [t]
        t.start()

    def _current(self, generation: int) -> bool:
        return not self._stop.is_set() and generation == self._generation

    def _beat(self, generation: int, grace: float = 0.0) -> None:
        with self._lock:
            if generation == self._generation:
                self._heartbeat = time.monotonic() + grace

    def _set_connected(self, generation: int, value: bool) -> None:
        with self._lock:
            if generation == self._generation:
                self._connected = value

    def _watchdog(self) -> None:
        while not self._stop.wait(min(1.0, self._stall_timeout / 4)):
            with self._lock:
                stalled = time.monotonic() - self._heartbeat > self._stall_timeout
                if stalled:
                    self._connected = False
            if stalled:
                log.warning("[%s] leitura travada; abrindo nova conexão", self.camera_id)
                self.reconnects += 1
                self._spawn()

    def _run(self, generation: int) -> None:
        backoff = self._backoff_initial
        while self._current(generation):
            cap = None
            got_frame = False
            try:
                self._beat(generation)
                cap = self._factory(self.url)
                if cap.isOpened():
                    delay = 0.0
                    if self._is_file:
                        delay = 1.0 / (cap.get(cv2.CAP_PROP_FPS) or 25.0)
                    next_at = time.monotonic()
                    while self._current(generation):
                        ok, image = cap.read()
                        if not ok or image is None:
                            break
                        self._beat(generation)
                        with self._lock:
                            if generation != self._generation:
                                break
                            self._seq += 1
                            self._frame = Frame(image, self._seq, time.monotonic())
                            self._connected = True
                        if not got_frame:
                            log.info("[%s] conectada: %s", self.camera_id, mask_url(self.url))
                        got_frame = True
                        backoff = self._backoff_initial
                        if delay:
                            next_at += delay
                            self._stop.wait(max(0.0, next_at - time.monotonic()))
            except Exception as exc:  # o leitor nunca pode derrubar o processo
                log.error("[%s] erro no leitor: %s", self.camera_id, mask_url(str(exc)))
            finally:
                if cap is not None:
                    cap.release()

            if not self._current(generation):
                break
            self._set_connected(generation, False)
            if self._is_file and got_frame:
                continue
            self.reconnects += 1
            log.warning("[%s] sem sinal; nova tentativa em %.0fs", self.camera_id, backoff)
            self._beat(generation, grace=backoff)
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self._backoff_max)

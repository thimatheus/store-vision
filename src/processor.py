"""YOLO11n + ByteTrack + LineZone/PolygonZone, com um único thread de inferência."""
from __future__ import annotations

import logging
import threading
import time
import uuid
import warnings
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timezone

import cv2
import numpy as np
import supervision as sv

from .config import (CameraConfig, CountingConfig, LineConfig, MotionConfig, StaffConfig,
                     ZoneConfig)

log = logging.getLogger(__name__)

# O ByteTrack está marcado como obsoleto; a versão do supervision está fixada.
warnings.filterwarnings("ignore", message=".*ByteTrack.*")
warnings.filterwarnings("ignore", message=".*2-dimensional vectors.*")

ANCHORS = {"bottom_center": sv.Position.BOTTOM_CENTER, "center": sv.Position.CENTER}
PHOTO_WIDTH, PHOTO_QUALITY = 384, 45
GAP_RESET_S = 4.0  # sem frames por mais que isso, as trilhas antigas não valem mais


class LineCounter:
    """sv.LineZone com anti-oscilação.

    Só chega ao LineZone a detecção que está fora da faixa morta e do mesmo
    lado há min_frames seguidos. Assim, ficar parado em cima da linha ou um
    frame "piscando" para o outro lado não conta. (O minimum_crossing_threshold
    do próprio LineZone não cobre o segundo caso: conta a volta do piscar.)
    """

    def __init__(self, line: LineConfig, size: tuple[int, int], anchor: str,
                 cfg: CountingConfig):
        width, height = size
        scale = np.array([width, height], dtype=float)
        self.a = np.array(line.start) * scale
        self.b = np.array(line.end) * scale
        inside = np.array(line.inside_point) * scale
        self.anchor = ANCHORS[anchor]
        self.band_px = cfg.dead_band * height
        self.cooldown_s = cfg.cooldown_s
        self.min_frames = cfg.min_frames
        unit = (self.b - self.a) / np.linalg.norm(self.b - self.a)
        self.normal = np.array([-unit[1], unit[0]])
        if np.dot(inside - self.a, self.normal) < 0:
            self.normal = -self.normal  # normal sempre aponta para dentro da loja
        if not self._entry_is_in(self.a, self.b):
            self.a, self.b = self.b, self.a
        self.zone = self._make_zone(self.a, self.b)
        self._side: dict[int, tuple[bool, int]] = {}  # id -> (lado, frames seguidos)
        self._last_count: dict[int, float] = {}
        self._last_seen: dict[int, float] = {}

    def _make_zone(self, a, b):
        return sv.LineZone(start=sv.Point(*a), end=sv.Point(*b),
                           triggering_anchors=[self.anchor])

    def _entry_is_in(self, a, b) -> bool:
        """Descobre a convenção de direção do LineZone com um cruzamento de teste."""
        probe = self._make_zone(a, b)
        middle = (a + b) / 2
        for point, expect in ((middle - self.normal * 20, False), (middle + self.normal * 20, True)):
            x, y = point
            det = sv.Detections(xyxy=np.array([[x - 1, y - 1, x + 1, y]], dtype=float),
                                tracker_id=np.array([1]), class_id=np.array([0]))
            if self.anchor == sv.Position.CENTER:
                det.xyxy = np.array([[x - 1, y - 1, x + 1, y + 1]], dtype=float)
            crossed_in, _ = probe.trigger(det)
            if expect:
                return bool(crossed_in[0])
        return False

    def update(self, detections: sv.Detections, now: float) -> list[tuple[str, int, float]]:
        """Retorna [(direção, track_id, confiança)] dos cruzamentos deste frame."""
        events: list[tuple[str, int, float]] = []
        if len(detections) and detections.tracker_id is not None:
            points = detections.get_anchors_coordinates(self.anchor)
            distance = (points - self.a) @ self.normal
            confirmed = np.zeros(len(detections), dtype=bool)
            for i, tid in enumerate(detections.tracker_id):
                tid = int(tid)
                self._last_seen[tid] = now
                if abs(distance[i]) <= self.band_px:
                    continue
                side = bool(distance[i] > 0)
                previous, streak = self._side.get(tid, (side, 0))
                streak = streak + 1 if previous == side else 1
                self._side[tid] = (side, streak)
                confirmed[i] = streak >= self.min_frames
            visible = detections[confirmed]
            if len(visible):
                crossed_in, crossed_out = self.zone.trigger(visible)
                for i, tid in enumerate(visible.tracker_id):
                    if not (crossed_in[i] or crossed_out[i]):
                        continue
                    tid = int(tid)
                    if now - self._last_count.get(tid, -1e9) < self.cooldown_s:
                        continue
                    self._last_count[tid] = now
                    conf = float(visible.confidence[i]) if visible.confidence is not None else 0.0
                    events.append(("in" if crossed_in[i] else "out", tid, conf))
        self._prune(now)
        return events

    def _prune(self, now: float) -> None:
        # O LineZone guarda histórico por ID para sempre; limpar para rodar 24/7.
        old = {t for t, seen in self._last_seen.items() if now - seen > 60}
        if not old:
            return
        for key in [k for k in self.zone.crossing_state_history if k[0] in old]:
            del self.zone.crossing_state_history[key]
        for tid in old:
            self._last_seen.pop(tid, None)
            self._last_count.pop(tid, None)
            self._side.pop(tid, None)


@dataclass
class _Visit:
    entered: float
    last_inside: float
    confidence: float


class DwellTracker:
    """Ocupação de um polígono e tempo de permanência por pessoa."""

    def __init__(self, zone: ZoneConfig, size: tuple[int, int], anchor: str):
        self.cfg = zone
        self.polygon = (np.array(zone.points) * np.array(size)).astype(np.int32)
        self.zone = sv.PolygonZone(polygon=self.polygon,
                                   triggering_anchors=[ANCHORS[zone.anchor or anchor]])
        self._visits: dict[int, _Visit] = {}
        # Zona de equipe mede o tempo com alguém presente, mesmo que o ID troque.
        self._session: tuple[int, _Visit] | None = None
        self._hits = 0  # quadros com presença na sessão: um só pode ser engano do modelo
        self.count = 0

    def update(self, detections: sv.Detections, now: float,
               raw: sv.Detections | None = None) -> list[tuple[int, float, float]]:
        """Retorna [(track_id, duração_s, confiança)] das visitas encerradas."""
        inside = np.zeros(0, dtype=bool)
        if len(detections) and detections.tracker_id is not None:
            inside = self.zone.trigger(detections)
        self.count = int(inside.sum())
        for i in np.flatnonzero(inside):
            tid = int(detections.tracker_id[i])
            conf = float(detections.confidence[i]) if detections.confidence is not None else 0.0
            visit = self._visits.get(tid)
            if visit is None:
                self._visits[tid] = _Visit(now, now, conf)
            else:
                visit.last_inside = now
                visit.confidence = max(visit.confidence, conf)
        closed = self._close(lambda v: now - v.last_inside > self.cfg.exit_grace_s)
        if not self.cfg.staff:
            return closed
        return self._update_session(detections, inside, detections if raw is None else raw, now)

    def _update_session(self, tracked, inside, raw, now: float) -> list[tuple[int, float, float]]:
        """Presença na zona de equipe, pelas detecções cruas: não exige rastreamento."""
        ended = []
        if self._session and now - self._session[1].last_inside > self.cfg.exit_grace_s:
            ended = self._end_session()
        present = np.zeros(0, dtype=bool)
        if len(raw):
            present = self.zone.trigger(raw)
            if raw.confidence is not None:
                present &= raw.confidence >= self.cfg.presence_confidence
        if present.any():
            conf = float(raw.confidence[present].max()) if raw.confidence is not None else 0.0
            if self._session is None:
                tid = int(tracked.tracker_id[inside][0]) if inside.any() else 0
                self._session, self._hits = (tid, _Visit(now, now, conf)), 0
            self._hits += 1
            visit = self._session[1]
            visit.last_inside = now
            visit.confidence = max(visit.confidence, conf)
        # Dentro da tolerância o caixa continua ocupado, mesmo num quadro sem detecção.
        self.count = max(int(present.sum()), 1) if self.occupied else 0
        return ended

    def flush(self) -> list[tuple[int, float, float]]:
        self.count = 0
        closed = self._close(lambda v: True)
        return self._end_session() if self.cfg.staff else closed

    def _end_session(self) -> list[tuple[int, float, float]]:
        if self._session is None:
            return []
        (tid, visit), self._session = self._session, None
        duration = visit.last_inside - visit.entered
        return [(tid, duration, visit.confidence)] if duration >= self.cfg.min_dwell_s else []

    @property
    def occupied(self) -> bool:
        """Zona de equipe com alguém, já contando a tolerância de saída."""
        return self._session is not None and self._hits >= 2

    @property
    def current_s(self) -> float:
        visit = self._session[1] if self.occupied else None
        return visit.last_inside - visit.entered if visit else 0.0

    def settled(self) -> list[int]:
        """IDs que já ficaram na zona o bastante."""
        return [t for t, v in self._visits.items()
                if v.last_inside - v.entered >= self.cfg.min_dwell_s]

    def _close(self, predicate) -> list[tuple[int, float, float]]:
        done = [t for t, v in self._visits.items() if predicate(v)]
        result = []
        for tid in done:
            visit = self._visits.pop(tid)
            duration = visit.last_inside - visit.entered
            if duration >= self.cfg.min_dwell_s:
                result.append((tid, duration, visit.confidence))
        return result


def torso(image, box):
    """Meio superior da caixa da pessoa; None se for pequeno demais."""
    x1, y1, x2, y2 = box
    w, h = x2 - x1, y2 - y1
    height, width = image.shape[:2]
    left, right = max(0, int(x1 + 0.25 * w)), min(width, int(x2 - 0.25 * w))
    top, bottom = max(0, int(y1 + 0.18 * h)), min(height, int(y1 + 0.55 * h))
    if right - left < 4 or bottom - top < 4:
        return None
    return image[top:bottom, left:right]


def uniform_fraction(image, box, cfg: StaffConfig) -> float | None:
    """Fração do tronco na cor do uniforme."""
    crop = torso(image, box)
    if crop is None:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (cfg.hue_min, cfg.sat_min, cfg.val_min), (cfg.hue_max, 255, 255))
    return float(np.count_nonzero(mask)) / mask.size


class StaffClassifier:
    """Decide por trilha, usando a mediana dos últimos frames (um frame só engana).

    Onde há linha, valem os frames do lado de dentro da loja: do lado de fora o reflexo do
    vidro apaga a cor, e quem entra seria julgado justamente por esses frames.
    """

    def __init__(self, cfg: StaffConfig):
        self.cfg = cfg
        self._scores: dict[int, deque[float]] = {}
        self._inside: dict[int, deque[float]] = {}
        self._seen: dict[int, float] = {}

    def update(self, image, detections: sv.Detections, now: float, inside=None) -> None:
        if not self.cfg.enabled or image is None or detections.tracker_id is None:
            return
        for i, (box, tid) in enumerate(zip(detections.xyxy, detections.tracker_id)):
            score = uniform_fraction(image, box, self.cfg)
            if score is None:
                continue
            self._scores.setdefault(int(tid), deque(maxlen=25)).append(score)
            if inside is not None and inside[i]:
                self._inside.setdefault(int(tid), deque(maxlen=25)).append(score)
            self._seen[int(tid)] = now
        for tid in [t for t, seen in self._seen.items() if now - seen > 60]:
            del self._seen[tid], self._scores[tid]
            self._inside.pop(tid, None)

    def score(self, tid: int) -> float:
        scores = self._inside.get(int(tid)) or self._scores.get(int(tid))
        return float(np.median(scores)) if scores else 0.0

    def is_staff(self, tid: int) -> bool:
        return self.cfg.enabled and self.score(tid) >= self.cfg.min_fraction


class CameraPipeline:
    """Estado de rastreamento e contagem de uma câmera."""

    def __init__(self, cam: CameraConfig, counting: CountingConfig, database,
                 staff: StaffConfig | None = None):
        self.cam = cam
        self.staff_cfg = staff or StaffConfig()
        self.staff = StaffClassifier(self.staff_cfg)
        self.counting = counting
        self.db = database
        self.size: tuple[int, int] | None = None
        self.line: LineCounter | None = None
        self.zones: list[DwellTracker] = []
        self._last_frame_at: float | None = None
        self.tracker = self._new_tracker()
        self.zone_staff: set[int] = set()  # IDs vistos numa zona de equipe
        self._tracker_since = datetime.now(timezone.utc)
        # Saídas aguardando confirmação: {id: (prazo, horário da saída, confiança)}
        self._leaving: dict[int, tuple] = {}  # (prazo, horário, confiança, uuid, foto)

    def is_staff(self, tid: int) -> bool:
        return int(tid) in self.zone_staff or self.staff.is_staff(tid)

    def _new_tracker(self) -> sv.ByteTrack:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return sv.ByteTrack(
                track_activation_threshold=0.3,
                lost_track_buffer=60,          # ~2 s (o ByteTrack normaliza por 30 fps)
                minimum_matching_threshold=0.9,  # permissivo: a 5 fps a pessoa anda mais
                frame_rate=self.cam.target_fps,
            )

    def _reset(self, size: tuple[int, int] | None) -> None:
        self.flush()
        self.tracker = self._new_tracker()
        self.staff = StaffClassifier(self.staff_cfg)  # ids recomeçam com o rastreador
        self.zone_staff = set()
        self._tracker_since = datetime.now(timezone.utc)
        self.size = size
        self.line = None
        self.zones = []
        if size:
            if self.cam.line:
                self.line = LineCounter(self.cam.line, size, self.cam.anchor, self.counting)
            self.zones = [DwellTracker(z, size, self.cam.anchor) for z in self.cam.zones]

    def flush(self) -> None:
        self._confirm_exits()
        for zone in self.zones:
            self._store_dwell(zone, zone.flush())

    def _confirm_exits(self, now: float | None = None) -> None:
        """Grava as saídas com o prazo vencido (todas, se now for None)."""
        for tid, (deadline, when, conf, event_uuid, _) in list(self._leaving.items()):
            if now is None or now >= deadline:
                del self._leaving[tid]
                self._record("out", tid, conf, when, event_uuid)

    def _uniform_note(self, tid: int) -> str:
        """Quanto de cor de uniforme a trilha mostrou: explica o "- funcionário"."""
        if not self.staff_cfg.enabled:
            return ""
        return f" [uniforme {self.staff.score(tid):.0%}]"

    def _snapshot(self, image, tracked: sv.Detections, direction: str, tid: int,
                  event_uuid: str = "") -> Path | None:
        """Foto pequena (~10 KB) da passagem: a linha e quem cruzou."""
        folder = Path("data/cruzamentos")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            limit = time.time() - self.counting.snapshots_days * 86400
            for old in folder.glob("*.jpg"):
                if old.stat().st_mtime < limit:
                    old.unlink()
            frame = image.copy()
            if self.line:
                a, b = self.line.a.astype(int), self.line.b.astype(int)
                cv2.line(frame, tuple(a), tuple(b), (0, 255, 255), 2)
            for box, other in zip(tracked.xyxy, tracked.tracker_id):
                if int(other) == tid:  # quem cruzou fica em vermelho
                    x1, y1, x2, y2 = box.astype(int)
                    cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 0, 255), 3)
            scale = min(1.0, PHOTO_WIDTH / frame.shape[1])
            frame = cv2.resize(frame, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
            kind = "entrada" if direction == "in" else "saida"
            who = "funcionario" if self.is_staff(tid) else "cliente"
            path = folder / (f"{datetime.now():%d_%H-%M-%S}_{self.cam.id}_{kind}_id{tid}_{who}"
                             + (f"__{event_uuid}" if event_uuid else "") + ".jpg")
            cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, PHOTO_QUALITY])
            return path
        except Exception:  # diagnóstico nunca pode parar a contagem
            log.exception("[%s] não consegui salvar a foto da passagem", self.cam.id)
            return None

    def _record(self, direction: str, tid: int, conf: float, when: datetime | None = None,
                event_uuid: str | None = None) -> None:
        staff = self.is_staff(tid)
        self.db.insert_event(self.cam.id, direction, tid, conf, when=when, is_staff=staff,
                             event_uuid=event_uuid)
        log.info("[%s] %s (id %d)%s%s", self.cam.id,
                 "ENTRADA" if direction == "in" else "SAÍDA", tid,
                 " - funcionário" if staff else "", self._uniform_note(tid))

    def _cross(self, direction: str, tid: int, conf: float, now: float,
               event_uuid: str | None = None, photo: Path | None = None) -> None:
        if direction == "out" and self.counting.return_s and not self.is_staff(tid):
            self._leaving[tid] = (now + self.counting.return_s, datetime.now(timezone.utc), conf,
                                  event_uuid, photo)
        elif direction == "in" and tid in self._leaving:
            # Não saiu de fato: as duas fotos não correspondem a registro nenhum.
            for unused in (self._leaving.pop(tid)[4], photo):
                if unused:
                    unused.unlink(missing_ok=True)
            log.info("[%s] id %d voltou logo: não conta saída nem nova entrada", self.cam.id, tid)
        else:
            self._record(direction, tid, conf, event_uuid=event_uuid)

    def _store_dwell(self, zone: DwellTracker, visits) -> None:
        for tid, duration, conf in visits:
            self.db.insert_event(self.cam.id, "zone_dwell", tid, conf,
                                 zone_id=zone.cfg.id, duration_s=duration,
                                 is_staff=zone.cfg.staff or self.is_staff(tid))

    def process(self, detections: sv.Detections, size: tuple[int, int], now: float,
                image=None) -> sv.Detections:
        gap = self._last_frame_at is not None and now - self._last_frame_at > GAP_RESET_S
        if size != self.size or gap:
            self._reset(size)
        self._last_frame_at = now
        tracked = self.tracker.update_with_detections(detections)
        inside = None
        if self.line and len(tracked):
            points = tracked.get_anchors_coordinates(self.line.anchor)
            inside = (points - self.line.a) @ self.line.normal > 0
        self.staff.update(image, tracked, now, inside)
        # Zonas antes da linha: quem está na zona de equipe já cruza como funcionário.
        for zone in self.zones:
            occupied, lasted = zone.occupied, zone.current_s
            self._store_dwell(zone, zone.update(tracked, now, detections))
            if zone.cfg.staff and zone.occupied != occupied:
                if zone.occupied:
                    log.info("[%s] %s: alguém no caixa", self.cam.id, zone.cfg.id)
                else:
                    log.info("[%s] %s: caixa vazio (ficou %d min %02d s)",
                             self.cam.id, zone.cfg.id, *divmod(int(lasted), 60))
            if zone.cfg.staff:
                for tid in set(zone.settled()) - self.zone_staff:
                    self.zone_staff.add(tid)
                    self.db.mark_staff(self.cam.id, tid, self._tracker_since)
        if self.line:
            for direction, tid, conf in self.line.update(tracked, now):
                event_uuid, photo = str(uuid.uuid4()), None
                if self.counting.snapshots and image is not None:
                    photo = self._snapshot(image, tracked, direction, tid, event_uuid)
                self._cross(direction, tid, conf, now, event_uuid, photo)
        self._confirm_exits(now)
        return tracked

    def annotate(self, image, tracked: sv.Detections):
        frame = image.copy()
        if self.line:
            a, b = self.line.a.astype(int), self.line.b.astype(int)
            cv2.line(frame, tuple(a), tuple(b), (0, 255, 255), 2)
            middle = (self.line.a + self.line.b) / 2
            tip = (middle + self.line.normal * 40).astype(int)
            cv2.arrowedLine(frame, tuple(middle.astype(int)), tuple(tip), (0, 255, 0), 2)
            cv2.putText(frame, "ENTRADA", tuple(tip), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
        for zone in self.zones:
            cv2.polylines(frame, [zone.polygon], True, (255, 160, 0), 2)
            cv2.putText(frame, f"{zone.cfg.id}: {zone.count}", tuple(zone.polygon[0]),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 160, 0), 2)
        for i, box in enumerate(tracked.xyxy):
            x1, y1, x2, y2 = box.astype(int)
            cv2.rectangle(frame, (x1, y1), (x2, y2), (0, 200, 0), 2)
            if tracked.tracker_id is not None:
                label = f"#{tracked.tracker_id[i]}"
                tid = tracked.tracker_id[i]
                if self.staff_cfg.enabled:  # ajuda a calibrar a cor do uniforme
                    label += f" {self.staff.score(tid):.0%}"
                label += " equipe" if self.is_staff(tid) else ""
                cv2.putText(frame, label, (x1, max(12, y1 - 4)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 200, 0), 1)
        return frame


class MotionGate:
    """Compara uma miniatura em cinza com um fundo que se atualiza aos poucos."""

    def __init__(self, min_area: float, boxes: list[tuple] | None = None):
        self.min_area = min_area
        self._background = None
        self._mask = None
        if boxes:
            self._mask = np.zeros((90, 160), bool)
            for x0, y0, x1, y1 in boxes:
                self._mask[max(0, int(y0 * 90)):int(np.ceil(y1 * 90)),
                           max(0, int(x0 * 160)):int(np.ceil(x1 * 160))] = True

    @staticmethod
    def boxes_for(cam, margin: float) -> list[tuple]:
        """Retângulos (frações da imagem) em volta da linha e de cada zona."""
        shapes = [z.points for z in cam.zones]
        if cam.line:
            shapes.append([cam.line.start, cam.line.end])
        boxes = []
        for points in shapes:
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            boxes.append((min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin))
        return boxes

    def moving(self, image) -> bool:
        small = cv2.resize(image, (160, 90), interpolation=cv2.INTER_AREA)
        gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)
        if self._background is None:
            self._background = gray.astype(np.float32)
            return True
        changed = cv2.absdiff(gray, cv2.convertScaleAbs(self._background)) > 18
        cv2.accumulateWeighted(gray, self._background, 0.2)
        if self._mask is not None:
            changed = changed & self._mask
        # Fração da imagem inteira: a sensibilidade não depende do tamanho da região.
        return float(np.count_nonzero(changed)) / changed.size >= self.min_area


class _CameraState:
    def __init__(self, reader, pipeline: CameraPipeline):
        self.reader = reader
        self.pipeline = pipeline
        self.last_run = 0.0    # última análise pelo modelo
        self.last_check = 0.0  # último frame examinado
        self.gate: MotionGate | None = None
        self.active_until = 0.0
        self.last_seq = 0
        self.runs: deque[float] = deque(maxlen=200)
        self.inference_ms: float | None = None
        self.people = 0
        self.jpeg: bytes | None = None
        self.viewer_until = 0.0


class Processor(threading.Thread):
    """Divide um único modelo entre as câmeras, respeitando target_fps e prioridade."""

    def __init__(self, detector, pipelines, readers, debug_stream: bool = False,
                 motion: MotionConfig | None = None):
        super().__init__(name="processor", daemon=True)
        self.detector = detector
        self.debug_stream = debug_stream
        self.cameras = {p.cam.id: _CameraState(readers[p.cam.id], p) for p in pipelines}
        self.motion = motion if motion and motion.enabled else None
        if self.motion:
            for state in self.cameras.values():
                cam = state.pipeline.cam
                state.gate = MotionGate(
                    self.motion.min_area,
                    MotionGate.boxes_for(cam, self.motion.margin) if self.motion.near_only else None)
        self.stop_event = threading.Event()
        self.heartbeat = time.monotonic()

    def run(self) -> None:
        while not self.stop_event.is_set():
            self.heartbeat = time.monotonic()
            try:
                if not self.step():
                    self.stop_event.wait(0.005)
            except Exception:
                log.exception("erro no processamento; continuando")
                self.stop_event.wait(1.0)
        for state in self.cameras.values():
            state.pipeline.flush()

    def _next_camera(self, now: float):
        best, best_score, best_frame = None, 0.0, None
        for state in self.cameras.values():
            cam = state.pipeline.cam
            lateness = (now - state.last_check) * cam.target_fps
            if lateness < 0.97:
                continue
            frame = state.reader.latest()
            if frame is None or frame.seq == state.last_seq or now - frame.timestamp > 2.0:
                continue
            # Prioridade pesa, mas o atraso acumulado impede que alguma fique sem vez.
            score = cam.priority * min(lateness, 50.0)
            if score > best_score:
                best, best_score, best_frame = state, score, frame
        return best, best_frame

    def step(self) -> bool:
        now = time.monotonic()
        state, frame = self._next_camera(now)
        if state is None:
            return False
        state.last_check, state.last_seq = now, frame.seq
        if self.motion:
            # O teste de movimento é barato e roda no ritmo cheio: quem chega é visto já.
            if state.gate.moving(frame.image):
                state.active_until = now + self.motion.hold_s
            if now >= state.active_until and now - state.last_run < 1 / self.motion.idle_fps:
                return True
        state.last_run = now
        detections = self.detector.detect(frame.image)
        elapsed = (time.monotonic() - now) * 1000
        state.inference_ms = elapsed if state.inference_ms is None \
            else 0.9 * state.inference_ms + 0.1 * elapsed
        height, width = frame.image.shape[:2]
        tracked = state.pipeline.process(detections, (width, height), frame.timestamp,
                                         frame.image)
        state.people = len(tracked)
        state.runs.append(time.monotonic())
        # Desenhar e comprimir só enquanto alguém está olhando.
        if self.debug_stream and time.monotonic() < state.viewer_until:
            ok, buf = cv2.imencode(".jpg", state.pipeline.annotate(frame.image, tracked),
                                   [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                state.jpeg = buf.tobytes()
        return True

    def watch(self, camera_id: str) -> bytes | None:
        state = self.cameras[camera_id]
        state.viewer_until = time.monotonic() + 3.0
        return state.jpeg

    def status(self) -> list[dict]:
        result = []
        for cam_id, state in self.cameras.items():
            now = time.monotonic()
            runs = [r for r in list(state.runs) if now - r < 5]
            fps = 0.0
            if len(runs) > 1:
                fps = (len(runs) - 1) / (runs[-1] - runs[0])
            cam = state.pipeline.cam
            online = state.reader.status()["online"]
            result.append({
                "id": cam_id, "name": cam.name or cam_id, **state.reader.status(),
                "fps": round(fps, 1), "target_fps": cam.target_fps,
                "inference_ms": None if state.inference_ms is None else round(state.inference_ms),
                "people": state.people if online else 0,
                "idle": bool(self.motion) and online and now >= state.active_until,
                "calibrated": bool(cam.line or cam.zones),
                "zones": [{"id": z.cfg.id, "name": z.cfg.name or z.cfg.id,
                           "staff": z.cfg.staff, "street": z.cfg.street,
                           "current_s": round(z.current_s) if online else 0,
                           "count": z.count if online else 0} for z in state.pipeline.zones],
            })
        return result

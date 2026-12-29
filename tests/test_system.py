import asyncio
import json
import shutil
import time
from cloud.summary import to_iso
from zoneinfo import ZoneInfo
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import cv2
import numpy as np
import pytest
import supervision as sv

from src.camera_stream import RTSPStreamReader, mask_url
from src.config import (CameraConfig, CloudConfig, CountingConfig, LineConfig, StaffConfig, SyncConfig,
                        ZoneConfig, load_config, save_geometry)
from src.database import Database
from src.processor import StaffClassifier, CameraPipeline, DwellTracker, LineCounter
from src.sync_worker import CloudWorker, SyncWorker

ROOT = Path(__file__).resolve().parents[1]
SIZE = (640, 360)


def person(x, y, tid=1):
    return sv.Detections(xyxy=np.array([[x - 20, y - 100, x + 20, y]], dtype=float),
                         confidence=np.array([0.9]), class_id=np.array([0]),
                         tracker_id=np.array([tid]))


def counter(start=(0.0, 0.5), end=(1.0, 0.5), inside=(0.5, 0.9), **kw):
    return LineCounter(LineConfig(start=start, end=end, inside_point=inside), SIZE,
                       "bottom_center", CountingConfig(**kw))


def walk(c, ys, x=320, tid=1, t0=0.0):
    events = []
    for i, y in enumerate(ys):
        events += c.update(person(x, y, tid), t0 + i * 0.2)
    return [e[0] for e in events]


@pytest.mark.parametrize("start,end", [((0, 0.5), (1, 0.5)), ((1, 0.5), (0, 0.5))])
def test_direction_does_not_depend_on_click_order(start, end):
    assert walk(counter(start, end), [130, 150, 170, 210, 230, 250]) == ["in"]
    assert walk(counter(start, end), [250, 230, 210, 150, 130, 110]) == ["out"]


def test_inside_on_the_other_side_inverts():
    assert walk(counter(inside=(0.5, 0.1)), [130, 150, 170, 210, 230, 250]) == ["out"]


def test_vertical_line():
    c = counter(start=(0.5, 0), end=(0.5, 1), inside=(0.9, 0.5))
    events = []
    for i, x in enumerate([200, 250, 290, 350, 390, 430]):
        events += c.update(person(x, 200), i * 0.2)
    assert [e[0] for e in events] == ["in"]


def test_loitering_on_the_line_counts_nothing():
    assert walk(counter(), [150, 160, 176, 184, 177, 183, 178, 182, 179] * 3) == []


def test_single_frame_jitter_is_ignored():
    assert walk(counter(), [150, 150, 200, 150, 150, 200, 150, 150]) == []


def test_cooldown_blocks_quick_return():
    path = [150, 150, 150, 220, 220, 220, 150, 150, 150]
    assert walk(counter(cooldown_s=10), path) == ["in"]
    assert walk(counter(cooldown_s=0), path) == ["in", "out"]


def test_crossing_outside_the_segment_is_ignored():
    c = counter(start=(0.4, 0.5), end=(0.6, 0.5))
    assert walk(c, [130, 150, 210, 230, 250], x=60) == []


def test_dwell_tolerates_short_gap_and_drops_passersby():
    zone = DwellTracker(ZoneConfig(id="q", points=[(0, 0), (1, 0), (1, 1), (0, 1)],
                                   min_dwell_s=3, exit_grace_s=2), SIZE, "bottom_center")
    done = []
    for t in (0, 1, 2):
        done += zone.update(person(320, 200), t)
    done += zone.update(sv.Detections.empty(), 3)
    done += zone.update(person(320, 200), 3.5)
    done += zone.update(person(100, 200, tid=2), 3.6)
    assert done == [] and zone.count == 1
    done += zone.update(sv.Detections.empty(), 10)
    assert [(t, d) for t, d, _ in done] == [(1, 3.5)]


def test_occupancy_never_negative_and_manual_adjust(tmp_path):
    db = Database(tmp_path / "s.db")
    now = datetime(2026, 5, 10, 18, 0, tzinfo=timezone.utc)
    for minutes, kind in [(50, "out"), (40, "in"), (30, "in"), (10, "in")]:
        db.insert_event("porta", kind, 1, 0.9, when=now - timedelta(minutes=minutes))
    db.set_occupancy(7, when=now - timedelta(minutes=20))
    db.insert_event("porta", "in", 1, 0.9, when=now - timedelta(days=2))
    s = db.day_summary("America/Sao_Paulo", "04:00", now=now)
    assert (s["entries"], s["exits"], s["occupancy"]) == (3, 1, 8)
    assert s["hourly"][10] == {"hour": 14, "in": 3, "out": 1}


def test_purge_keeps_unsynced(tmp_path):
    db = Database(tmp_path / "s.db")
    old = datetime.now(timezone.utc) - timedelta(days=100)
    a = db.insert_event("c", "in", 1, 0.5, when=old)
    db.insert_event("c", "in", 2, 0.5, when=old)
    db.mark_synced([{"event_uuid": a, "is_staff": 0}])
    assert db.purge(90) == 1 and db.pending_count() == 1


def test_sync_marks_only_after_200(tmp_path):
    db = Database(tmp_path / "s.db")
    for i in range(5):
        db.insert_event("c", "in", i, 0.5)
    received, status = [], [500, 201, 200, 200, 200]

    def handler(request):
        assert request.headers["authorization"] == "Bearer t"
        code = status.pop(0)
        if code == 200:
            received.extend(json.loads(request.content)["events"])
        return httpx.Response(code)

    worker = SyncWorker(SyncConfig(enabled=True, url="http://x/e", token="t", batch_size=2, format="events"),
                        "loja", db, 90, transport=httpx.MockTransport(handler))

    async def go():
        async with worker._client() as client:
            for _ in range(2):
                with pytest.raises(RuntimeError):
                    await worker.send_batch(client)
            assert db.pending_count() == 5
            while await worker.send_batch(client):
                pass

    asyncio.run(go())
    assert db.pending_count() == 0 and [e["track_id"] for e in received] == [0, 1, 2, 3, 4]


def test_save_geometry_keeps_comments_and_validates(tmp_path):
    path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", path)
    line = {"start": [0.1, 0.5], "end": [0.9, 0.5], "inside_point": [0.5, 0.8]}
    save_geometry(path, "porta", line=line)
    save_geometry(path, "caixa", zone={"id": "fila", "points": [[0, 0], [1, 0], [1, 1]]})
    save_geometry(path, "caixa", zone={"id": "vitrine", "points": [[0, 0], [1, 0], [1, 1]]})
    cfg = load_config(path)
    assert cfg.cameras[0].line.inside_point == (0.5, 0.8)
    assert [z.id for z in cfg.cameras[1].zones] == ["fila", "vitrine"]
    text = path.read_text(encoding="utf-8")
    assert "# reserve este IP no roteador" in text and "${STORE_VISION_API_TOKEN}" in text
    before = text
    with pytest.raises(Exception):
        save_geometry(path, "porta", line={**line, "inside_point": [0.5, 0.5]})
    assert path.read_text(encoding="utf-8") == before


def test_password_is_escaped_and_masked():
    url = CameraConfig(id="a", ip="10.0.0.1", password="p@ss:#1/x").source
    assert url.startswith("rtsp://admin:p%40ss%3A%231%2Fx@10.0.0.1:554/")
    assert url.endswith("channel=1&subtype=1") and "p%40" not in mask_url(url)


class FakeCapture:
    opened = 0

    def __init__(self, url):
        FakeCapture.opened += 1
        self.n, self.index = 0, FakeCapture.opened

    def isOpened(self):
        return True

    def read(self):
        time.sleep(0.02)
        self.n += 1
        if self.index == 1 and self.n > 3:
            return False, None          # queda de sinal
        if self.index == 2 and self.n > 3:
            time.sleep(2)               # read() travado
            return False, None
        return True, np.zeros((2, 2, 3))

    def release(self):
        pass


def test_reader_reconnects_after_failure_and_stall():
    FakeCapture.opened = 0
    reader = RTSPStreamReader("t", "rtsp://x", FakeCapture, stall_timeout=0.5,
                              backoff_initial=0.05).start()
    time.sleep(1.6)
    status = reader.status()
    reader.stop()
    assert FakeCapture.opened >= 3 and status["online"] and status["reconnects"] >= 2


def test_pipeline_end_to_end_with_tracker(tmp_path):
    db = Database(tmp_path / "s.db")
    cam = CameraConfig(id="porta", url="x://y", line=LineConfig(
        start=(0, 0.6), end=(1, 0.6), inside_point=(0.5, 0.9)))
    pipe = CameraPipeline(cam, CountingConfig(), db)
    for i, y in enumerate(range(150, 331, 12)):
        det = person(320, y)
        det.tracker_id = None
        pipe.process(det, SIZE, i * 0.2)
    assert [e["evento"] for e in db.fetch_unsynced(10)] == ["in"]


def test_calibration_window_saves_line_and_zone(tmp_path, monkeypatch):
    """Cliques e teclas simulados na janela do calibrate.py."""
    import cv2
    from tools import calibrate

    path = tmp_path / "config.yaml"
    shutil.copy(ROOT / "config" / "config.example.yaml", path)
    mouse = {}
    click = lambda x, y: lambda: mouse["cb"](cv2.EVENT_LBUTTONDOWN, x, y, 0, None)
    # A imagem 640x360 é exibida em 1280x720.
    script = [click(128, 432), click(1152, 432), click(640, 648), "s",
              "z", click(256, 144), click(1024, 144), click(640, 700), "s", "q"]

    def wait_key(_):
        while script:
            step = script.pop(0)
            if isinstance(step, str):
                return ord(step)
            step()
        return ord("q")

    monkeypatch.setattr(cv2, "namedWindow", lambda *a: None)
    monkeypatch.setattr(cv2, "setMouseCallback", lambda _, cb: mouse.update(cb=cb))
    monkeypatch.setattr(cv2, "imshow", lambda *a: None)
    monkeypatch.setattr(cv2, "waitKey", wait_key)
    monkeypatch.setattr(cv2, "getWindowProperty", lambda *a: 1)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _: "fila do caixa")

    calibrate.run_window(np.zeros((360, 640, 3), np.uint8), path, "porta")
    cam = load_config(path).cameras[0]
    assert cam.line.start == (0.1, 0.6) and cam.line.inside_point == (0.5, 0.9)
    assert cam.zones[0].id == "fila-do-caixa" and len(cam.zones[0].points) == 3


def bgr(h, s, v):
    import cv2
    return cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0, 0]


@pytest.mark.parametrize("color,staff", [
    (bgr(140, 180, 150), True),    # roxo
    (bgr(135, 70, 200), True),     # lilás
    (bgr(110, 180, 150), False),   # azul
    (bgr(170, 180, 180), False),   # rosa/vermelho
    (bgr(0, 0, 90), False),        # cinza
])
def test_uniform_color_marks_staff_and_excludes_from_totals(tmp_path, color, staff):
    db = Database(tmp_path / "s.db")
    cam = CameraConfig(id="porta", url="x://y", line=LineConfig(
        start=(0, 0.6), end=(1, 0.6), inside_point=(0.5, 0.9)))
    pipe = CameraPipeline(cam, CountingConfig(), db, StaffConfig(enabled=True))
    for i, y in enumerate(range(150, 331, 12)):
        image = np.full((360, 640, 3), 170, np.uint8)
        image[y - 100:y, 300:340] = color
        image[y - 75:y - 65, 305:335] = 255     # escrita branca na frente
        det = person(320, y)
        det.tracker_id = None
        pipe.process(det, SIZE, i * 0.2, image)
    assert db.fetch_unsynced(9)[0]["is_staff"] == int(staff)
    summary = db.day_summary("America/Sao_Paulo", "04:00")
    assert (summary["entries"], summary["staff_entries"]) == ((0, 1) if staff else (1, 0))


def test_webhook_totals_are_idempotent_and_survive_failures(tmp_path):
    db = Database(tmp_path / "s.db")
    at = lambda h, m: datetime(2026, 5, 10, h, m, tzinfo=timezone.utc)
    for when, kind, is_staff in [(at(17, 5), "in", False), (at(17, 50), "in", False),
                                 (at(17, 55), "in", True), (at(18, 1), "out", False)]:
        db.insert_event("porta", kind, 1, 0.9, when=when, is_staff=is_staff)
    bodies, status = [], [503]
    offline = []

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(status.pop(0) if status else 200)

    worker = SyncWorker(SyncConfig(enabled=True, url="http://x/w"), "loja", db, 90,
                        transport=httpx.MockTransport(handler), offline_cameras=lambda: offline)

    async def go():
        async with worker._client() as client:
            with pytest.raises(RuntimeError):
                await worker.send_totals(client, at(18, 2))
            assert db.pending_count() == 4
            assert await worker.send_totals(client, at(18, 2)) == 4
            assert await worker.send_totals(client, at(18, 3)) == 0   # nada novo
            assert len(bodies) == 2
            db.insert_event("porta", "in", 2, 0.9, when=at(17, 59))
            await worker.send_totals(client, at(18, 4))
            offline.append("porta")
            await worker.send_totals(client, at(18, 5))             # câmera caiu: avisa

    asyncio.run(go())
    assert [(p["inicio"], p["entrantes"], p["saidas"]) for p in bodies[1]["periodos"]] == [
        ("2026-05-10T14:00:00-03:00", 2, 0), ("2026-05-10T15:00:00-03:00", 0, 1)]
    assert [p["entrantes"] for p in bodies[2]["periodos"]] == [3]      # total, não incremento
    assert bodies[3]["cameras_offline"] == ["porta"]


def test_default_counts_a_quick_return():
    c = counter()
    assert walk(c, [250, 250, 250, 120, 120, 120, 250, 250, 250]) == ["out", "in"]


def test_staff_zone_measures_presence_and_reclassifies_track(tmp_path):
    db = Database(tmp_path / "s.db")
    cam = CameraConfig(id="porta", url="x://y",
                       line=LineConfig(start=(0, 0.6), end=(1, 0.6), inside_point=(0.5, 0.9)),
                       zones=[ZoneConfig(id="caixa", staff=True, anchor="center", min_dwell_s=5,
                                         exit_grace_s=10,
                                         points=[(0, 0.6), (1, 0.6), (1, 1), (0, 1)])])
    pipe = CameraPipeline(cam, CountingConfig(), db)
    path = list(range(150, 331, 12)) + [350] * 60          # entra e fica atrás do balcão
    t = 0.0
    for y in path:
        det = person(320, y)
        det.tracker_id = None
        pipe.process(det, SIZE, t)
        t += 0.2
    zone = pipe.zones[0]
    assert zone.current_s > 5 and pipe.is_staff(1)
    summary = db.day_summary("America/Sao_Paulo", "04:00")
    assert (summary["entries"], summary["staff_entries"]) == (0, 1)   # corrigido depois
    for _ in range(70):
        pipe.process(sv.Detections.empty(), SIZE, t)
        t += 0.2
    period = db.day_summary("America/Sao_Paulo", "04:00")["staff_dwell"][0]
    assert period["periods"] == 1 and period["total_s"] >= 10


def test_mark_staff_resends_totals(tmp_path):
    db = Database(tmp_path / "s.db")
    before = datetime.now(timezone.utc) - timedelta(minutes=1)
    uid = db.insert_event("porta", "in", 3, 0.9)
    db.mark_synced([{"event_uuid": uid, "is_staff": 0}])
    assert db.mark_staff("porta", 3, before) == 1 and db.pending_count() == 1


def test_cloud_push_sends_changes_and_resends_reclassified(tmp_path):
    db = Database(tmp_path / "s.db")
    db.insert_event("porta", "in", 1, 0.9)
    cameras = [{"id": "porta", "online": True, "zones": []}]
    bodies, status = [], [500]

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(status.pop(0) if status else 200)

    worker = CloudWorker(CloudConfig(enabled=True, url="https://x.app/", token="t"), "loja", db,
                         lambda: cameras, transport=httpx.MockTransport(handler))
    with worker.client() as client:
        with pytest.raises(RuntimeError):
            worker.push(client)
        assert worker.push(client) == 1
        assert worker.push(client) == 0 and len(bodies) == 2      # nada mudou
        db.mark_staff("porta", 1, datetime.now(timezone.utc) - timedelta(minutes=1))
        assert worker.push(client) == 1 and bodies[-1]["events"][0]["is_staff"] == 1
        cameras[0]["online"] = False
        worker.push(client)
        assert bodies[-1]["cameras"][0]["online"] is False and len(bodies) == 4
    assert db.pending_count() == 1                                 # webhook é independente


def test_motion_gate_saves_inference_only_while_still(tmp_path):
    from src.config import MotionConfig
    from src.camera_stream import Frame
    from src.processor import Processor

    class Reader:
        def __init__(self):
            self.seq, self.moving = 0, False

        def latest(self):
            self.seq += 1
            image = np.full((360, 640, 3), 120, np.uint8)
            if self.moving:
                x = (self.seq * 40) % 560
                image[100:300, x:x + 80] = 250
            return Frame(image, self.seq, time.monotonic())

        def status(self):
            return {"online": True, "last_frame_age_s": 0.0, "reconnects": 0}

    class Detector:
        calls = 0

        def detect(self, image):
            Detector.calls += 1
            return sv.Detections.empty()

    reader = Reader()
    cam = CameraConfig(id="porta", url="x://y", target_fps=20)
    processor = Processor(Detector(), [CameraPipeline(cam, CountingConfig(), Database(tmp_path / "s.db"))],
                          {"porta": reader}, motion=MotionConfig(idle_fps=2, hold_s=0.5))

    def run(seconds):
        before, end = Detector.calls, time.monotonic() + seconds
        while time.monotonic() < end:
            if not processor.step():
                time.sleep(0.002)
        return Detector.calls - before

    run(1.0)                                    # assenta o fundo
    assert run(2.0) <= 6 and processor.status()[0]["idle"]
    reader.moving = True
    assert run(1.0) >= 14 and not processor.status()[0]["idle"]


def test_motion_outside_line_and_zones_is_ignored():
    from src.processor import MotionGate

    cam = CameraConfig(id="porta", url="x://y",
                       line={"start": [0.3, 0.4], "end": [0.5, 0.5], "inside_point": [0.35, 0.7]})
    gate = MotionGate(0.004, MotionGate.boxes_for(cam, 0.08))
    still = np.full((360, 640, 3), 120, np.uint8)
    gate.moving(still)
    corridor, door = still.copy(), still.copy()
    corridor[10:90, 450:600] = 250      # longe da linha
    door[120:220, 220:300] = 250        # em cima dela
    assert not gate.moving(corridor)
    assert gate.moving(door)


def test_summary_reports_gaps_and_best_and_worst_hours():
    from cloud.summary import summarize

    start = datetime(2026, 1, 5, 4, 0, tzinfo=ZoneInfo("America/Sao_Paulo"))
    at = lambda h, m: start.replace(hour=h, minute=m)
    event = lambda t, staff=0: {"timestamp": to_iso(t), "evento": "in", "is_staff": staff,
                                "camera_id": "c", "zone_id": None, "duration_s": None}
    times = [at(9, 0), at(9, 10), at(9, 20), at(10, 30), at(11, 5), at(11, 50)]
    data = summarize([event(t) for t in times] + [event(at(12, 0), staff=1)], [],
                     "America/Sao_Paulo", start, now=at(12, 20))
    assert data["since_last_entry_s"] == 30 * 60  # funcionário não zera o contador
    assert data["longest_gap"] == {"seconds": 70 * 60, "from": "09:20", "to": "10:30"}
    assert data["busiest"] == {"count": 3, "hours": [9]}
    assert data["quietest"] == {"count": 1, "hours": [10]}
    assert summarize([], [], "America/Sao_Paulo", start, now=at(12, 0))["busiest"] is None


def test_average_visit_pairs_entries_with_exits():
    from cloud.summary import average_visit

    at = lambda minute: datetime(2026, 1, 5, 9) + timedelta(minutes=minute)
    crossings = [("out", at(0)), ("in", at(1)), ("in", at(3)), ("out", at(11)), ("out", at(19))]
    assert average_visit(crossings) == {"avg_s": 13 * 60, "visits": 2}
    assert average_visit([("in", at(0)), ("out", at(300))]) is None  # saída perdida
    assert average_visit([]) is None


def test_street_zone_is_saved_by_the_calibration(tmp_path):
    from src.config import load_config, save_geometry

    path = tmp_path / "c.yaml"
    path.write_text('cameras:\n  - {id: entrada, url: "x://y"}\n', encoding="utf-8")
    save_geometry(path, "entrada", zone={"id": "corredor", "street": True,
                                         "points": [[0.1, 0.1], [0.5, 0.1], [0.5, 0.3]]})
    zone = load_config(path).cameras[0].zones[0]
    assert zone.street and not zone.staff and zone.min_dwell_s == 1


def test_register_presence_does_not_need_tracking_and_survives_missed_frames():
    from src.config import ZoneConfig
    from src.processor import DwellTracker

    zone = ZoneConfig(id="caixa", staff=True, anchor="center", exit_grace_s=10,
                      points=[[0, 0], [1, 0], [1, 1], [0, 1]])
    tracker = DwellTracker(zone, (640, 360), "center")
    nothing = sv.Detections.empty()
    faint = sv.Detections(xyxy=np.array([[100., 100, 160, 200]]), confidence=np.array([0.25]),
                          class_id=np.array([0]))
    tracker.update(nothing, 0.0, faint)
    assert not tracker.occupied and tracker.count == 0   # um quadro só não basta
    tracker.update(nothing, 1.0, faint)
    assert tracker.occupied and tracker.count == 1
    tracker.update(nothing, 5.0, nothing)
    assert tracker.count == 1                            # dentro da tolerância
    assert tracker.update(nothing, 12.0, nothing) == [(0, 1.0, 0.25)] or not tracker.occupied
    assert tracker.count == 0


def test_passersby_are_counted_per_hour():
    from cloud.summary import summarize

    start = datetime(2026, 1, 5, 4, 0, tzinfo=ZoneInfo("America/Sao_Paulo"))
    event = lambda hour: {"timestamp": to_iso(start.replace(hour=hour, minute=5)),
                          "evento": "zone_dwell", "is_staff": 0, "camera_id": "entrada",
                          "zone_id": "corredor", "duration_s": 2.0}
    data = summarize([event(9), event(9), event(11)], [], "America/Sao_Paulo", start,
                     now=start.replace(hour=11, minute=30))
    (zone,) = data["dwell"]
    assert zone["visits"] == 3 and zone["hourly"][5] == 2 and zone["hourly"][7] == 1
    assert data["hour_index"] == 7


def test_quick_return_cancels_the_false_exit(tmp_path):
    db = Database(tmp_path / "s.db")
    cam = CameraConfig(id="entrada", url="x://y")
    pipe = CameraPipeline(cam, CountingConfig(return_s=20), db)
    rows = lambda: [r["evento"] for r in db.fetch_unsynced(10)]
    pipe._cross("in", 72, 0.9, 0.0)
    pipe._cross("out", 72, 0.9, 10.0)
    pipe._confirm_exits(15.0)
    pipe._cross("in", 72, 0.9, 18.0)          # voltou: nada a registrar
    pipe._confirm_exits(100.0)
    assert rows() == ["in"]
    pipe._cross("out", 72, 0.9, 200.0)
    pipe._confirm_exits(219.0)
    assert rows() == ["in"]
    pipe._confirm_exits(220.0)                # saiu de verdade
    pipe._cross("in", 72, 0.9, 300.0)
    assert rows() == ["in", "out", "in"]
    pipe._cross("out", 72, 0.9, 310.0)
    pipe.flush()                              # nada se perde ao encerrar
    assert rows() == ["in", "out", "in", "out"]


def test_history_groups_events_by_business_day():
    from cloud.summary import history

    tz = ZoneInfo("America/Sao_Paulo")
    at = lambda day, hour: datetime(2026, 1, day, hour, 0, tzinfo=tz)
    event = lambda when, kind, zone=None: {"timestamp": to_iso(when), "evento": kind,
                                           "is_staff": 0, "camera_id": "e", "zone_id": zone,
                                           "duration_s": 2.0 if zone else None}
    events = [event(at(5, 10), "in"), event(at(5, 10), "zone_dwell", "corredor"),
              event(at(6, 2), "out"),          # madrugada: ainda é o dia 5
              event(at(6, 11), "in"), event(at(6, 11), "in")]
    today, before = history(events, "America/Sao_Paulo", "04:00", {("e", "corredor")}, at(6, 15))
    assert (today["date"], today["entries"], today["passersby"]) == ("2026-01-06", 2, 0)
    assert (before["date"], before["entries"], before["exits"]) == ("2026-01-05", 1, 1)
    assert before["passersby"] == 1 and before["busiest_hour"] == 10


def test_coverage_is_recorded_and_sent_until_it_stops_growing(tmp_path):
    db = Database(tmp_path / "c.db")
    base = datetime(2026, 1, 5, 12, 0, tzinfo=ZoneInfo("UTC"))
    for seconds in (0, 30, 60, 600, 630):          # parou por 9 minutos
        db.touch_coverage(base + timedelta(seconds=seconds))
    rows = db.fetch_coverage_unsent()
    assert [(r["start"], r["end"]) for r in rows] == [
        (to_iso(base), to_iso(base + timedelta(seconds=60))),
        (to_iso(base + timedelta(seconds=600)), to_iso(base + timedelta(seconds=630)))]
    db.mark_coverage_sent(rows)
    assert db.fetch_coverage_unsent() == []
    db.touch_coverage(base + timedelta(seconds=660))
    assert len(db.fetch_coverage_unsent()) == 1


def test_history_shows_time_without_collection():
    from cloud.summary import history

    at = lambda day, hour, minute=0: datetime(2026, 1, day, hour, minute,
                                              tzinfo=ZoneInfo("America/Sao_Paulo"))
    span = lambda a, b: {"start": to_iso(a), "end": to_iso(b)}
    coverage = [span(at(5, 10), at(5, 12)), span(at(5, 13), at(5, 21)),
                span(at(7, 11), at(7, 15))]
    args = ([], "America/Sao_Paulo", "04:00", set(), at(7, 15), coverage)
    today, idle, first = history(*args)
    assert first["collected"] == {"from": "10:00", "to": "21:00", "missing_s": 3600}
    assert idle["date"] == "2026-01-06" and idle["collected"]["missing_s"] is None
    today, idle, first = history(*args, hours=("10:00", "22:00"))
    assert first["collected"]["missing_s"] == 2 * 3600      # 12-13h e 21-22h
    assert idle["collected"]["missing_s"] == 12 * 3600      # dia inteiro desligado
    assert today["collected"]["missing_s"] == 3600          # abriu 10h, ligou 11h


def test_daily_report_is_sent_at_the_chosen_times(tmp_path):
    tz = ZoneInfo("America/Sao_Paulo")
    at = lambda day, hour, minute=0: datetime(2026, 1, day, hour, minute, tzinfo=tz)
    db = Database(tmp_path / "r.db")
    for hour, kind in ((10, "in"), (11, "out"), (16, "in")):
        db.insert_event("entrada", kind, 1, 0.9, when=at(5, hour))
    db.insert_event("entrada", "zone_dwell", 2, 0.9, zone_id="corredor", duration_s=2,
                    when=at(5, 10))
    bodies, status = [], [500]

    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(status[0])

    worker = SyncWorker(SyncConfig(enabled=True, url="http://x/w", format="report"), "loja", db,
                        90, street_zones={("entrada", "corredor")})

    async def send(now):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await worker.send_report(client, now)

    with pytest.raises(RuntimeError):
        asyncio.run(send(at(5, 15, 1)))
    status[0] = 200
    assert asyncio.run(send(at(5, 15, 2))) == 1
    assert asyncio.run(send(at(5, 18))) == 0
    partial = bodies[-1]
    assert (partial["data"], partial["fechamento"], partial["entrantes"]) == ("2026-01-05", False, 1)
    assert partial["passantes"] == 1 and partial["atracao_percentual"] == 100.0
    # Desligado às 22:15: o fechamento do dia 5 sai na manhã seguinte.
    assert asyncio.run(send(at(6, 9))) == 1
    final = bodies[-1]
    assert (final["data"], final["fechamento"], final["entrantes"]) == ("2026-01-05", True, 2)
    assert db.fetch_unsynced(10) == []


def test_manual_send_posts_today_without_touching_the_schedule(tmp_path):
    from src.report import send_now

    (tmp_path / "config").mkdir()
    config = tmp_path / "config" / "config.yaml"
    config.write_text(
        'sync: {enabled: true, format: report, url: "http://x/w", token: abc}\n'
        'cameras:\n  - {id: entrada, url: "x://y"}\n', encoding="utf-8")
    tz = ZoneInfo("America/Sao_Paulo")
    now = datetime(2026, 1, 5, 14, 30, tzinfo=tz)
    db = Database(tmp_path / "data" / "store.db")
    db.insert_event("entrada", "in", 1, 0.9, when=now - timedelta(hours=1))
    db.touch_coverage(now)
    seen = []

    def handler(request):
        seen.append((request.headers["authorization"], json.loads(request.content)))
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    assert send_now(tmp_path, transport, now).startswith("Enviado: 1 entradas")
    token, body = seen[-1]
    assert token == "Bearer abc" and not body["fechamento"] and body["cameras_offline"] == []
    send_now(tmp_path, transport, now.replace(hour=23))
    assert seen[-1][1]["fechamento"] and seen[-1][1]["cameras_offline"] == ["entrada"]
    assert db.get_meta("report_sent") is None and len(db.fetch_unsynced(10)) == 1
    assert "401" in send_now(tmp_path, httpx.MockTransport(lambda r: httpx.Response(401)), now)
    config.write_text('cameras:\n  - {id: entrada, url: "x://y"}\n', encoding="utf-8")
    assert send_now(tmp_path).startswith("Envio desligado")


def test_crossing_snapshot_is_saved_only_when_asked(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cam = CameraConfig(id="entrada", url="x://y")
    pipe = CameraPipeline(cam, CountingConfig(snapshots=True), Database(tmp_path / "s.db"))
    person = sv.Detections(xyxy=np.array([[10., 10, 60, 120]]), confidence=np.array([0.9]),
                           class_id=np.array([0]), tracker_id=np.array([7]))
    pipe._snapshot(np.full((180, 320, 3), 120, np.uint8), person, "out", 7)
    (photo,) = (tmp_path / "data" / "cruzamentos").glob("*.jpg")
    assert photo.name.endswith("_entrada_saida_id7_cliente.jpg")
    assert CountingConfig().snapshots is False


def test_a_missed_exit_does_not_stretch_later_visits():
    from cloud.summary import average_visit

    at = lambda hour, minute: datetime(2026, 1, 5, hour, minute)
    crossings = [("in", at(10, 7)),                        # a saída deste se perdeu
                 ("in", at(10, 41)), ("out", at(10, 44))]
    assert average_visit(crossings) == {"avg_s": 180, "visits": 1}


def test_photo_is_deleted_locally_only_after_the_cloud_confirms(tmp_path):
    from src.config import CloudConfig
    from src.sync_worker import CloudWorker

    db = Database(tmp_path / "s.db")
    sent = db.insert_event("entrada", "in", 1, 0.9)
    waiting = "11111111-1111-1111-1111-111111111111"   # saída ainda não gravada
    paths = []
    for event_uuid in (sent, waiting):
        paths.append(tmp_path / f"x__{event_uuid}.jpg")
        paths[-1].write_bytes(b"\xff\xd8foto")
    status = [200]
    worker = CloudWorker(CloudConfig(enabled=True, url="https://x", token="t", photos=True),
                         "loja", db, lambda: [])
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(status[0])))
    assert worker.push_photos(client, folder=tmp_path) == 0      # evento ainda não subiu
    db.mark_synced(db.fetch_cloud_unsynced(10), "cloud_synced")
    status[0] = 500
    with pytest.raises(RuntimeError):
        worker.push_photos(client, folder=tmp_path)
    assert all(p.exists() for p in paths)
    status[0] = 200
    assert worker.push_photos(client, folder=tmp_path) == 1
    assert not paths[0].exists() and paths[1].exists()


def test_cancelled_exit_drops_its_photos(tmp_path):
    cam = CameraConfig(id="entrada", url="x://y")
    pipe = CameraPipeline(cam, CountingConfig(), Database(tmp_path / "s.db"))
    out, back = tmp_path / "a.jpg", tmp_path / "b.jpg"
    out.write_bytes(b"x"), back.write_bytes(b"x")
    pipe._cross("out", 1, 0.9, 0.0, "u1", out)
    pipe._cross("in", 1, 0.9, 5.0, "u2", back)
    assert not out.exists() and not back.exists()


def test_old_photos_are_linked_to_their_records(tmp_path):
    from tools.enviar_fotos_antigas import match

    db = Database(tmp_path / "s.db")
    moment = datetime.now().astimezone().replace(microsecond=0)
    wanted = db.insert_event("porta_1", "out", 223, 0.9, when=moment + timedelta(seconds=1))
    name = f"{moment:%d_%H-%M-%S}_porta_1_saida_id223_funcionario.jpg"
    image = np.full((360, 640, 3), 100, np.uint8)
    cv2.imwrite(str(tmp_path / name), image)
    cv2.imwrite(str(tmp_path / name.replace("id223", "id999")), image)  # sem registro
    assert match(tmp_path, db) == (1, 1)
    (linked,) = tmp_path.glob("*__*.jpg")
    assert linked.stem.endswith(wanted) and cv2.imread(str(linked)).shape[1] == 384
    assert match(tmp_path, db) == (0, 1)  # rodar de novo não duplica


def test_uniform_is_judged_by_the_frames_inside_the_store():
    staff = StaffClassifier(StaffConfig(enabled=True))
    washed = np.full((200, 200, 3), 200, np.uint8)          # reflexo do vidro
    purple = np.full((200, 200, 3), (160, 40, 100), np.uint8)
    person = sv.Detections(xyxy=np.array([[50., 20, 150, 180]]), tracker_id=np.array([1]))
    for i in range(20):
        staff.update(washed, person, i * 0.1, np.array([False]))
    assert not staff.is_staff(1)
    for i in range(2):
        staff.update(purple, person, 2 + i * 0.1, np.array([True]))
    assert staff.is_staff(1)

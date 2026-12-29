"""SQLite local: fila offline-first e métricas. Thread-safe."""
from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cloud.summary import business_day_start, from_iso, summarize, to_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_uuid TEXT NOT NULL UNIQUE,
    timestamp  TEXT NOT NULL,              -- UTC ISO-8601
    camera_id  TEXT NOT NULL,
    evento     TEXT NOT NULL CHECK (evento IN ('in','out','zone_dwell')),
    track_id   INTEGER NOT NULL,
    confianca  REAL NOT NULL,
    zone_id    TEXT,
    duration_s REAL,
    synced     INTEGER NOT NULL DEFAULT 0,
    is_staff   INTEGER NOT NULL DEFAULT 0,
    cloud_synced INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_unsynced ON events(id) WHERE synced = 0;
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE TABLE IF NOT EXISTS adjustments (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    occupancy INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Períodos em que o sistema esteve coletando (para mostrar as falhas no histórico).
CREATE TABLE IF NOT EXISTS coverage (
    start     TEXT PRIMARY KEY,
    "end"     TEXT NOT NULL,
    cloud_end TEXT                         -- até onde a nuvem já recebeu
);
"""

COVERAGE_GAP_S = 90  # mais que isso sem registro abre um novo período

FIELDS = ("event_uuid", "timestamp", "camera_id", "evento", "track_id",
          "confianca", "zone_id", "duration_s", "is_staff")


class Database:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            # FULL: não perde o último commit se faltar energia na loja.
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.executescript(SCHEMA)
            columns = [r["name"] for r in self._conn.execute("PRAGMA table_info(events)")]
            if "is_staff" not in columns:  # banco criado pela versão anterior
                self._conn.execute(
                    "ALTER TABLE events ADD COLUMN is_staff INTEGER NOT NULL DEFAULT 0")
            if "cloud_synced" not in columns:
                self._conn.execute(
                    "ALTER TABLE events ADD COLUMN cloud_synced INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def insert_event(self, camera_id: str, evento: str, track_id: int, confianca: float,
                     zone_id: str | None = None, duration_s: float | None = None,
                     when: datetime | None = None, is_staff: bool = False,
                     event_uuid: str | None = None) -> str:
        event_uuid = event_uuid or str(uuid.uuid4())
        values = (event_uuid, to_iso(when or datetime.now(timezone.utc)), camera_id, evento,
                  int(track_id), round(float(confianca), 4), zone_id,
                  None if duration_s is None else round(float(duration_s), 2), int(is_staff))
        with self._lock, self._conn:
            self._conn.execute(
                f"INSERT INTO events ({','.join(FIELDS)}) VALUES (?,?,?,?,?,?,?,?,?)", values)
        return event_uuid

    def fetch_unsynced(self, limit: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {','.join(FIELDS)} FROM events WHERE synced=0 ORDER BY id LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def mark_synced(self, events: list[dict], column: str = "synced") -> None:
        """column: 'synced' (webhook) ou 'cloud_synced' (painel na nuvem)."""
        assert column in ("synced", "cloud_synced")
        # Se a marca de funcionário mudou durante o envio, o evento continua pendente.
        with self._lock, self._conn:
            self._conn.executemany(
                f"UPDATE events SET {column}=1 WHERE event_uuid=? AND is_staff=?",
                [(e["event_uuid"], e["is_staff"]) for e in events])

    def fetch_cloud_unsynced(self, limit: int) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {','.join(FIELDS)} FROM events WHERE cloud_synced=0 ORDER BY id LIMIT ?",
                (limit,)).fetchall()
        return [dict(r) for r in rows]

    def cloud_state(self, event_uuid: str) -> bool | None:
        """O evento já chegou à nuvem? None se ainda não foi gravado."""
        with self._lock:
            row = self._conn.execute("SELECT cloud_synced FROM events WHERE event_uuid=?",
                                     (event_uuid,)).fetchone()
        return None if row is None else bool(row["cloud_synced"])

    def pending_count(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM events WHERE synced=0").fetchone()[0]

    def period_totals(self, start: datetime, end: datetime) -> tuple[int, int]:
        """(entradas, saídas) de clientes em [start, end)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(evento='in'),0), COALESCE(SUM(evento='out'),0) FROM events "
                "WHERE is_staff=0 AND timestamp >= ? AND timestamp < ?",
                (to_iso(start), to_iso(end))).fetchone()
        return int(row[0]), int(row[1])

    def mark_staff(self, camera_id: str, track_id: int, since: datetime) -> int:
        """A trilha se revelou funcionário: corrige o que ela já gerou e reenvia os totais."""
        with self._lock, self._conn:
            return self._conn.execute(
                "UPDATE events SET is_staff=1, synced=0, cloud_synced=0 WHERE camera_id=? AND track_id=? "
                "AND is_staff=0 AND timestamp >= ?",
                (camera_id, int(track_id), to_iso(since))).rowcount

    def touch_coverage(self, now: datetime | None = None) -> None:
        """Registra que o sistema está coletando agora: estende o período ou abre outro."""
        now = now or datetime.now(timezone.utc)
        with self._lock, self._conn:
            last = self._conn.execute(
                'SELECT start, "end" FROM coverage ORDER BY start DESC LIMIT 1').fetchone()
            if last and 0 <= (now - from_iso(last["end"])).total_seconds() <= COVERAGE_GAP_S:
                self._conn.execute('UPDATE coverage SET "end"=? WHERE start=?',
                                   (to_iso(now), last["start"]))
            else:
                self._conn.execute('INSERT OR REPLACE INTO coverage (start, "end") VALUES (?,?)',
                                   (to_iso(now), to_iso(now)))

    def last_coverage(self) -> datetime | None:
        """Último instante em que houve coleta registrada."""
        with self._lock:
            row = self._conn.execute('SELECT MAX("end") AS last FROM coverage').fetchone()
        return from_iso(row["last"]) if row["last"] else None

    def fetch_coverage_unsent(self, limit: int = 500) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                'SELECT start, "end" FROM coverage WHERE cloud_end IS NULL OR cloud_end < "end" '
                "ORDER BY start LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def mark_coverage_sent(self, rows: list[dict]) -> None:
        with self._lock, self._conn:
            self._conn.executemany("UPDATE coverage SET cloud_end=? WHERE start=?",
                                   [(r["end"], r["start"]) for r in rows])

    def set_occupancy(self, value: int, when: datetime | None = None) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT INTO adjustments (timestamp, occupancy) VALUES (?,?)",
                               (to_iso(when or datetime.now(timezone.utc)), max(0, int(value))))

    def purge(self, retention_days: int) -> int:
        cutoff = to_iso(datetime.now(timezone.utc) - timedelta(days=retention_days))
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM adjustments WHERE timestamp < ?", (cutoff,))
            self._conn.execute('DELETE FROM coverage WHERE "end" < ?', (cutoff,))
            return self._conn.execute(
                "DELETE FROM events WHERE synced=1 AND timestamp < ?", (cutoff,)).rowcount

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?,?)",
                               (key, value))

    def rows_between(self, start: datetime, end: datetime) -> tuple[list, list]:
        """(eventos, ajustes de lotação) do período."""
        span = (to_iso(start), to_iso(end))
        with self._lock:
            events = self._conn.execute(
                "SELECT timestamp, evento, camera_id, zone_id, duration_s, is_staff FROM events "
                "WHERE timestamp >= ? AND timestamp < ?", span).fetchall()
            adjustments = self._conn.execute(
                "SELECT timestamp, occupancy FROM adjustments "
                "WHERE timestamp >= ? AND timestamp < ?", span).fetchall()
        return events, adjustments

    def events_of(self, camera_id: str, evento: str, track_id: int,
                  start: datetime, end: datetime) -> list:
        with self._lock:
            return self._conn.execute(
                "SELECT event_uuid, timestamp FROM events WHERE camera_id=? AND evento=? "
                "AND track_id=? AND timestamp >= ? AND timestamp <= ?",
                (camera_id, evento, track_id, to_iso(start), to_iso(end))).fetchall()

    def mark_synced_before(self, moment: datetime) -> None:
        with self._lock, self._conn:
            self._conn.execute("UPDATE events SET synced=1 WHERE synced=0 AND timestamp < ?",
                               (to_iso(moment),))

    def day_summary(self, tz: str, reset_hhmm: str, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        start = business_day_start(now, tz, reset_hhmm)
        since = to_iso(start)
        with self._lock:
            events = self._conn.execute(
                "SELECT timestamp, evento, camera_id, zone_id, duration_s, is_staff FROM events "
                "WHERE timestamp >= ?", (since,)).fetchall()
            adjustments = self._conn.execute(
                "SELECT timestamp, occupancy FROM adjustments WHERE timestamp >= ?",
                (since,)).fetchall()

        return summarize(events, adjustments, tz, start)

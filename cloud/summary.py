"""Totais do dia a partir dos eventos. Sem dependências: usado na loja e na nuvem."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_iso(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


def business_day_start(now: datetime, tz: str, reset_hhmm: str) -> datetime:
    local = now.astimezone(ZoneInfo(tz))
    hour, minute = map(int, reset_hhmm.split(":"))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    return start


def summarize(events, adjustments, tz: str, start: datetime) -> dict:
    """events/adjustments: linhas do banco (acesso por chave) desde `start`."""
    zone_tz = ZoneInfo(tz)
    hourly = [{"hour": (start.hour + i) % 24, "in": 0, "out": 0} for i in range(24)]
    entries = exits = occupancy = staff_entries = 0
    dwell: dict[tuple[str, str], list[float]] = {}
    staff_dwell: dict[tuple[str, str], list[float]] = {}
    # Ordem cronológica com piso em zero a cada passo: uma saída a mais
    # não deixa a lotação "devendo" para as próximas entradas.
    timeline = sorted([(r["timestamp"], 0, r) for r in events] +
                      [(r["timestamp"], 1, r) for r in adjustments],
                      key=lambda item: (item[0], item[1]))
    for stamp, kind, row in timeline:
        if kind == 1:
            occupancy = row["occupancy"]
            continue
        if row["evento"] == "zone_dwell":
            group = staff_dwell if row["is_staff"] else dwell
            group.setdefault((row["camera_id"], row["zone_id"]), []).append(row["duration_s"])
            continue
        if row["is_staff"]:  # funcionários ficam fora dos totais de clientes
            staff_entries += row["evento"] == "in"
            continue
        bucket = hourly[(from_iso(stamp).astimezone(zone_tz).hour - start.hour) % 24]
        bucket[row["evento"]] += 1
        if row["evento"] == "in":
            entries += 1
            occupancy += 1
        else:
            exits += 1
            occupancy = max(0, occupancy - 1)
    return {
        "since": start.isoformat(), "entries": entries, "exits": exits,
        "occupancy": occupancy, "hourly": hourly, "staff_entries": staff_entries,
        "dwell": [{"camera_id": c, "zone_id": z, "visits": len(v),
                   "avg_s": round(sum(v) / len(v), 1)} for (c, z), v in dwell.items()],
        "staff_dwell": [{"camera_id": c, "zone_id": z, "periods": len(v),
                         "total_s": round(sum(v)), "max_s": round(max(v))}
                        for (c, z), v in staff_dwell.items()],
    }

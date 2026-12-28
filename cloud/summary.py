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


def rhythm(entry_times: list[datetime], hourly: list, start: datetime, now: datetime) -> dict:
    """Tempo sem cliente e horas de maior e menor movimento (só entradas de clientes)."""
    result = {"since_last_entry_s": None, "longest_gap": None, "busiest": None, "quietest": None}
    if not entry_times:
        return result
    result["since_last_entry_s"] = max(0, round((now - entry_times[-1]).total_seconds()))
    gaps = [((b - a).total_seconds(), a, b) for a, b in zip(entry_times, entry_times[1:])]
    if gaps:
        seconds, a, b = max(gaps)
        local = lambda t: t.astimezone(start.tzinfo).strftime("%H:%M")
        result["longest_gap"] = {"seconds": round(seconds), "from": local(a), "to": local(b)}

    index = lambda t: int((t - start).total_seconds() // 3600) % 24
    first, last, current = index(entry_times[0]), index(entry_times[-1]), index(now)
    result["busiest"] = _hours(hourly, range(first, last + 1), max)
    # O horário da loja não é conhecido: compara só as horas completas entre a primeira e a
    # última entrada, para a madrugada e a hora em andamento não virarem "a mais fraca".
    complete = [i for i in range(first, last + 1) if i != current]
    if len(complete) > 1:
        result["quietest"] = _hours(hourly, complete, min)
    return result


def _hours(hourly: list, indexes, pick) -> dict:
    count = pick(hourly[i]["in"] for i in indexes)
    return {"count": count, "hours": [hourly[i]["hour"] for i in indexes if hourly[i]["in"] == count]}


MAX_VISIT_S = 3 * 3600  # acima disso, o mais provável é uma saída não contada


def average_visit(crossings: list[tuple[str, datetime]]) -> dict | None:
    """Tempo médio na loja, estimado: a primeira entrada em aberto casa com a próxima saída.

    Sem reconhecer ninguém, não se sabe quem saiu; a média, porém, quase não depende disso.
    """
    waiting: list[datetime] = []
    stays = []
    for direction, moment in crossings:
        if direction == "in":
            waiting.append(moment)
            continue
        while waiting and (moment - waiting[0]).total_seconds() > MAX_VISIT_S:
            waiting.pop(0)
        if waiting:
            stays.append((moment - waiting.pop(0)).total_seconds())
    return {"avg_s": round(sum(stays) / len(stays)), "visits": len(stays)} if stays else None


def summarize(events, adjustments, tz: str, start: datetime, now: datetime | None = None) -> dict:
    """events/adjustments: linhas do banco (acesso por chave) desde `start`."""
    zone_tz = ZoneInfo(tz)
    hourly = [{"hour": (start.hour + i) % 24, "in": 0, "out": 0} for i in range(24)]
    entries = exits = occupancy = staff_entries = 0
    dwell: dict[tuple[str, str], list[float]] = {}
    staff_dwell: dict[tuple[str, str], list[float]] = {}
    entry_times: list[datetime] = []
    crossings: list[tuple[str, datetime]] = []
    now = now or datetime.now(timezone.utc)
    hour_index = lambda moment: int((moment - start).total_seconds() // 3600) % 24
    dwell_hourly: dict[tuple[str, str], list[int]] = {}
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
            key = (row["camera_id"], row["zone_id"])
            group.setdefault(key, []).append(row["duration_s"])
            if not row["is_staff"]:
                dwell_hourly.setdefault(key, [0] * 24)[hour_index(from_iso(stamp))] += 1
            continue
        if row["is_staff"]:  # funcionários ficam fora dos totais de clientes
            staff_entries += row["evento"] == "in"
            continue
        bucket = hourly[(from_iso(stamp).astimezone(zone_tz).hour - start.hour) % 24]
        bucket[row["evento"]] += 1
        crossings.append((row["evento"], from_iso(stamp)))
        if row["evento"] == "in":
            entries += 1
            occupancy += 1
            entry_times.append(from_iso(stamp))
        else:
            exits += 1
            occupancy = max(0, occupancy - 1)
    return {
        "visit": average_visit(crossings),
        **rhythm(entry_times, hourly, start, now),
        "hour_index": hour_index(now),
        "since": start.isoformat(), "entries": entries, "exits": exits,
        "occupancy": occupancy, "hourly": hourly, "staff_entries": staff_entries,
        "dwell": [{"camera_id": c, "zone_id": z, "visits": len(v),
                   "avg_s": round(sum(v) / len(v), 1), "hourly": dwell_hourly[(c, z)]} for (c, z), v in dwell.items()],
        "staff_dwell": [{"camera_id": c, "zone_id": z, "periods": len(v),
                         "total_s": round(sum(v)), "max_s": round(max(v))}
                        for (c, z), v in staff_dwell.items()],
    }


def history(events, tz: str, reset_hhmm: str, street_zones: set, now: datetime) -> list[dict]:
    """Um resumo por dia de operação, do mais recente para o mais antigo."""
    days: dict[datetime, list] = {}
    for row in events:
        start = business_day_start(from_iso(row["timestamp"]), tz, reset_hhmm)
        days.setdefault(start, []).append(row)
    result = []
    for start in sorted(days, reverse=True):
        end = min(now, start + timedelta(hours=23, minutes=59, seconds=59))
        day = summarize(days[start], [], tz, start, end)
        passers = [0] * 24
        for zone in day["dwell"]:
            if (zone["camera_id"], zone["zone_id"]) in street_zones:
                passers = [a + b for a, b in zip(passers, zone["hourly"])]
        busiest = day["busiest"]
        result.append({
            "date": start.date().isoformat(), "entries": day["entries"], "exits": day["exits"],
            "passersby": sum(passers), "visit_s": day["visit"]["avg_s"] if day["visit"] else None,
            "busiest_hour": busiest["hours"][0] if busiest else None,
            "register_s": sum(z["total_s"] for z in day["staff_dwell"]),
            "hours": [h["hour"] for h in day["hourly"]],
            "hourly_in": [h["in"] for h in day["hourly"]], "hourly_passers": passers,
        })
    return result

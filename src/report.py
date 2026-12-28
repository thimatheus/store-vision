"""Relatório do dia para o webhook (sync.format=report)."""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cloud.summary import business_day_start, summarize

MAX_LATE_DAYS = 7  # computador desligado: recupera até uma semana de fechamentos


def pending_slots(send_times: list[str], tz: str, reset_hhmm: str, last: datetime | None,
                  now: datetime) -> list[tuple[datetime, datetime, bool]]:
    """(início do dia, horário do envio, é o fechamento) ainda não enviados: um por dia.

    Na primeira vez (last=None) só o horário mais recente, para não despejar o passado.
    """
    today = business_day_start(now, tz, reset_hhmm)
    found = []
    for back in range(MAX_LATE_DAYS, -1, -1):
        start = today - timedelta(days=back)
        slots = []
        for text in send_times:
            hour, minute = map(int, text.split(":"))
            slot = start.replace(hour=hour, minute=minute)
            slots.append(slot if slot >= start else slot + timedelta(days=1))
        due = [s for s in slots if s <= now and (last is None or s > last)]
        if due:
            found.append((start, max(due), max(due) == max(slots)))
    return found if last else found[-1:]


def build_report(database, store_id: str, tz: str, start: datetime, final: bool,
                 street_zones: set, offline: list[str], now: datetime) -> dict:
    end = start + timedelta(days=1)
    until = min(now, end - timedelta(seconds=1))
    events, adjustments = database.rows_between(start, min(end, now))
    day = summarize(events, adjustments, tz, start, until)
    passers = [0] * 24
    for zone in day["dwell"]:
        if (zone["camera_id"], zone["zone_id"]) in street_zones:
            passers = [a + b for a, b in zip(passers, zone["hourly"])]
    total = sum(passers) if street_zones else None
    peak = lambda info: {"horas": info["hours"], "clientes": info["count"]} if info else None
    gap = day["longest_gap"]
    return {
        "tipo": "relatorio_diario", "store_id": store_id, "data": start.date().isoformat(),
        "gerado_em": now.astimezone(ZoneInfo(tz)).isoformat(timespec="seconds"),
        "fechamento": final,
        "entrantes": day["entries"], "saidas": day["exits"], "passantes": total,
        "atracao_percentual": round(min(100.0, 100 * day["entries"] / total), 1) if total else None,
        "tempo_medio_visita_s": day["visit"]["avg_s"] if day["visit"] else None,
        "hora_mais_clientes": peak(day["busiest"]),
        "hora_menos_clientes": peak(day["quietest"]),
        "maior_intervalo_sem_cliente": {"segundos": gap["seconds"], "de": gap["from"],
                                        "ate": gap["to"]} if gap else None,
        "sem_entrar_cliente_s": day["since_last_entry_s"],
        "caixa_atendido_s": sum(z["total_s"] for z in day["staff_dwell"]),
        "por_hora": [{"hora": h["hour"], "entrantes": h["in"], "saidas": h["out"],
                      "passantes": passers[i] if street_zones else None}
                     for i, h in enumerate(day["hourly"]) if h["in"] or h["out"] or passers[i]],
        "cameras_offline": offline,
    }

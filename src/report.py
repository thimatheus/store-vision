"""Relatório do dia para o webhook (sync.format=report)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from cloud.summary import business_day_start, summarize

from .config import load_config
from .database import COVERAGE_GAP_S, Database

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


def send_now(root: Path, transport: httpx.BaseTransport | None = None,
             now: datetime | None = None) -> str:
    """Envia já o relatório do dia (clique no ícone). Devolve a mensagem para mostrar.

    Não mexe na agenda: os envios dos horários continuam como estavam.
    """
    try:
        cfg = load_config(root / "config" / "config.yaml")
        if not cfg.sync.enabled or cfg.sync.format != "report":
            return "Envio desligado: ative sync.enabled com format: report no config.yaml."
        now = now or datetime.now(timezone.utc)
        tz, reset = cfg.site.timezone, cfg.site.daily_reset_time
        start = business_day_start(now, tz, reset)
        # Depois do último horário do dia, o que vai é o fechamento.
        later = start + timedelta(days=1)
        final = bool(pending_slots(cfg.sync.send_times[-1:], tz, reset, start, min(now, later)))
        cameras = [c for c in cfg.cameras if c.enabled]
        database = Database(root / cfg.storage.database_path)
        try:
            last = database.last_coverage()
            # Sem registro recente de coleta, o dado pode estar incompleto.
            collecting = last is not None and (now - last).total_seconds() <= COVERAGE_GAP_S
            offline = [] if collecting else sorted(
                c.id for c in ([c for c in cameras if c.line] or cameras))
            body = build_report(
                database, cfg.site.store_id, tz, start, final,
                {(c.id, z.id) for c in cameras for z in c.zones if z.street}, offline, now)
        finally:
            database.close()
        headers = {"Authorization": f"Bearer {cfg.sync.token}"} if cfg.sync.token else {}
        with httpx.Client(timeout=cfg.sync.timeout_s, headers=headers,
                          transport=transport) as client:
            response = client.post(cfg.sync.url, json=body)
        if response.status_code != 200:
            return f"Falhou: o sistema respondeu HTTP {response.status_code}."
        return f"Enviado: {body['entrantes']} entradas e {body['saidas']} saídas hoje."
    except Exception as exc:  # qualquer problema vira aviso no ícone
        return f"Falhou: {type(exc).__name__}: {exc}"[:200]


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

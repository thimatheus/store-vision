"""Liga as fotos salvas antes do envio ao painel aos seus registros.

  python tools/enviar_fotos_antigas.py

Só renomeia e reduz as fotos de data/cruzamentos; quem envia é o próprio sistema, com
cloud.photos: true, apagando cada uma depois que a nuvem confirmar.
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402

from src.config import load_config  # noqa: E402
from src.database import Database, from_iso  # noqa: E402

# Ex.: 29_10-08-10_entrada_saida_id223_funcionario.jpg
NAME = re.compile(r"(\d\d)_(\d\d)-(\d\d)-(\d\d)_(.+)_(entrada|saida)_id(\d+)_(?:cliente|funcionario)\.jpg")
TOLERANCE = timedelta(seconds=30)


def match(folder: Path, database: Database) -> tuple[int, int]:
    """Devolve (fotos ligadas a um registro, fotos sem registro)."""
    used = {p.stem.rsplit("__", 1)[1] for p in folder.glob("*__*.jpg")}
    linked = unmatched = 0
    for path in sorted(folder.glob("*.jpg")):
        found = NAME.fullmatch(path.name)
        if not found:
            continue
        day, hour, minute, second, camera, kind, track = found.groups()
        saved = datetime.fromtimestamp(path.stat().st_mtime)  # dá o mês e o ano
        try:
            taken = saved.replace(day=int(day), hour=int(hour), minute=int(minute),
                                  second=int(second), microsecond=0).astimezone()
        except ValueError:
            unmatched += 1
            continue
        candidates = [
            e for e in database.events_of(camera, "in" if kind == "entrada" else "out", int(track),
                                          taken - TOLERANCE, taken + TOLERANCE)
            if e["event_uuid"] not in used]
        if not candidates:  # ex.: "voltou logo", que não gera registro
            unmatched += 1
            continue
        best = min(candidates, key=lambda e: abs(from_iso(e["timestamp"]) - taken))
        image = cv2.imread(str(path))
        if image is None:
            unmatched += 1
            continue
        scale = min(1.0, 384 / image.shape[1])
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        cv2.imwrite(str(path.with_name(f"{path.stem}__{best['event_uuid']}.jpg")), image,
                    [cv2.IMWRITE_JPEG_QUALITY, 45])
        path.unlink()
        used.add(best["event_uuid"])
        linked += 1
    return linked, unmatched


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    args = parser.parse_args()
    cfg = load_config(args.config.resolve())
    database = Database(ROOT / cfg.storage.database_path)
    try:
        linked, unmatched = match(ROOT / "data" / "cruzamentos", database)
    finally:
        database.close()
    print(f"{linked} foto(s) ligadas a um registro; {unmatched} sem registro correspondente.")
    if linked and not (cfg.cloud.enabled and cfg.cloud.photos):
        print("Atenção: para enviar, ligue cloud.photos: true no config.yaml.")


if __name__ == "__main__":
    main()

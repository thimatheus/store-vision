"""Mostra quem o modelo detecta numa câmera e se a pessoa cai dentro de alguma zona.

  python tools/testar_zona.py --camera porta

Salva data/zona_<camera>.jpg com as zonas, as caixas e a certeza de cada detecção.
Apague a imagem depois: ela mostra pessoas.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from src.config import load_config  # noqa: E402
from tools.calibrate import grab_frame  # noqa: E402

TRACKING_MIN = 0.4  # abaixo disso o rastreador não cria uma pessoa nova


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--camera", required=True)
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    parser.add_argument("--image", type=Path, help="usar uma foto em vez da câmera")
    args = parser.parse_args()
    cfg = load_config(args.config.resolve())
    cam = next((c for c in cfg.cameras if c.id == args.camera), None)
    if cam is None:
        sys.exit(f"câmera '{args.camera}' não existe")
    image = cv2.imread(str(args.image.resolve())) if args.image else grab_frame(cam.source)
    if image is None:
        sys.exit("sem imagem")

    os.chdir(ROOT)
    from src.detector import PersonDetector

    detections = PersonDetector(cfg.model).detect(image)
    size = np.array([image.shape[1], image.shape[0]])
    zones = [(z, (np.array(z.points) * size).astype(np.int32)) for z in cam.zones]
    print(f"imagem {size[0]}x{size[1]} | zonas configuradas: "
          + (", ".join(z.id + (" (equipe)" if z.staff else "") for z, _ in zones) or "NENHUMA"))
    canvas = image.copy()
    for _, polygon in zones:
        cv2.polylines(canvas, [polygon], True, (255, 160, 0), 2)
    if not len(detections):
        print("nenhuma pessoa detectada")
    for i, (box, conf) in enumerate(zip(detections.xyxy, detections.confidence), 1):
        x1, y1, x2, y2 = (int(v) for v in box)
        inside, at_register = [], False
        for zone, polygon in zones:
            anchor = zone.anchor or cam.anchor
            point = ((x1 + x2) // 2, (y1 + y2) // 2 if anchor == "center" else y2)
            cv2.circle(canvas, point, 4, (0, 0, 255), -1)
            if cv2.pointPolygonTest(polygon, (float(point[0]), float(point[1])), False) >= 0:
                inside.append(zone.id)
                at_register |= zone.staff and conf >= zone.presence_confidence
        color = (0, 200, 0) if conf >= TRACKING_MIN else (0, 0, 255)
        cv2.rectangle(canvas, (x1, y1), (x2, y2), color, 2)
        cv2.putText(canvas, f"{i}: {conf:.0%}", (x1, max(15, y1 - 5)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2)
        print(f"pessoa {i}: certeza {conf:.0%}"
              + (" (conta como presença no caixa)" if at_register
                 else "" if conf >= TRACKING_MIN else " (BAIXA: não é acompanhada)")
              + f" | {'na zona ' + ', '.join(inside) if inside else 'fora das zonas'}")
    Path("data").mkdir(exist_ok=True)
    out = Path("data") / f"zona_{cam.id}.jpg"
    cv2.imwrite(str(out), canvas)
    print(f"imagem salva em {ROOT / out}")


if __name__ == "__main__":
    main()

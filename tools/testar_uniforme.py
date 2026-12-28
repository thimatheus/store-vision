"""Mostra quanto do tronco de cada pessoa a câmera vê na cor do uniforme.

  python tools/testar_uniforme.py --camera porta   (fique na porta, de uniforme)
  python tools/testar_uniforme.py --image foto.jpg

Salva em data/ o tronco analisado de cada pessoa: à esquerda como a câmera vê,
à direita com os pontos reconhecidos como uniforme pintados de verde.
Apague essas imagens depois: elas mostram pessoas.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from src.config import load_config  # noqa: E402
from src.processor import torso, uniform_fraction  # noqa: E402
from tools.calibrate import grab_frame  # noqa: E402


def analyse(image, box, cfg):
    """Cor típica do tronco e imagem lado a lado (original | reconhecido em verde)."""
    crop = torso(image, box)
    if crop is None:
        return None
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (cfg.hue_min, cfg.sat_min, cfg.val_min), (cfg.hue_max, 255, 255))
    marked = crop.copy()
    marked[mask > 0] = (0, 255, 0)
    h, s, v = (int(np.median(hsv[..., i])) for i in range(3))
    pair = np.hstack([crop, np.zeros((crop.shape[0], 4, 3), np.uint8), marked])
    scale = max(1.0, 300 / pair.shape[0])
    return (h, s, v), cv2.resize(pair, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--camera")
    source.add_argument("--image", type=Path)
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    args = parser.parse_args()
    cfg = load_config(args.config.resolve())
    if args.image:
        image = cv2.imread(str(args.image.resolve()))
    else:
        cam = next((c for c in cfg.cameras if c.id == args.camera), None)
        if cam is None:
            sys.exit(f"câmera '{args.camera}' não existe")
        image = grab_frame(cam.source)
    if image is None:
        sys.exit("sem imagem")

    import os
    os.chdir(ROOT)
    from src.detector import PersonDetector

    detections = PersonDetector(cfg.model).detect(image)
    people = [(box, conf) for box, conf in zip(detections.xyxy, detections.confidence)
              if conf >= 0.4]
    if not people:
        print("nenhuma pessoa encontrada na imagem")
    for i, (box, _) in enumerate(people, 1):
        score = uniform_fraction(image, box, cfg.staff) or 0.0
        verdict = "FUNCIONÁRIO" if score >= cfg.staff.min_fraction else "cliente"
        x = int((box[0] + box[2]) / 2)
        print(f"pessoa {i} (em x={x}): {score:.0%} na cor do uniforme -> {verdict}")
        result = analyse(image, box, cfg.staff)
        if result is None:
            continue
        (h, s, v), picture = result
        Path("data").mkdir(exist_ok=True)
        out = Path("data") / f"uniforme_{i}.jpg"
        cv2.imwrite(str(out), picture)
        print(f"   cor típica do tronco: matiz={h} saturação={s} brilho={v}")
        print(f"   o uniforme exige: matiz {cfg.staff.hue_min}-{cfg.staff.hue_max}, "
              f"saturação >= {cfg.staff.sat_min}, brilho >= {cfg.staff.val_min}")
        print(f"   imagem salva em {out}")


if __name__ == "__main__":
    main()

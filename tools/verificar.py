"""Testa a conexão com cada câmera e mede quantas inferências/s este computador faz."""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.camera_stream import RTSPStreamReader, mask_url  # noqa: E402
from src.config import load_config  # noqa: E402
from src.system import apply_resource_limits  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    args = parser.parse_args()
    cfg = load_config(args.config.resolve())
    import os
    os.chdir(ROOT)
    cores = apply_resource_limits(cfg.performance.max_cpu_cores, cfg.performance.low_priority)

    cameras = [c for c in cfg.cameras if c.enabled]
    image = None
    for cam in cameras:
        reader = RTSPStreamReader(cam.id, cam.source).start()
        time.sleep(10)
        frame = reader.latest()
        reader.stop()
        if frame is None:
            print(f"[FALHOU] {cam.id}: sem imagem em 10 s ({mask_url(cam.source)})")
        else:
            image = frame.image
            h, w = image.shape[:2]
            print(f"[OK]     {cam.id}: {w}x{h}, {frame.seq / 10:.0f} frames/s recebidos (aprox.)")

    import numpy as np

    from src.detector import PersonDetector

    detector = PersonDetector(cfg.model, threads=cores)
    if image is None:
        image = np.zeros((360, 640, 3), dtype=np.uint8)
    times = []
    for _ in range(40):
        start = time.perf_counter()
        detector.detect(image)
        times.append(time.perf_counter() - start)
    times.sort()
    capacity = 1 / times[len(times) // 2]
    needed = sum(c.target_fps for c in cameras)
    print(f"\nModelo: {detector.backend} | núcleos: {cores} | "
          f"{times[len(times) // 2] * 1000:.0f} ms por imagem")
    print(f"Capacidade: ~{capacity:.0f} inferências/s | pedido pelo config: {needed:.0f}/s")
    print("Folga suficiente." if capacity >= needed * 1.4 else
          "Pouca folga: reduza target_fps ou aumente performance.max_cpu_cores.")


if __name__ == "__main__":
    main()

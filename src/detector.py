"""Detector de pessoas, isolado para poder ser trocado (o ultralytics é AGPL-3.0)."""
from __future__ import annotations

import logging
import os
import platform
from pathlib import Path

# Nada de instalar pacotes sozinho em produção.
os.environ.setdefault("YOLO_AUTOINSTALL", "False")

import numpy as np
import supervision as sv

from .config import ModelConfig

log = logging.getLogger(__name__)


class PersonDetector:
    def __init__(self, cfg: ModelConfig, threads: int = 0):
        # Sem telemetria a partir do PC da loja. Com o modelo já baixado, o modo
        # offline do ultralytics impede qualquer chamada externa dele.
        if Path(cfg.weights).exists():
            os.environ.setdefault("YOLO_OFFLINE", "True")

        import torch
        from ultralytics import YOLO, settings

        settings.update({"sync": False})
        if threads:
            torch.set_num_threads(threads)
        self.cfg = cfg
        weights = Path(cfg.weights)
        weights.parent.mkdir(parents=True, exist_ok=True)
        self.backend = "pytorch"
        self.model = YOLO(str(weights))

        x86 = platform.machine().lower() in ("x86_64", "amd64")
        if cfg.backend == "openvino" or (cfg.backend == "auto" and x86):
            try:
                self.model = self._openvino(YOLO, weights)
                self.backend = "openvino"
            except Exception as exc:
                if cfg.backend == "openvino":
                    raise
                log.warning("OpenVINO indisponível (%s); usando PyTorch", exc)
                self.model = YOLO(str(weights))
        self.detect(np.zeros((360, 640, 3), dtype=np.uint8))  # aquecimento
        log.info("modelo pronto: %s (%s)", weights.name, self.backend)

    def _openvino(self, YOLO, weights: Path):
        import openvino  # noqa: F401

        target = weights.parent / f"{weights.stem}_{self.cfg.imgsz}_openvino_model"
        if not list(target.glob("*.xml")):
            log.info("convertendo o modelo para OpenVINO (só na primeira vez)")
            exported = Path(self.model.export(format="openvino", imgsz=self.cfg.imgsz))
            exported.rename(target)
        return YOLO(str(target), task="detect")

    def detect(self, image) -> sv.Detections:
        result = self.model.predict(image, classes=[0], conf=self.cfg.confidence,
                                    imgsz=self.cfg.imgsz, verbose=False)[0]
        return sv.Detections.from_ultralytics(result)

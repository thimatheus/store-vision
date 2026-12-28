"""Ajustes para conviver com o PDV/ERP no computador do caixa."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import psutil

log = logging.getLogger(__name__)


def apply_resource_limits(max_cores: int, low_priority: bool) -> int:
    """Restringe núcleos e prioridade do processo. Devolve o número de núcleos usados."""
    process = psutil.Process()
    total = psutil.cpu_count() or 2
    cores = min(max_cores or max(2, total // 2), total)
    try:
        allowed = process.cpu_affinity()
        process.cpu_affinity(allowed[-cores:])  # deixa os primeiros livres
    except (AttributeError, psutil.Error, OSError) as exc:
        log.warning("não foi possível limitar núcleos: %s", exc)
    if low_priority:
        try:
            process.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS if os.name == "nt" else 10)
        except (psutil.Error, OSError) as exc:
            log.warning("não foi possível baixar a prioridade: %s", exc)
    return cores


def keep_awake() -> None:
    """Impede a suspensão do Windows enquanto a thread principal viver (a tela pode apagar)."""
    if sys.platform == "win32":
        import ctypes

        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


class AlreadyRunning(RuntimeError):
    pass


class SingleInstance:
    """Duas cópias rodando contariam tudo em dobro."""

    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._file = open(path, "a+")
        try:
            self._file.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._file.close()
            raise AlreadyRunning("o store-vision já está em execução") from None

"""Mantém o main.py no ar no Windows: reinicia se ele cair."""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STOP = ROOT / "data" / "stop.flag"
CONSOLE = ROOT / "data" / "logs" / "console.log"


def main() -> None:
    CONSOLE.parent.mkdir(parents=True, exist_ok=True)
    STOP.unlink(missing_ok=True)
    delay = 5
    while True:
        if CONSOLE.exists() and CONSOLE.stat().st_size > 5_000_000:
            CONSOLE.unlink()
        started = time.monotonic()
        with open(CONSOLE, "a", encoding="utf-8") as out:
            code = subprocess.call([sys.executable, str(ROOT / "main.py"), *sys.argv[1:]],
                                   cwd=ROOT, stdout=out, stderr=out)
        # 0 = parada pedida; 3 = já existe outra cópia rodando
        if code in (0, 3) or STOP.exists():
            return
        delay = 5 if time.monotonic() - started > 300 else min(delay * 2, 60)
        for _ in range(delay):
            if STOP.exists():
                return
            time.sleep(1)


if __name__ == "__main__":
    main()

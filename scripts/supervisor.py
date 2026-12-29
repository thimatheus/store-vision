"""Mantém o main.py no ar no Windows: reinicia se ele cair.

Mostra um ícone ao lado do relógio para pausar, reiniciar ou encerrar. Sem o
pystray (ou sem área de trabalho), roda do mesmo jeito, só que sem o ícone.
"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STOP = ROOT / "data" / "stop.flag"
CONSOLE = ROOT / "data" / "logs" / "console.log"


class Supervisor:
    def __init__(self, args: list[str]):
        self.args = args
        self.paused = self.restarting = self.quitting = False
        self.state = "iniciando"
        self.on_change = lambda: None

    def _set(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self.on_change()

    # Pedidos do ícone. O main.py encerra com calma quando vê o stop.flag.
    def pause(self) -> None:
        self.paused = True
        STOP.touch()

    def resume(self) -> None:
        self.paused = False

    def restart(self) -> None:
        self.restarting = True
        STOP.touch()

    def quit(self) -> None:
        self.quitting = True
        STOP.touch()

    def _paused_wait(self) -> bool:
        """Espera o "retomar". Falso se pediram para encerrar (ícone ou parar.ps1)."""
        STOP.unlink(missing_ok=True)  # o nosso já foi atendido; um novo vem de fora
        self._set("pausado")
        while self.paused:
            if self.quitting or STOP.exists():
                return False
            time.sleep(0.5)
        return True

    def run(self) -> None:
        CONSOLE.parent.mkdir(parents=True, exist_ok=True)
        STOP.unlink(missing_ok=True)
        delay = 5
        while not self.quitting:
            if self.paused and not self._paused_wait():
                return
            if CONSOLE.exists() and CONSOLE.stat().st_size > 5_000_000:
                CONSOLE.unlink()
            self.restarting = False
            self._set("rodando")
            started = time.monotonic()
            with open(CONSOLE, "a", encoding="utf-8") as out:
                code = subprocess.call([sys.executable, str(ROOT / "main.py"), *self.args],
                                       cwd=ROOT, stdout=out, stderr=out)
            if self.quitting:
                return
            if self.paused or self.restarting:
                continue
            # 0 = parada pedida; 3 = já existe outra cópia rodando
            if code in (0, 3) or STOP.exists():
                return
            delay = 5 if time.monotonic() - started > 300 else min(delay * 2, 60)
            self._set("reiniciando após falha")
            for _ in range(delay):
                if self.quitting or self.paused or self.restarting:
                    break
                if STOP.exists():
                    return
                time.sleep(1)


def panel_url() -> str | None:
    try:
        import yaml

        config = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8-sig"))
        return (config.get("cloud") or {}).get("url")
    except Exception:
        return None


def webhook_enabled() -> bool:
    try:
        import yaml

        config = yaml.safe_load((ROOT / "config" / "config.yaml").read_text(encoding="utf-8-sig"))
        sync = config.get("sync") or {}
        return bool(sync.get("enabled")) and sync.get("format") == "report"
    except Exception:
        return False


def send_to_hook(notify) -> None:
    """Envia o relatório do dia agora, sem travar o menu, e avisa o resultado."""
    def work() -> None:
        sys.path.insert(0, str(ROOT))
        try:
            from src.report import send_now

            message = send_now(ROOT)
        except Exception as exc:
            message = f"Falhou: {type(exc).__name__}: {exc}"[:200]
        CONSOLE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONSOLE, "a", encoding="utf-8") as out:
            out.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} envio manual ao hook: {message}\n")
        notify(message)

    threading.Thread(target=work, daemon=True).start()


def icon_image(state: str):
    from PIL import Image, ImageDraw

    color = {"rodando": (34, 160, 90), "pausado": (130, 135, 145)}.get(state, (230, 150, 30))
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((4, 4, 60, 60), fill=color)
    draw.ellipse((24, 24, 40, 40), fill=(255, 255, 255))
    return image


def run_with_icon(supervisor: Supervisor) -> None:
    import webbrowser

    import pystray

    def title() -> str:
        return f"store-vision: {supervisor.state}"

    url = panel_url()
    menu = pystray.Menu(
        pystray.MenuItem(lambda item: title(), None, enabled=False),
        pystray.MenuItem("Abrir painel", lambda: webbrowser.open(url), default=True,
                         visible=bool(url)),
        pystray.MenuItem("Enviar ao hook",
                         lambda: send_to_hook(lambda text: icon.notify(text, "store-vision")),
                         visible=lambda item: webhook_enabled()),
        pystray.MenuItem("Ver registro", lambda: os.startfile(CONSOLE)),
        pystray.MenuItem("Pausar", supervisor.pause, visible=lambda item: not supervisor.paused),
        pystray.MenuItem("Retomar", supervisor.resume, visible=lambda item: supervisor.paused),
        pystray.MenuItem("Reiniciar", supervisor.restart,
                         visible=lambda item: not supervisor.paused),
        pystray.MenuItem("Encerrar", supervisor.quit),
    )
    icon = pystray.Icon("store-vision", icon_image(supervisor.state), title(), menu)

    def refresh() -> None:
        icon.icon, icon.title = icon_image(supervisor.state), title()
        icon.update_menu()

    def work(shown) -> None:
        shown.visible = True
        supervisor.on_change = refresh
        refresh()
        try:
            supervisor.run()
        finally:
            shown.stop()

    icon.run(setup=work)


def main() -> None:
    supervisor = Supervisor(sys.argv[1:])
    try:
        import pystray  # noqa: F401
    except Exception:  # não instalado, ou sem área de trabalho
        supervisor.run()
        return
    run_with_icon(supervisor)


if __name__ == "__main__":
    main()

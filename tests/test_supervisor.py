"""O ícone da bandeja comanda o supervisor: pausar, retomar, reiniciar, encerrar."""
import threading
import time

import pytest

from scripts import supervisor as module


def wait(condition, timeout=8.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_tray_commands(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    # Imita o main.py: apaga o stop.flag ao subir e sai quando ele reaparece.
    (tmp_path / "main.py").write_text(
        "import time, pathlib\n"
        "flag = pathlib.Path('data/stop.flag'); flag.unlink(missing_ok=True)\n"
        "with open('data/starts', 'a') as f: f.write('x')\n"
        "while not flag.exists(): time.sleep(0.05)\n", encoding="utf-8")
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "STOP", tmp_path / "data" / "stop.flag")
    monkeypatch.setattr(module, "CONSOLE", tmp_path / "data" / "logs" / "console.log")
    starts = lambda: len((tmp_path / "data" / "starts").read_text()) if (
        tmp_path / "data" / "starts").exists() else 0

    supervisor = module.Supervisor([])
    thread = threading.Thread(target=supervisor.run, daemon=True)
    thread.start()
    assert wait(lambda: starts() == 1)
    supervisor.pause()
    assert wait(lambda: supervisor.state == "pausado")
    time.sleep(0.6)
    assert starts() == 1 and thread.is_alive()
    supervisor.resume()
    assert wait(lambda: starts() == 2)
    supervisor.restart()
    assert wait(lambda: starts() == 3)
    supervisor.quit()
    thread.join(8)
    assert not thread.is_alive()

    # parar.ps1 com o sistema pausado também encerra
    supervisor = module.Supervisor([])
    thread = threading.Thread(target=supervisor.run, daemon=True)
    thread.start()
    assert wait(lambda: starts() == 4)
    supervisor.pause()
    assert wait(lambda: supervisor.state == "pausado")
    (tmp_path / "data" / "stop.flag").touch()
    thread.join(8)
    assert not thread.is_alive()


def test_icon_menu_is_built_and_follows_the_supervisor(monkeypatch):
    import sys
    import types

    pytest.importorskip("PIL")
    titles, items = [], []

    class Item:
        def __init__(self, text, action, **kwargs):
            self.text, self.action = text, action
            items.append(self)

    class Icon:
        visible = stopped = False

        def __init__(self, name, image, title, menu):
            self.icon, self.title = image, title

        def update_menu(self):
            titles.append(self.title)

        def run(self, setup):
            setup(self)

        def stop(self):
            Icon.stopped = True

    fake = types.SimpleNamespace(Menu=lambda *a: a, MenuItem=Item, Icon=Icon)
    monkeypatch.setitem(sys.modules, "pystray", fake)
    supervisor = module.Supervisor([])
    supervisor.run = lambda: supervisor._set("pausado")
    module.run_with_icon(supervisor)
    assert Icon.stopped and titles[-1] == "store-vision: pausado"
    assert [i.text for i in items[1:]] == ["Abrir painel", "Enviar ao hook", "Ver registro", "Pausar", "Retomar",
                                           "Reiniciar", "Encerrar"]

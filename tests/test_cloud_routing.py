"""O painel precisa responder com o caminho original ou com o destino do rewrite."""
import base64
import importlib

import pytest

pytest.importorskip("psycopg")  # dependências de cloud/requirements.txt
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "senha-de-teste")
    module = importlib.import_module("cloud.api.index")
    return TestClient(module.app)


AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:senha-de-teste").decode()}


@pytest.mark.parametrize("url", ["/", "/?vpath=", "/api/index?vpath=",
                                 "/api/index?vpath=static/chart.js",
                                 "/static/chart.js?vpath=static/chart.js"])
def test_pages_are_served_however_the_path_arrives(client, url):
    assert client.get(url, headers=AUTH).status_code == 200
    assert client.get(url).status_code == 401


def test_health_and_unknown_path(client):
    assert client.get("/api/index?vpath=healthz").status_code == 200
    assert client.get("/api/index?vpath=nada", headers=AUTH).json()["path"] == "/nada"

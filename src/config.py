"""Carregamento, validação e gravação do config.yaml."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedSeq

Coord = Annotated[float, Field(ge=0.0, le=1.0)]
Point = tuple[Coord, Coord]
Slug = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]+$")]


class Strict(BaseModel):
    # Chave desconhecida é quase sempre erro de digitação: melhor falhar cedo.
    model_config = ConfigDict(extra="forbid")


class SiteConfig(Strict):
    store_id: str = "loja-01"
    timezone: str = "America/Sao_Paulo"
    daily_reset_time: str = "04:00"

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v

    @field_validator("daily_reset_time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", v):
            raise ValueError("use o formato HH:MM")
        return v


class StorageConfig(Strict):
    database_path: str = "data/store.db"
    retention_days: int = Field(90, ge=1)


class ModelConfig(Strict):
    weights: str = "models/yolo11n.pt"
    backend: Literal["auto", "openvino", "pytorch"] = "auto"
    imgsz: int = Field(640, ge=160, le=1280)
    confidence: float = Field(0.15, gt=0, lt=1)


class PerformanceConfig(Strict):
    max_cpu_cores: int = Field(0, ge=0)
    low_priority: bool = True
    keep_awake: bool = True


class MotionConfig(Strict):
    """Economia de processador: sem movimento na imagem, analisa bem menos."""
    enabled: bool = True
    idle_fps: float = Field(1.0, ge=0.5, le=5)     # ritmo com a imagem parada
    min_area: float = Field(0.004, gt=0, le=0.5)   # fração da imagem que precisa mudar
    hold_s: float = Field(3.0, ge=0.5)             # segue no ritmo normal após o movimento
    # Só olha movimento perto da linha e das zonas: ignora rua/corredor no resto da imagem.
    near_only: bool = True
    margin: float = Field(0.08, ge=0, le=0.5)      # folga em volta, em fração da imagem


class CountingConfig(Strict):
    dead_band: float = Field(0.02, ge=0, le=0.3)
    min_frames: int = Field(2, ge=1, le=10)
    # Acima de 0 descarta também o retorno rápido (saiu e voltou), desbalanceando a
    # contagem. A faixa morta e o min_frames já seguram a oscilação.
    cooldown_s: float = Field(0.0, ge=0)
    # A saída só vale se o mesmo ID não voltar nesse prazo: quem fica junto da porta, ou é
    # encoberto por um móvel, não vira uma saída seguida de nova entrada. 0 desliga.
    return_s: float = Field(20.0, ge=0, le=300)
    # Diagnóstico: guarda uma foto de cada passagem pela linha em data/cruzamentos.
    # São imagens de pessoas: ligue só para conferir e apague depois.
    snapshots: bool = False
    snapshots_days: int = Field(2, ge=1, le=30)


class StaffConfig(Strict):
    """Funcionários reconhecidos pela cor do uniforme (HSV do OpenCV: matiz 0-179)."""
    enabled: bool = False
    hue_min: int = Field(122, ge=0, le=179)   # roxo / lilás
    hue_max: int = Field(160, ge=0, le=179)
    sat_min: int = Field(40, ge=0, le=255)    # lilás é claro: saturação baixa
    val_min: int = Field(50, ge=0, le=255)
    min_fraction: float = Field(0.25, gt=0, le=1)  # fração do tronco nessa cor


class SyncConfig(Strict):
    enabled: bool = False
    format: Literal["totals", "events", "report"] = "totals"
    # format=report: horários (locais) em que o relatório do dia é enviado. O último é o
    # fechamento; se o computador estiver desligado, sai quando ele ligar.
    send_times: list[str] = Field(["15:00", "22:15"], min_length=1, max_length=24)
    heartbeat_s: float = Field(900, ge=30)
    url: str = ""
    token: str = ""
    batch_size: int = Field(100, ge=1, le=1000)
    interval_s: float = Field(15, ge=1)
    timeout_s: float = Field(10, ge=1)

    @model_validator(mode="after")
    def _url(self):
        for text in self.send_times:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", text):
                raise ValueError(f"sync.send_times: '{text}' não é um horário HH:MM")
        if self.enabled and not self.url.startswith(("http://", "https://")):
            raise ValueError("sync.enabled=true exige sync.url http(s)")
        return self


class CloudConfig(Strict):
    """Painel hospedado (pasta cloud/)."""
    enabled: bool = False
    url: str = ""
    token: str = ""
    interval_s: float = Field(15, ge=5)
    heartbeat_s: float = Field(600, ge=60)
    timeout_s: float = Field(15, ge=1)
    # Envia a foto de cada entrada/saída ao painel e apaga a cópia local depois de confirmada.
    # São imagens de clientes saindo da loja para a internet: ligue só se quiser isso.
    photos: bool = False

    @model_validator(mode="after")
    def _complete(self):
        if self.enabled and not (self.url.startswith(("https://", "http://127.0.0.1"))
                                 and self.token):
            raise ValueError("cloud.enabled=true exige cloud.url https e cloud.token")
        return self


class DashboardConfig(Strict):
    enabled: bool = True  # painel local
    host: str = "0.0.0.0"
    port: int = Field(8080, ge=1, le=65535)
    username: str = "admin"
    password: str = ""
    debug_stream: bool = False


class LineConfig(Strict):
    start: Point
    end: Point
    inside_point: Point

    @model_validator(mode="after")
    def _geometry(self):
        (x1, y1), (x2, y2), (px, py) = self.start, self.end, self.inside_point
        length = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
        if length < 0.02:
            raise ValueError("linha curta demais")
        if abs((x2 - x1) * (py - y1) - (y2 - y1) * (px - x1)) / length < 0.01:
            raise ValueError("inside_point está em cima da linha")
        return self


class ZoneConfig(Strict):
    id: Slug
    name: str = ""
    points: list[Point] = Field(min_length=3)
    min_dwell_s: float = Field(3.0, ge=0)
    exit_grace_s: float = Field(2.0, ge=0)
    staff: bool = False  # zona de equipe (ex.: atrás do caixa): quem fica nela é funcionário
    # Certeza mínima para considerar alguém presente numa zona de equipe. É menor que a do
    # rastreamento porque atrás do balcão a pessoa aparece só em parte.
    presence_confidence: float = Field(0.2, ge=0.05, le=0.9)
    street: bool = False  # zona fora da loja (corredor/calçada): conta quem passa na frente
    # Atrás de um balcão os pés não aparecem: use "center". None = o da câmera.
    anchor: Literal["bottom_center", "center"] | None = None

    @model_validator(mode="after")
    def _one_role(self):
        if self.staff and self.street:
            raise ValueError(f"zona '{self.id}': use staff ou street, não os dois")
        return self


class CameraConfig(Strict):
    id: Slug
    name: str = ""
    enabled: bool = True
    ip: str = ""
    username: str = "admin"
    password: str = ""
    subtype: Literal[0, 1] = 1
    url: str | None = None  # substitui o RTSP montado (testes, outra câmera)
    target_fps: float = Field(5, ge=0.5, le=30)
    priority: int = Field(1, ge=1, le=10)
    anchor: Literal["bottom_center", "center"] = "bottom_center"
    line: LineConfig | None = None
    zones: list[ZoneConfig] = []

    @model_validator(mode="after")
    def _source(self):
        if not self.url and not self.ip:
            raise ValueError(f"câmera '{self.id}': informe ip ou url")
        if len({z.id for z in self.zones}) != len(self.zones):
            raise ValueError(f"câmera '{self.id}': ids de zona repetidos")
        return self

    @property
    def source(self) -> str:
        if self.url:
            return self.url
        return (
            f"rtsp://{quote(self.username, safe='')}:{quote(self.password, safe='')}"
            f"@{self.ip}:554/cam/realmonitor?channel=1&subtype={self.subtype}"
        )


class AppConfig(Strict):
    site: SiteConfig = SiteConfig()
    storage: StorageConfig = StorageConfig()
    model: ModelConfig = ModelConfig()
    performance: PerformanceConfig = PerformanceConfig()
    counting: CountingConfig = CountingConfig()
    motion: MotionConfig = MotionConfig()
    staff: StaffConfig = StaffConfig()
    sync: SyncConfig = SyncConfig()
    cloud: CloudConfig = CloudConfig()
    dashboard: DashboardConfig = DashboardConfig()
    cameras: list[CameraConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _ids(self):
        if len({c.id for c in self.cameras}) != len(self.cameras):
            raise ValueError("ids de câmera repetidos")
        return self


def _expand_env(value):
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, str):
        # Só ${VAR}: um "$" solto em senha fica intacto.
        return re.sub(r"\$\{(\w+)\}", lambda m: os.environ.get(m.group(1), ""), value)
    return value


def load_config(path: str | Path) -> AppConfig:
    with open(path, encoding="utf-8-sig") as fh:  # -sig: Bloco de Notas do Windows
        return AppConfig.model_validate(_expand_env(yaml.safe_load(fh) or {}))


def _flow(points) -> CommentedSeq:
    seq = CommentedSeq([round(float(v), 4) for v in points])
    seq.fa.set_flow_style()
    return seq


def save_geometry(path: str | Path, camera_id: str, line: dict | None = None,
                  zone: dict | None = None) -> None:
    """Grava linha e/ou zona preservando comentários; só substitui se continuar válido."""
    path = Path(path)
    ryaml = YAML()
    ryaml.preserve_quotes = True
    ryaml.width = 4096
    ryaml.indent(mapping=2, sequence=4, offset=2)
    doc = ryaml.load(path.read_text(encoding="utf-8-sig"))
    cam = next((c for c in doc["cameras"] if c["id"] == camera_id), None)
    if cam is None:
        raise KeyError(f"câmera '{camera_id}' não existe em {path}")

    if line is not None:
        cam["line"] = {k: _flow(line[k]) for k in ("start", "end", "inside_point")}
    if zone is not None:
        points = CommentedSeq([_flow(p) for p in zone["points"]])
        points.fa.set_flow_style()
        zones = cam.get("zones")
        if not zones:
            zones = cam["zones"] = CommentedSeq()
        zones.fa.set_block_style()
        existing = next((z for z in zones if z["id"] == zone["id"]), None)
        if existing is None:
            existing = {"id": zone["id"], "name": zone.get("name") or zone["id"],
                        "points": points, "min_dwell_s": 3, "exit_grace_s": 2}
            zones.append(existing)
            existing = zones[-1]
        existing["points"] = points
        if zone.get("street"):
            # Quem passa fica pouco tempo na imagem.
            existing.update({"street": True, "min_dwell_s": 1, "exit_grace_s": 2})
        if zone.get("staff"):
            existing.update({"staff": True, "anchor": "center",
                             "min_dwell_s": 5, "exit_grace_s": 10})

    tmp = path.with_suffix(".yaml.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        ryaml.dump(doc, fh)
    try:
        load_config(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)

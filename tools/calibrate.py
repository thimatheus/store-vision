"""Desenha a linha de entrada e as zonas sobre um frame da câmera e salva no config.yaml.

  python tools/calibrate.py --camera porta           (janela)
  python tools/calibrate.py --camera porta --web     (pelo navegador)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.camera_stream import RTSPStreamReader, mask_url  # noqa: E402
import cv2  # noqa: E402
from src.config import load_config, save_geometry  # noqa: E402

WINDOW = "calibracao"


def grab_frame(url: str, timeout: float = 20.0):
    reader = RTSPStreamReader("calibracao", url).start()
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame = reader.latest()
            if frame is not None and frame.seq >= 5:  # os primeiros podem vir borrados
                return frame.image
            time.sleep(0.05)
        return reader.latest().image if reader.latest() else None
    finally:
        reader.stop()


def normalize(points, width, height):
    return [[round(min(max(x / width, 0), 1), 4), round(min(max(y / height, 0), 1), 4)]
            for x, y in points]


def run_window(image, config_path: Path, camera_id: str, staff: bool = False,
               street: bool = False) -> None:
    height, width = image.shape[:2]
    # Ampliar o stream extra (pequeno) e nunca passar do tamanho da tela.
    scale = min(1280 / width, 720 / height)
    view = cv2.resize(image, None, fx=scale, fy=scale)
    vh, vw = view.shape[:2]
    mode, points, message = "linha", [], ""
    saved: list[tuple[str, list]] = []

    def on_mouse(event, x, y, *_):
        if event == cv2.EVENT_LBUTTONDOWN and not (mode == "linha" and len(points) >= 3):
            points.append((x, y))
        elif event == cv2.EVENT_RBUTTONDOWN and points:
            points.pop()

    try:
        cv2.namedWindow(WINDOW)
    except cv2.error:
        sys.exit("Esta instalação do OpenCV não abre janelas. Use --web.")
    cv2.setMouseCallback(WINDOW, on_mouse)

    while True:
        canvas = view.copy()
        for name, shape in saved:
            cv2.polylines(canvas, [__import__("numpy").array(shape)], name == "zona", (120, 120, 120), 2)
        if mode == "linha":
            if len(points) >= 2:
                cv2.line(canvas, points[0], points[1], (0, 255, 255), 2)
            if len(points) == 3:
                middle = ((points[0][0] + points[1][0]) // 2, (points[0][1] + points[1][1]) // 2)
                cv2.arrowedLine(canvas, middle, points[2], (0, 255, 0), 2)
            steps = ["1) clique no inicio da linha", "2) clique no fim da linha",
                     "3) clique DENTRO da loja", "S = salvar linha"]
            hint = steps[min(len(points), 3)]
        else:
            if len(points) >= 2:
                cv2.polylines(canvas, [__import__("numpy").array(points)], len(points) > 2,
                              (255, 160, 0), 2)
            hint = "clique os cantos da zona; S = salvar (minimo 3)"
        for p in points:
            cv2.circle(canvas, p, 5, (0, 0, 255), -1)
        for i, text in enumerate([f"[{mode}] {hint}",
                                  "L=linha Z=zona C=limpar U=desfazer Q=sair", message]):
            origin = (10, 24 + 24 * i)
            cv2.putText(canvas, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 0), 4)
            cv2.putText(canvas, text, origin, cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
        cv2.imshow(WINDOW, canvas)
        key = cv2.waitKey(20) & 0xFF
        if key in (ord("q"), 27) or cv2.getWindowProperty(WINDOW, cv2.WND_PROP_VISIBLE) < 1:
            break
        if key == ord("l"):
            mode, points, message = "linha", [], ""
        elif key == ord("z"):
            mode, points, message = "zona", [], ""
        elif key == ord("c"):
            points.clear()
        elif key == ord("u") and points:
            points.pop()
        elif key == ord("s"):
            try:
                if mode == "linha" and len(points) == 3:
                    a, b, inside = normalize(points, vw, vh)
                    save_geometry(config_path, camera_id,
                                  line={"start": a, "end": b, "inside_point": inside})
                    saved.append(("linha", points[:2]))
                elif mode == "zona" and len(points) >= 3:
                    zone_id = input("Nome curto da zona (ex.: fila, vitrine): ").strip()
                    zone_id = re.sub(r"[^A-Za-z0-9_-]+", "-", zone_id) or "zona"
                    save_geometry(config_path, camera_id, zone={
                        "id": zone_id, "points": normalize(points, vw, vh),
                        "staff": staff, "street": street})
                    saved.append(("zona", list(points)))
                else:
                    message = "faltam pontos"
                    continue
                points.clear()
                message = "salvo no config.yaml"
                print(message)
            except Exception as exc:
                message = "erro ao salvar (veja o terminal)"
                print(f"erro: {exc}")
    cv2.destroyAllWindows()


PAGE = """<!doctype html><html lang="pt-BR"><meta charset="utf-8"><title>Calibração</title>
<style>body{font:15px system-ui;margin:16px}canvas{max-width:100%;border:1px solid #999;cursor:crosshair}
button,input{font:inherit;padding:4px 10px;margin:0 4px 8px 0}</style>
<h3>Calibração: __CAMERA__</h3>
<div><button id="bline">Linha de entrada</button><button id="bzone">Zona</button>
<input id="zid" placeholder="nome da zona" hidden><button id="undo">Desfazer</button><button id="save">Salvar</button></div>
<p id="hint"></p><canvas id="c"></canvas><p id="msg" role="status"></p>
<script>
const c=document.getElementById('c'),g=c.getContext('2d'),img=new Image(),$=i=>document.getElementById(i);
let mode='line',pts=[];
function draw(){g.drawImage(img,0,0);const s=Math.max(2,c.width/320);g.lineWidth=s;g.strokeStyle='#ff0';
 if(pts.length>1){g.beginPath();g.moveTo(...pts[0]);
  if(mode==='line'){g.lineTo(...pts[1]);g.stroke();if(pts[2]){g.strokeStyle='#0f0';g.beginPath();
    g.moveTo((pts[0][0]+pts[1][0])/2,(pts[0][1]+pts[1][1])/2);g.lineTo(...pts[2]);g.stroke();}}
  else{pts.slice(1).forEach(p=>g.lineTo(...p));g.closePath();g.stroke();}}
 g.fillStyle='#f00';pts.forEach(p=>{g.beginPath();g.arc(p[0],p[1],s*2,0,7);g.fill();});
 $('hint').textContent=mode==='line'?['Clique no início da linha','Clique no fim da linha','Clique num ponto DENTRO da loja','Clique em Salvar'][pts.length]
   :'Clique os cantos da zona (mínimo 3) e depois Salvar';}
function set(m){mode=m;pts=[];$('zid').hidden=m!=='zone';$('msg').textContent='';draw();}
c.onclick=e=>{const r=c.getBoundingClientRect();if(mode==='line'&&pts.length>=3)return;
 pts.push([(e.clientX-r.left)*c.width/r.width,(e.clientY-r.top)*c.height/r.height]);draw();};
$('bline').onclick=()=>set('line');$('bzone').onclick=()=>set('zone');
$('undo').onclick=()=>{pts.pop();draw();};
$('save').onclick=async()=>{if(pts.length<3){$('msg').textContent='Faltam pontos.';return;}
 const res=await fetch('/save',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({mode,zone_id:$('zid').value,points:pts.map(p=>[p[0]/c.width,p[1]/c.height])})});
 $('msg').textContent=await res.text();if(res.ok){pts=[];draw();}};
img.onload=()=>{c.width=img.width;c.height=img.height;draw();};img.src='/frame.jpg';
</script></html>"""


def make_server(image, config_path: Path, camera_id: str, host: str, port: int,
                staff: bool = False, street: bool = False):
    ok, jpeg = cv2.imencode(".jpg", image)
    assert ok

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code, kind, body: bytes):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self._reply(200, "text/html; charset=utf-8",
                            PAGE.replace("__CAMERA__", camera_id).encode())
            elif self.path == "/frame.jpg":
                self._reply(200, "image/jpeg", jpeg.tobytes())
            else:
                self._reply(404, "text/plain", b"nao encontrado")

        def do_POST(self):
            # Exigir JSON impede formulários de outros sites (CSRF).
            if self.path != "/save" or self.headers.get("Content-Type") != "application/json":
                return self._reply(400, "text/plain", b"pedido invalido")
            try:
                body = json.loads(self.rfile.read(min(int(self.headers["Content-Length"]), 65536)))
                pts = [[round(min(max(float(x), 0), 1), 4), round(min(max(float(y), 0), 1), 4)]
                       for x, y in body["points"]]
                if body["mode"] == "line":
                    a, b, inside = pts
                    save_geometry(config_path, camera_id,
                                  line={"start": a, "end": b, "inside_point": inside})
                else:
                    zone_id = re.sub(r"[^A-Za-z0-9_-]+", "-", body.get("zone_id") or "") or "zona"
                    save_geometry(config_path, camera_id,
                                  zone={"id": zone_id, "points": pts, "staff": staff,
                                        "street": street})
            except Exception as exc:
                return self._reply(400, "text/plain; charset=utf-8", f"Erro: {exc}".encode())
            self._reply(200, "text/plain; charset=utf-8", "Salvo no config.yaml.".encode())

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--camera", required=True, help="id da câmera no config.yaml")
    parser.add_argument("--config", default=ROOT / "config" / "config.yaml", type=Path)
    parser.add_argument("--image", type=Path, help="usar uma foto em vez da câmera")
    parser.add_argument("--web", action="store_true", help="calibrar pelo navegador")
    parser.add_argument("--equipe", action="store_true",
                        help="as zonas salvas são de equipe (ex.: atrás do caixa)")
    parser.add_argument("--vitrine", action="store_true",
                        help="as zonas salvas são do lado de fora, para contar quem passa")
    parser.add_argument("--host", default="127.0.0.1",
                        help="use 0.0.0.0 só em rede confiável (não há senha)")
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()

    cfg = load_config(args.config)
    cam = next((c for c in cfg.cameras if c.id == args.camera), None)
    if cam is None:
        sys.exit(f"câmera '{args.camera}' não existe. Disponíveis: "
                 + ", ".join(c.id for c in cfg.cameras))
    if args.image:
        image = cv2.imread(str(args.image))
    else:
        print(f"conectando em {mask_url(cam.source)} ...")
        image = grab_frame(cam.source)
    if image is None:
        sys.exit("não consegui obter imagem. Confira IP, senha e se o RTSP responde (tente no VLC).")

    if not args.web:
        run_window(image, args.config, args.camera, args.equipe, args.vitrine)
        return
    server = make_server(image, args.config, args.camera, args.host, args.port, args.equipe, args.vitrine)
    print(f"abra http://127.0.0.1:{args.port}  (Ctrl+C para sair)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

# Para Linux. No Windows do caixa, use scripts/instalar.ps1 (sem Docker).
FROM python:3.11-slim

# Índice do PyTorch só-CPU: imagem vários GB menor que a do PyPI.
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 YOLO_AUTOINSTALL=False YOLO_CONFIG_DIR=/app/data/ultralytics
WORKDIR /app
RUN pip install torch torchvision --index-url ${TORCH_INDEX}
COPY requirements.txt .
RUN pip install -r requirements.txt \
    && pip uninstall -y opencv-python \
    && pip install --force-reinstall --no-deps "opencv-python-headless>=4.9,<5"
COPY main.py ./
COPY src ./src
COPY cloud ./cloud
COPY tools ./tools

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s \
  CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('DASHBOARD_PORT','8080'), timeout=4)"
CMD ["python", "main.py"]

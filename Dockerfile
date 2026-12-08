# brandvault AI 服务（I2）。只支持单进程：--workers 1（见 ADR-001）。
FROM python:3.11-slim

ARG WITH_WHISPER=0
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    BRANDVAULT_DB=/data/brandvault.db BRANDVAULT_OBJECT_ROOT=/data/objects

# ffmpeg：探测 / 取帧；libgl1、libglib2.0-0：scenedetect 硬依赖的 opencv-python 运行时需要
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements-api.txt requirements-adapters.txt requirements-whisper.txt ./
RUN pip install -r requirements-api.txt -r requirements-adapters.txt \
    && if [ "$WITH_WHISPER" = "1" ]; then pip install -r requirements-whisper.txt; fi

COPY brandvault ./brandvault
COPY brandvault_adapters ./brandvault_adapters
COPY brandvault_api ./brandvault_api

RUN useradd -r -u 10001 app && mkdir -p /data && chown app /data
USER app
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz',timeout=3).status==200 else 1)"
CMD ["uvicorn", "brandvault_api.app:app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]

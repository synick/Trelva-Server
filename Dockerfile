# pico-dash: web replica of the Simarine Pico display.
#
# Run with host networking (see docker-compose.yml): the Pico broadcasts its
# readings over UDP on the local network, and broadcasts don't cross Docker's
# bridge NAT.
# The base is pinned to one build (Python 3.12.16 on Debian trixie, amd64 and
# arm64), so an update only downloads the layers that changed: usually under
# 1 MB, instead of the whole ~43 MB base each time Docker Hub rebuilds
# python:3.12-slim. To move to a newer base (for security fixes), take the
# digest from `docker buildx imagetools inspect python:3.12-slim` and replace
# it here; Controllers then download the new base once.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY main.py ./
COPY backend ./backend
COPY commands ./commands
COPY frontend ./frontend
COPY tools ./tools

RUN useradd --system --uid 10001 --home /app pico \
    && mkdir -p /data && chown pico /data
USER pico
VOLUME ["/data"]

EXPOSE 8080
# Set by the image build (git commit and date); shown on the System screen.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/api/health', timeout=4)"

CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]

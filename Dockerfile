# pico-dash: web replica of the Simarine Pico display.
#
# Run with host networking (see docker-compose.yml): the Pico broadcasts its
# readings over UDP on the local network, and broadcasts don't cross Docker's
# bridge NAT.
FROM python:3.12-slim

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

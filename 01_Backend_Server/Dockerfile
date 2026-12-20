FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg curl unzip ca-certificates \
    && curl -fsSL https://rclone.org/install.sh | bash \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY 01_Backend_Server/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt

COPY 01_Backend_Server/ /app/backend/
COPY 02_Frontend_Student_And_Android_Admin/ /app/frontend/

RUN chmod +x /app/backend/entrypoint.sh

ENV PORT=8000 \
    RCLONE_REMOTE=drive \
    DB_PATH=/app/data/app_licenses.db

EXPOSE 8000

ENTRYPOINT ["/app/backend/entrypoint.sh"]

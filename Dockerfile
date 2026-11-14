FROM ghcr.io/tgdrive/rclone:latest AS rclone

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DENO_INSTALL="/root/.deno"
ENV PATH="$DENO_INSTALL/bin:$PATH"

WORKDIR /app

COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        ffmpeg \
        curl \
        unzip \
        nodejs \
    && curl -fsSL https://deno.land/install.sh | sh \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir spotdl yt-dlp

COPY bot.py .
COPY spotbot ./spotbot

CMD ["python", "bot.py"]
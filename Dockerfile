# Sofía's cloud backup body — same code, different .env (Flavor 1).
# Build:  docker build -t sofia .
# Run:    docker compose up -d   (see docker-compose.yml)
FROM python:3.13-slim

# ffmpeg: phone audio + Telegram voice-note conversion · curl: health checks
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sofia/ sofia/
COPY business.json .

# Bookings/messages live on a mounted volume, never in the image
ENV SOFIA_PORT=8010 \
    SOFIA_HOST=0.0.0.0
EXPOSE 8010
VOLUME ["/app/data"]

HEALTHCHECK --interval=60s --timeout=5s \
    CMD curl -sf http://127.0.0.1:8010/ || exit 1

CMD ["python", "-m", "sofia.server"]

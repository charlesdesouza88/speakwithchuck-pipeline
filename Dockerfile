FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo \
    REEL_SPEED=0.85 \
    REELS_OUT=/app/out \
    REELS_THUMBS=/app/thumbs \
    REELS_WORK=/app/work \
    INTER_FONT_DIR=/usr/share/fonts/opentype/inter

# System dependencies: ffmpeg, ffprobe, timezone data, curl/unzip for Inter OTF fonts
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      tzdata \
      curl \
      unzip \
      ca-certificates \
    && mkdir -p /usr/share/fonts/opentype/inter \
    && curl -fsSL -o /tmp/Inter-4.1.zip https://github.com/rsms/inter/releases/download/v4.1/Inter-4.1.zip \
    && unzip -j -o /tmp/Inter-4.1.zip "extras/otf/Inter-*.otf" -d /usr/share/fonts/opentype/inter \
    && rm -f /tmp/Inter-4.1.zip \
    && apt-get purge -y --auto-remove curl unzip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

COPY kit/ ./kit/
COPY pipeline/ ./pipeline/
COPY data/ ./data/
COPY examples/ ./examples/

RUN mkdir -p /app/out /app/thumbs /app/work

ENTRYPOINT ["python", "-m", "pipeline"]
CMD ["run"]

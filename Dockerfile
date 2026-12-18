FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONHASHSEED=random \
    MALLOC_ARENA_MAX=2 \
    PORT=10000 \
    DB_PATH=/data/state.db

WORKDIR /app

# lameenc: in-process MP3 encoding for voice replies, so the image needs no
# ffmpeg. Pinned; a manylinux wheel exists for cp312, so no compiler is needed.
RUN pip install --no-cache-dir lameenc==1.9.0

# tzdata so the bot knows the real Cairo time (Egypt observes DST again).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 sanad \
    && mkdir -p /data \
    && chown -R sanad:sanad /data /app
USER sanad

COPY app.py ./

EXPOSE 10000
CMD ["python", "app.py"]

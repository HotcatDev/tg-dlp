
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# FFmpeg is required for media processing.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
        ffmpeg \
        ca-certificates && \
    rm -rf /var/lib/apt/lists/*

# Install Python dependencies.
COPY requirements.txt .
RUN python -m pip install --upgrade pip && \
    pip install -r requirements.txt

# Create an unprivileged user.
RUN useradd --create-home --uid 10001 app && \
    mkdir -p /app/data /app/logs /app/temp && \
    chown -R app:app /app

COPY --chown=app:app . .

USER app

CMD ["python", "main.py"]


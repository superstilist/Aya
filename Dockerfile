FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# ca-certificates covers HTTPS providers; ffmpeg covers media processing;
# fonts-dejavu-core gives image_text real Cyrillic glyphs (no tofu boxes).
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
    ca-certificates ffmpeg fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN grep -vE '^(tdjson|ntgcalls|rlottie-python)' requirements.txt > /tmp/requirements.aya.txt \
 && pip install --no-cache-dir --default-timeout=120 --retries 5 -r /tmp/requirements.aya.txt \
 && rm -f /tmp/requirements.aya.txt

COPY . .

RUN mkdir -p /app/data

EXPOSE 8081

CMD ["python", "main.py"]

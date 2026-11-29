FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MINDMAP_BROWSER_NO_SANDBOX=true \
    HF_HOME=/opt/hamyar-hf \
    HF_HUB_OFFLINE=1 \
    HAMYAR_HOME=/app \
    HAMYAR_DATA_DIR=/data \
    MESSAGES_DB_FILE=/data/messages.db \
    RESULT_DIAGRAM_CACHE_DIR=/data/result_diagrams

RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium chromium-sandbox fonts-noto-core ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY assets/fonts/BNazanin.ttf assets/fonts/BNazaninBold.ttf /usr/local/share/fonts/b-nazanin/
RUN chmod 644 /usr/local/share/fonts/b-nazanin/*.ttf && fc-cache -f /usr/local/share/fonts/b-nazanin
COPY assets/fonts/BTitrBold.ttf /usr/local/share/fonts/b-titr/
RUN chmod 644 /usr/local/share/fonts/b-titr/*.ttf && fc-cache -f /usr/local/share/fonts/b-titr
COPY requirements/ ./requirements/
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu 'torch>=2.7,<3' \
    && pip install --no-cache-dir -r requirements/server.txt

RUN mkdir -p "$HF_HOME" \
    && HF_HUB_OFFLINE=0 python -c "from transformers import AutoTokenizer, AutoModelForTokenClassification; m='HooshvareLab/bert-fa-base-uncased-ner-peyma'; AutoTokenizer.from_pretrained(m); AutoModelForTokenClassification.from_pretrained(m)"

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin botuser \
    && chown -R botuser:botuser /app "$HF_HOME"

COPY --chown=botuser:botuser pyproject.toml ./
COPY --chown=botuser:botuser src/ ./src/
COPY --chown=botuser:botuser config/transcribe_only_groups.txt ./config/transcribe_only_groups.txt
RUN pip install --no-cache-dir --no-deps . \
    && mkdir -p /data/sessions /app/logs \
    && chown -R botuser:botuser /data /app/logs

USER botuser
CMD ["python", "-m", "hamyar_bot", "bot"]

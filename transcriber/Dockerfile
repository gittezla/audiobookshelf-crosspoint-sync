# The Whisper model is baked into the image, so the running container needs no internet.
FROM python:3.12-slim
ARG WHISPER_MODEL=base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HF_HUB_DISABLE_TELEMETRY=1
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt
RUN python -c "from huggingface_hub import snapshot_download as s; s('Systran/faster-whisper-${WHISPER_MODEL}', local_dir='/model', allow_patterns=['config.json', 'model.bin', 'tokenizer.json', 'vocabulary.*', 'preprocessor_config.json'])" \
 && chmod -R a+rX /model
ENV WHISPER_MODEL=${WHISPER_MODEL} HF_HUB_OFFLINE=1
COPY transcriber.py /app/transcriber.py
USER 10001:10001
HEALTHCHECK --interval=60s --timeout=15s --retries=5 --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8798/healthz', timeout=8)"
CMD ["python", "/app/transcriber.py"]

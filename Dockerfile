FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --no-create-home app
# Every Python module (tests are left out by .dockerignore), so a new module is never forgotten.
COPY *.py maps.json ./
COPY static ./static
# SQLite is only used when DATABASE_URL is not set.
RUN mkdir /data && chown app /data
ENV OILTOFLY_DB=/data/oiltofly_v4.db WEB_CONCURRENCY=2
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2)"
# Gunicorn runs WEB_CONCURRENCY server processes. (Uvicorn's own --workers mode adds ~40 ms to every reply.)
# --forwarded-allow-ips: trust the proxy's client address. Never expose port 8000 to the internet directly.
CMD ["gunicorn", "server:app", "-k", "uvicorn_worker.UvicornWorker", "-b", "0.0.0.0:8000", \
     "--forwarded-allow-ips", "*", "--worker-tmp-dir", "/dev/shm", "--no-control-socket"]

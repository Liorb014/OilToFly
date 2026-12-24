FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --no-create-home app
# Every Python module (tests are left out by .dockerignore), so a new module is never forgotten.
COPY *.py maps.json ./
COPY static ./static
COPY loading ./loading
# SQLite is only used when DATABASE_URL is not set.
RUN mkdir /data && chown app /data
ENV OILTOFLY_DB=/data/oiltofly_v4.db WEB_CONCURRENCY=2
# The proxies whose X-Forwarded-For entries the game believes. The rate limits count each player by address, and a
# player can put any address in that header. Every proxy adds the address it got the request from at the end, so the
# game reads the header from the right, skips these proxies and counts the first address that isn't one of them.
# Private networks: Render's own proxies, Caddy in compose.yaml. Then Cloudflare (https://www.cloudflare.com/ips/),
# which is in front of Render: there the header is "what the player wrote, player, Cloudflare, Render".
# Behind another proxy, set this to that proxy's addresses (DEPLOY.md, "Players' addresses").
ENV FORWARDED_ALLOW_IPS="127.0.0.0/8,::1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10,fc00::/7,\
173.245.48.0/20,103.21.244.0/22,103.22.200.0/22,103.31.4.0/22,141.101.64.0/18,108.162.192.0/18,190.93.240.0/20,\
188.114.96.0/20,197.234.240.0/22,198.41.128.0/17,162.158.0.0/15,104.16.0.0/13,104.24.0.0/14,172.64.0.0/13,\
131.0.72.0/22,2400:cb00::/32,2606:4700::/32,2803:f800::/32,2405:b500::/32,2405:8100::/32,2a06:98c0::/29,2c0f:f248::/32"
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=2)"
# Gunicorn runs WEB_CONCURRENCY server processes. (Uvicorn's own --workers mode adds ~40 ms to every reply.)
# It reads FORWARDED_ALLOW_IPS by itself. Never expose port 8000 to the internet directly: only a proxy should reach it.
# --keep-alive 75: keep a player's connection open between checks (every 2-4 s, 15 s in a hidden tab). With
# gunicorn's 2 s the server often closed it just as the next check was sent, and that check failed.
CMD ["gunicorn", "server:app", "-k", "uvicorn_worker.UvicornWorker", "-b", "0.0.0.0:8000", \
     "--keep-alive", "75", \
     "--worker-tmp-dir", "/dev/shm", "--no-control-socket"]

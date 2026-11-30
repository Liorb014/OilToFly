# Putting OilToFly online

Start with **Option A**. Move to Kubernetes only when one server is no longer enough.

## What you need
- A domain name (for example `oiltofly.example.com`).
- A Linux server from any cloud provider. 2 CPUs and 4 GB memory is a sensible start.
- The code in a GitHub repository.

## Option A: one server with Docker Compose
1. At your domain provider, add an **A record** pointing your domain to the server's IP address.
2. In the server's firewall open ports 22, 80 and 443 only.
3. Install Docker Engine with the Compose plugin: https://docs.docker.com/engine/install/
4. Get the code and configure it:

       git clone https://github.com/Liorb014/OilToFly.git
       cd OilToFly
       cp .env.example .env
       openssl rand -hex 24        # use the result as POSTGRES_PASSWORD
       nano .env                   # set DOMAIN and POSTGRES_PASSWORD

5. Start: `docker compose up -d --build`
6. Check: `docker compose ps`, then open `https://YOUR-DOMAIN`.

Logs: `docker compose logs -f app`. Update: `git pull && docker compose up -d --build`.

### Backups
A backup is written to `./backups` daily and kept 14 days. **Copy them off the server too.**
Restore (this replaces the current data):

    docker compose stop app
    docker compose exec -T db pg_restore -U oiltofly -d oiltofly --clean --if-exists < backups/FILE.dump
    docker compose start app

## Option B: Kubernetes
Needs: a cluster, `kubectl`, [Traefik](https://doc.traefik.io/traefik/getting-started/install-traefik/),
[cert-manager](https://cert-manager.io/docs/installation/) and metrics-server (for autoscaling).
These files do not use ingress-nginx, which was retired in March 2026.

1. Push to the `main` branch. GitHub Actions tests the code and publishes the image to `ghcr.io`.
   The image is private at first: make the package public, or add an `imagePullSecrets` entry.
2. Put your domain and email in `k8s/ingress.yaml`.
3. Create the namespace and passwords (never commit them):

       kubectl create namespace oiltofly
       PW=$(openssl rand -hex 24)
       kubectl -n oiltofly create secret generic oiltofly-secrets \
         --from-literal=POSTGRES_PASSWORD=$PW \
         --from-literal=DATABASE_URL=postgresql://oiltofly:$PW@postgres:5432/oiltofly

4. `kubectl apply -f k8s/`
5. Point your domain at Traefik's external IP.
6. Check: `kubectl -n oiltofly get pods,ingress,certificate`

Update after a new image: `kubectl -n oiltofly rollout restart deployment/oiltofly`.
Undo: `kubectl -n oiltofly rollout undo deployment/oiltofly` (with `latest` tags, set the image to an earlier
commit tag instead: `kubectl -n oiltofly set image deployment/oiltofly app=ghcr.io/liorb014/oiltofly:COMMIT`).

For a real launch use a managed PostgreSQL: skip `k8s/postgres.yaml` and put its address in `DATABASE_URL`.
So that rate limits see each player's real address, set Traefik's service to `externalTrafficPolicy: Local`.

## Capacity
Load test on a 2-CPU test machine (3-4 server processes plus PostgreSQL 16, the load tester on the same machine,
no network delay, no HTTPS):

| Simulated players | Requests per second | 99% answered within | Errors |
|---|---|---|---|
| 200 | 102 | 26 ms | 0 |
| 500 | 232 | 1.2 s | 0 |
| 1000 | 238 | 5.6 s | 1 |

So about 200 active players were smooth and 500 or more were slow on that machine. Measure your own:

    pip install httpx
    python scripts/loadtest.py http://YOUR-TEST-SERVER --tables 100

Use a test server with the high limits shown at the top of that script, not the live one.

## Before inviting a crowd
- [ ] HTTPS works and port 8000 and the database are not reachable from the internet
- [ ] A backup was restored successfully once
- [ ] Something alerts you when `https://YOUR-DOMAIN/readyz` stops answering (any uptime monitor)
- [ ] Load test run on the real server size
- [ ] A privacy notice: you store usernames and countries

## Known limits
- No passwords or account recovery. Players who clear their browser lose their account.
- A player who leaves stalls their game (no turn timer).
- No way to ban players or filter offensive usernames.
- Old games are never deleted.
- Rate limits are counted per server process, so the real limit is higher with more processes.
- No database migration tool yet: a future change to the tables needs one.

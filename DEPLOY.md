# Putting OilToFly online

One server with Docker Compose is the supported setup. See "Bigger than one server" for what is not ready yet.

## What you need
- A domain name (for example `oiltofly.example.com`).
- A Linux server from any cloud provider. 2 CPUs and 4 GB memory is a sensible start.
- The code in a GitHub repository.

## One server with Docker Compose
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

## Kubernetes on your computer (Docker Desktop)
The `k8s` folder runs OilToFly on the Kubernetes built into Docker Desktop: two copies of the game (pods) and
PostgreSQL, the game at http://localhost:8080. It's for trying things out on your own computer; players still use
the online server.

1. Docker Desktop: Settings > Kubernetes > Enable Kubernetes > Apply (one time; it downloads for a few minutes).
2. Start or update it (builds the image from this folder):

       powershell -ExecutionPolicy Bypass -File k8s\up.ps1

   A new version replaces the pods one at a time, and only after it answers `/readyz`. If it crashes on start,
   the script prints the crash, puts the previous version back and stops with an error; the old pods keep
   serving the whole time.
3. Watch the pods:

       powershell -ExecutionPolicy Bypass -File k8s\watch.ps1

   Every 5 seconds it shows each pod's state, whether it's ready, how many times it restarted and why it last
   crashed, plus recent warnings, and beeps when something needs a look. `-Once` checks once (exit code 1 on trouble).

Kubernetes restarts a crashed or stuck pod by itself (it checks `/healthz` every 10 seconds) and sends players
only to pods whose `/readyz` answers. To see what happened:

| What | Command |
|---|---|
| Pods, restarts | `kubectl -n oiltofly get pods` |
| Why a pod crashed | `kubectl -n oiltofly logs POD-NAME --previous` |
| Live logs of the game | `kubectl -n oiltofly logs -f deployment/oiltofly` |
| What Kubernetes did | `kubectl -n oiltofly get events --sort-by=.lastTimestamp` |
| Go back one version | `kubectl -n oiltofly rollout undo deployment/oiltofly` |
| Pause it (keeps the data) | `kubectl -n oiltofly scale deployment/oiltofly statefulset/db --replicas=0` |
| Remove it and its data | `kubectl delete namespace oiltofly` |

The database password is made once, at random, and kept only inside Kubernetes (Secret `oiltofly-db`).
There are no backups in this setup.

## The GitHub check
`.github/workflows/check.yml` runs on every push: the tests, then it builds the server image, starts it and
checks that it answers, and checks the Kubernetes files. A red X next to a commit on GitHub means that version
would break the game; the email from GitHub shows which step failed. If your host can wait for checks before
deploying (Render: Settings > Auto-Deploy > "After CI checks pass", where your plan offers it), a broken push
then never goes online.

## Bigger than one server
Not set up yet: Kubernetes in the cloud and a load-test script.
When one server is no longer enough, the usual next steps are a bigger server first (raise `WEB_CONCURRENCY`),
then a managed PostgreSQL (put its address in `DATABASE_URL`), then several app servers behind one proxy.
With several app servers, rate limits need a shared store (see Known limits).

## Capacity
Load test on a 2-CPU test machine (3-4 server processes plus PostgreSQL 16, the load tester on the same machine,
no network delay, no HTTPS):

| Simulated players | Requests per second | 99% answered within | Errors |
|---|---|---|---|
| 200 | 102 | 26 ms | 0 |
| 500 | 232 | 1.2 s | 0 |
| 1000 | 238 | 5.6 s | 1 |

So about 200 active players were smooth and 500 or more were slow on that machine. The load-test script used for
these numbers is not in this repository, so measure your own server with any HTTP load tool, against a test
server (raise `RATE_PER_SECOND` and `RATE_BURST` there), never the live one.

## Before inviting a crowd
- [ ] HTTPS works and port 8000 and the database are not reachable from the internet
- [ ] A backup was restored successfully once
- [ ] Something alerts you when `https://YOUR-DOMAIN/readyz` stops answering (any uptime monitor)
- [ ] Load test run on the real server size
- [ ] A privacy notice: you store usernames and countries

## Known limits
- No passwords or account recovery. Players who clear their browser lose their account.
- No way to ban players or filter offensive usernames.
- Old games are never deleted.
- Rate limits are counted per server process, so the real limit is higher with more processes.
- No database migration tool yet: a future change to the tables needs one.

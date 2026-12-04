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
   serving the whole time. A pod being replaced first spends 8 seconds sending its players' connections to
   the other pods (`preStop` in `k8s/app.yaml`), so an update doesn't cut off anyone's requests.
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
Not set up yet: Kubernetes in the cloud. To see how many players a setup can take, see Capacity below.
When one server is no longer enough, the usual next steps are a bigger server first (raise `WEB_CONCURRENCY`),
then a managed PostgreSQL (put its address in `DATABASE_URL`), then several app servers behind one proxy.
With several app servers, rate limits need a shared store (see Known limits).

## Capacity
`tools/loadtest.py` plays the game with hundreds of simulated players, each doing what the web page does: it
checks the game every 2 seconds (every 0.7 s while a bot is about to move), fetches the game when it changed,
checks for messages every 4th time and moves after a few seconds of thought. Tables have three people and a bot,
a third of the players have Premium and chat, and one in ten waits in the list of open games. That is about
**1 request per second per player**. Run it against Kubernetes on your computer (or the dev server), never the
live game:

    pip install -r requirements-dev.txt
    python tools/loadtest.py --players 100,250,500 --minutes 2

Results in December 2026 on Docker Desktop's Kubernetes as set up in `k8s/`: 2 game pods with 2 server
processes each and PostgreSQL 17, on a 12-CPU desktop that also ran the test, with no internet or HTTPS in between:

| Players | Requests per second | Half answered within | 99% answered within | A player's screen updated at least every (99%) | Server errors | Game servers CPU | Database CPU |
|---|---|---|---|---|---|---|---|
| 100 | 104 | 13 ms | 39 ms | 2.4 s | 0 | 0.8 cores | 0.3 cores |
| 250 | 249 | 25 ms | 0.7 s | 3.5 s | 0 | 3.1 cores | 0.9 cores |
| 500 | 269 | 1.0 s | 1.9 s | 6.4 s (once 9.2 s) | 0 | 5.1 cores | 1.2 cores |

What it showed:
- **Nothing crashed.** Too many players makes the game slow, not dead: the pods stayed under 200 MB and kept
  answering. (A few connections were closed at the moment they were reused, 5 out of 30,000 requests at 500
  players; browsers retry those on their own.)
- **The game servers' CPU runs out first.** Four server processes answered at most about 270 requests a second.
  At 500 players each screen updated every 4 seconds instead of 2, sometimes after 9. When 8 seconds pass without
  a check, the game shows the player as gone and the others wait for them, then a bot plays for them. That is
  what players would notice first. The database still had room.
- **Why a request costs so much (about 12 ms of CPU):** mostly trips to the database, not the game itself. One
  check of the game makes about 18 trips, and only 6 of them fetch anything. Every transaction also checks the
  connection, begins, sets read-only and commits, and a check uses three transactions: the player's token, the
  game, and the latest chat message.
- **Rule of thumb today:** about 80 players per CPU core run smoothly, and each server process uses at most a
  little over one core. On a real server set `WEB_CONCURRENCY` to its number of CPUs. Cloud CPUs, especially on
  small shared plans, can be slower than a desktop's, so run the test against a copy of the real size before a
  big event.

What would help, biggest first:
1. Fewer database trips per request: check connections only when one breaks, begin read-only in one step, and
   one transaction per check. That would take a check from about 18 trips to about 8.
2. More CPU: a bigger server with a matching `WEB_CONCURRENCY`, then more app servers (they need PostgreSQL,
   which had room to spare here).
3. Checking a little less often while a bot is about to move (1 s instead of 0.7 s).

## Before inviting a crowd
- [ ] HTTPS works and port 8000 and the database are not reachable from the internet
- [ ] A backup was restored successfully once
- [ ] Something alerts you when `https://YOUR-DOMAIN/readyz` stops answering (any uptime monitor)
- [ ] Load test (`tools/loadtest.py`) run against a test copy the size of the real server
- [ ] A privacy notice: you store usernames and countries

## Known limits
- No passwords or account recovery. Players who clear their browser lose their account.
- No way to ban players or filter offensive usernames.
- Old games are never deleted.
- Rate limits are counted per server process, so the real limit is higher with more processes.
- No database migration tool yet: a future change to the tables needs one.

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
| 100 | 103 | 6 ms | 22 ms | 2.4 s | 0 | 0.4 cores | 0.1 cores |
| 250 | 257 | 12 ms | 126 ms | 2.5 s | 0 | 1.7 cores | 0.5 cores |
| 500 | 377 | 386 ms | 939 ms | 4.2 s | 0 | 4.8 cores | 1.0 cores |

The same test on the same day, before the database changes described below: 104, 255 and 281 requests a second;
half answered within 11 ms, 18 ms and 0.9 s; at 500 players screens updated only every 5.6 s; the game servers used
0.7, 2.5 and 5.2 cores and the database 0.3, 0.8 and 1.1.

What it showed:
- **Nothing crashed.** Too many players makes the game slow, not dead: the pods stayed under 200 MB and kept
  answering. (A few connections were closed at the moment they were reused, 13 out of 45,000 requests at 500
  players; browsers retry those on their own.)
- **The game servers' CPU runs out first.** Four server processes answered at most about 380 requests a second,
  each using a little over one core. 500 players ask for about 500 a second, so at 500 each screen updated every
  2.8 seconds instead of 2, and 1 in 100 waited 4.2 s. When 8 seconds pass without a check, the game shows the
  player as gone and the others wait for them, then a bot plays for them; that didn't happen to anyone. The
  database still had room.
- **Few trips to the database.** The check every player sends every 2 seconds makes 5 trips to the database (6 when
  it also notes that the player is still here, every few seconds), down from 18 (24). Fetching the whole game makes
  8, down from 15. A read begins in one step ("BEGIN ... READ ONLY"); a statement on its own (the player's token,
  "still here", the unread count, the lists of games) needs no BEGIN or COMMIT; the pool checks a connection by
  looking at its socket instead of asking the database; and a check reads the game, its last move and its latest
  message in one query. A request costs about a third less CPU (6.6 ms instead of 9.9 ms at 250 players). An
  overloaded server spends about twice as much on each request (12.8 ms at 500 players), so staying out of
  overload matters.
- **A database restart is a blip.** Deleting the database pod during a test at 250 players: it was back after
  2 seconds, the 4 requests running at that moment failed, and the slowest waited 3.5 s. Before, a new connection
  could hang for up to 130 s while the database came back; once the pool's 3 reconnecting threads were stuck, the
  game failed requests for 2 minutes (139 errors in the same test). New connections now give up after 5 s and try
  again.
- **Rule of thumb today:** a server process answers at most about 95 requests a second (a player sends about one
  a second) and uses at most a little over one core. Four processes ran 250 players smoothly, so plan about 60
  players per process. On a real server set `WEB_CONCURRENCY` to its number of CPUs. Cloud CPUs, especially on
  small shared plans, can be slower than a desktop's, so run the test against a copy of the real size before a
  big event.

What would help, biggest first:
1. More server processes: a bigger server with a matching `WEB_CONCURRENCY`, then more app servers (they need
   PostgreSQL, which had room to spare here). By the rule of thumb, 500 players need about 8 processes, here for
   example 2 pods with 4 each (not measured yet).
2. Checking a little less often while a bot is about to move (1 s instead of 0.7 s).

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

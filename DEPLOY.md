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
The `k8s` folder runs OilToFly on the Kubernetes built into Docker Desktop: two copies of the game (pods) with 4
server processes each, and PostgreSQL, the game at http://localhost:8080. It's for trying things out on your own computer; players still use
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
   To also fix things, from this computer or your phone, use the control app (below).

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

### Control app: see what crashed and fix it, also from your phone
A page that watches all of it live (the game's pods, the database, Docker Desktop itself), says what crashed and
why (in plain words, with the last lines the program printed), and has the buttons to fix it. It runs on this
computer, outside Kubernetes, so it keeps working when Kubernetes doesn't. It needs Python 3.9 or newer, nothing else.

       powershell -ExecutionPolicy Bypass -File k8s\control.ps1

It opens http://127.0.0.1:8090 here, without a password. Its window shows an address and a password for your phone:
on the same Wi-Fi, open the address on the phone and type the password once; the phone stays signed in for 30 days.
If the phone can't open it, let Python through Windows Firewall on private networks. `-LocalOnly` keeps phones out;
`-NewPassword` makes a new password and signs every phone out (it's kept in `.oiltofly-control.json` in your user
folder). Keep the window open: closing it stops the control app, auto mode included.

Each problem gets **Fix** (what usually solves it) and, when that's something else, **Refresh** (restart the pod or the
database). Each pod shows its logs, also from before its last restart. The page also restarts every game pod one at a
time, rolls back, pauses and starts the game again, changes how many game pods run, and deploys this folder's code.
It beeps, and buzzes the phone, when something crashes.

**Auto mode** (the switch at the top) presses Fix by itself:

| Problem | What auto mode does |
|---|---|
| Docker Desktop isn't running | starts it; Kubernetes, the game and the database come back by themselves |
| The database is switched off, or keeps failing | switches it on, or restarts it (the data is on its own disk) |
| A new version crashes on start, or its image is missing | rolls back to the previous version |
| A game pod keeps crashing, or is stuck not ready | restarts that pod (or the database, when that's the cause) |
| The game stops answering, for no reason it can see | restarts the game pods, one at a time |

It acts only once a problem has lasted 20 seconds (Kubernetes often fixes it first), leaves 40 seconds between two
fixes, and tries one problem at most 3 times in 15 minutes; then it stops and the page says it needs you. It never
rolls back into the version it just left, never deletes data and never deploys code. If you quit Docker Desktop on
purpose, switch auto mode off first, or it starts Docker Desktop again. Tried on this computer: a game pod killed
(Kubernetes restarted it; the page showed the crash and its last lines), a version with a wrong database address and
one with an image that doesn't exist (both rolled back), the database switched off (switched on again) and Docker
Desktop stopped (started again). Each was fixed within a minute and a half, and the game kept answering through the
pod crash and both bad versions.

Who can use it: this computer, and devices that know the password (5 wrong tries lock a device out for 5 minutes;
30 in an hour lock everyone out). Other web pages can't press its buttons: each command needs a header that only
the page itself sends, from its own address. It's plain HTTP, so keep it to your home Wi-Fi: never forward port 8090
on your router.

## The GitHub check
`.github/workflows/check.yml` runs on every push: the tests, then it builds the server image, starts it and
checks that it answers, and checks the Kubernetes files. A red X next to a commit on GitHub means that version
would break the game; the email from GitHub shows which step failed. If your host can wait for checks before
deploying (Render: Settings > Auto-Deploy > "After CI checks pass", where your plan offers it), a broken push
then never goes online.

## Players' addresses
The limits on requests (20 a second) and new accounts (30 an hour) count each player by address. Behind a proxy the
game learns that address from the `X-Forwarded-For` header. A player can write any address in it, but every proxy
adds the address it got the request from at the end. So the game reads the header from the right, skips the proxies
listed in `FORWARDED_ALLOW_IPS` and counts the first address that isn't one of them:

| Setup | What reaches the game | `FORWARDED_ALLOW_IPS` |
|---|---|---|
| Render | from Render's proxy (10.x), with "what the player wrote, player, Cloudflare, Render" | the Dockerfile's: private networks and Cloudflare's addresses |
| Docker Compose | from Caddy, on Docker's private network, with just the player: Caddy throws away what the player wrote | the Dockerfile's |
| Kubernetes on your computer | from the Service, which adds no header | `127.0.0.1` in `k8s/app.yaml`: believe no one's |
| Dev server (`uvicorn server:app`) | straight from the browser | uvicorn's own: `127.0.0.1` |

Behind any other proxy, set `FORWARDED_ALLOW_IPS` to that proxy's addresses (comma-separated; networks such as
`10.0.0.0/8` work too). Never `*`: anyone could then get past the limits by writing a new address on every request.

Render doesn't document this header; the order above was seen on a Render service in December 2026. If Render
changes its proxies, the server's log shows it: a line such as `The requests limit turned away 10.26.252.59` naming
a 10.x address or one of Cloudflare's (https://www.cloudflare.com/ips/) means many players are counted as that one
address. Add the new proxy's addresses to `FORWARDED_ALLOW_IPS` (in the Dockerfile, or in Render's Environment
settings, which replaces the whole list).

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
live game.

All the simulated players come from your computer, so each one writes a made-up address in `X-Forwarded-For` to
count as a different player. Kubernetes believes no one's (see Players' addresses), so let it for the test and put
it back afterwards (the dev server needs neither step):

    pip install -r requirements-dev.txt
    kubectl --context docker-desktop -n oiltofly set env deployment/oiltofly "FORWARDED_ALLOW_IPS=*"
    python tools/loadtest.py --players 100,250,500 --minutes 2
    kubectl --context docker-desktop -n oiltofly set env deployment/oiltofly "FORWARDED_ALLOW_IPS=127.0.0.1"

The test stops with these steps if Kubernetes doesn't believe the made-up addresses, and waits until every pod has
the change. Never do this on the real game: anyone could then get past its limits the same way.

Results in December 2026 on Docker Desktop's Kubernetes as set up in `k8s/` with PostgreSQL 17, on a laptop with
6 cores (12 threads, Intel i7-10750H) that also ran the test, with no internet or HTTPS in between. "2 × 4" means
2 game pods with 4 server processes each (`WEB_CONCURRENCY=4`), which is what `k8s/` runs now. With today's code,
which keeps a player's connection open for 75 seconds between requests:

| Setup | Players | Requests per second | Half answered within | 99% answered within | A player's screen updated at least every (99%) | Server errors | Game servers CPU | Database CPU |
|---|---|---|---|---|---|---|---|---|
| **2 × 4** | 250 | 259 | 11 ms | 61 ms | 2.4 s | 0 | 1.5 cores | 0.5 cores |
| **2 × 4** | 500 | 496-504 | 23-44 ms | 285-378 ms | 2.9 s | 0 | 4.2-4.7 cores | 1.2-1.4 cores |
| 2 × 4 with `--reuse-port` | 500 | 492-504 | 22-24 ms | 466-894 ms | 3.0-4.1 s | 0 | 4.2-4.3 cores | 1.3 cores |

Earlier the same day, when Gunicorn closed a connection after 2 seconds without a request:

| Setup | Players | Requests per second | Half answered within | 99% answered within | A player's screen updated at least every (99%) | Server errors | Game servers CPU | Database CPU |
|---|---|---|---|---|---|---|---|---|
| 2 × 2 | 100 | 103 | 6 ms | 22 ms | 2.4 s | 0 | 0.4 cores | 0.1 cores |
| 2 × 2 | 250 | 257 | 12 ms | 126 ms | 2.5 s | 0 | 1.7 cores | 0.5 cores |
| 2 × 2 | 500 | 377 | 386 ms | 939 ms | 4.2 s | 0 | 4.8 cores | 1.0 cores |
| 2 × 4 | 250 | 258 | 10-13 ms | 53-83 ms | 2.4 s | 0 | 1.5-1.8 cores | 0.5 cores |
| 2 × 4 | 500 | 507-512 | 22-23 ms | 158-256 ms | 2.5-2.7 s | 0 | 4.0-4.1 cores | 1.1-1.2 cores |
| 2 × 4, laptop hot | 500 | 394-456 | 57-208 ms | 1.1-1.7 s | 4.1-5.8 s | 0 | 4.7-4.9 cores | 1.4-1.5 cores |
| 2 × 4 with `--reuse-port` | 500 | 488-500 | 20-24 ms | 735-812 ms | 3.3-3.7 s | 0 | 4.0-4.2 cores | 1.2 cores |
| 3 × 4 | 500 | 490 | 37 ms | 455 ms | 3.0 s | 0 | 4.6 cores | 1.4 cores |
| 1 × 8 | 500 | 468 | 54 ms | 703 ms | 3.5 s | 0 | 4.6 cores | 1.4 cores |

The same test on the same day, before the database changes described below, on 2 × 2: 104, 255 and 281 requests
a second; half answered within 11 ms, 18 ms and 0.9 s; at 500 players screens updated only every 5.6 s; the game
servers used 0.7, 2.5 and 5.2 cores and the database 0.3, 0.8 and 1.1.

**The laptop itself limits these numbers, so compare only runs made right after each other.** At 500 players it was
88-95% busy: the game (4-5 cores), PostgreSQL (1.2-1.5), the load test (1.2), Docker's proxy in front of the pods
(0.3-1) and Windows' own background work (about 1.6 cores that day). When both threads of a core are busy, each
does about half the work, and the laptop slows down as it heats up. After half an hour of load a request cost
10 ms of game-server CPU instead of 8 (6-7 ms at 250 players), and the same 2 × 4 setup fell from half within
22 ms to 73 ms. The "laptop hot" row is 2 × 4 in that state. 3 × 4 and 1 × 8 ran while it was warm (the
2 × 4 run right after 1 × 8 did worse than 1 × 8), so they are not clearly better or worse than 2 × 4. Today's
code ran after more than an hour of load, so its 500-player rows are a little slower than the earlier best ones.

What it showed:
- **Nothing crashed.** Too many players makes the game slow, not dead: pods with 4 processes stayed around 300 MB
  and kept answering. When Gunicorn closed connections after 2 seconds, 4 to 76 out of about 45,000 requests at
  500 players met a connection closed just as it was reused (browsers retry those on their own). Now that
  connections stay open, there were none. One pod with 8 processes needed about 530 MB: with the earlier
  512 MB limit Kubernetes killed it twice in the middle of a test, so the limit is now 768 MB.
- **8 server processes run 500 players smoothly, if each has a CPU.** Four processes were full at 500 players
  (a little over one core each, about 95 requests a second each), so each screen updated every 2.8 seconds
  instead of 2 and 1 in 100 waited 4.2 s. Eight processes answered all of the 500 requests a second, half
  within 22-44 ms, and screens updated within 2.5-2.9 s. More than 8 didn't help here, because the laptop had no
  cores left to run them. When 8 seconds pass without a check, the game shows the player as gone and the others
  wait for them, then a bot plays for them; that didn't happen to anyone in any of these runs.
- **Gunicorn shares the work unevenly, and that's fine.** All processes wait on the same socket and whichever is
  quickest takes the next connection, so at 500 players one process did 0.8-1.0 core while another did 0.1-0.2.
  Gunicorn's `--reuse-port` gives each process its own socket and spreads connections evenly, but the slowest
  answers got slower in every pair of runs, with connections kept open or not. A new connection then goes to its
  own process even when that one is busy and another is free. So it's left off.
- **The database pool is big enough.** Each process keeps up to `DB_POOL_SIZE` = 5 connections. At 500 players at
  most 10 of a pod's 20 were in use at once (2-3 on average). They all filled up only when the laptop was
  overloaded and requests stalled while holding them.
- **Few trips to the database.** The check every player sends every 2 seconds makes 5 trips to the database (6 when
  it also notes that the player is still here, every few seconds), down from 18 (24). Fetching the whole game makes
  8, down from 15. A read begins in one step ("BEGIN ... READ ONLY"); a statement on its own (the player's token,
  "still here", the unread count, the lists of games) needs no BEGIN or COMMIT; the pool checks a connection by
  looking at its socket instead of asking the database; and a check reads the game, its last move and its latest
  message in one query. A request costs about a third less CPU (6.6 ms instead of 9.9 ms at 250 players). An
  overloaded server spends about twice as much on each request (12.8 ms at 500 players on 2 × 2, mostly because
  the laptop's cores were full, see above), so staying out of overload matters.
- **A database restart is a blip.** Deleting the database pod during a test at 250 players: it was back after
  2 seconds, the 4 requests running at that moment failed, and the slowest waited 3.5 s. Before, a new connection
  could hang for up to 130 s while the database came back; once the pool's 3 reconnecting threads were stuck, the
  game failed requests for 2 minutes (139 errors in the same test). New connections now give up after 5 s and try
  again.
- **Rule of thumb today:** a player sends about one request a second. A request costs about 6-7 ms of game-server
  CPU and 2 ms of database CPU on a CPU with room to spare. A server process uses at most about one core and
  answers quickly while it uses less than about half of it. So plan **60 players per server process, and one CPU
  for each process**: set `WEB_CONCURRENCY` to the number of CPUs, because more processes than CPUs only take
  turns on them. 500 players need 8 processes on 8 CPUs, plus about 1.5 CPUs for PostgreSQL. Cloud CPUs,
  especially on small shared plans, can be slower than a laptop's, so run the test against a copy of the real
  size before a big event.

### On Render
Render runs the Dockerfile, which starts `WEB_CONCURRENCY` server processes (2 if it isn't set). Set it under
Environment to the plan's number of CPUs:

| Players at once | Render plan (web service) | `WEB_CONCURRENCY` |
|---|---|---|
| about 30 | Starter: 0.5 CPU, 512 MB | 1 |
| about 60 | Standard: 1 CPU, 2 GB | 1 |
| about 120 | Pro: 2 CPU, 4 GB | 2 |
| about 250 | Pro Plus: 4 CPU, 8 GB | 4 |
| about 500 | 2 instances of Pro Plus (Scaling: 2 instances), or one Pro Ultra: 8 CPU, 32 GB | 4 (8 on Pro Ultra) |

For 500 players, two Pro Plus instances are the setup measured above (2 × 4), cost less than one Pro Ultra
($350 instead of $450 a month on Render's pricing page in December 2026), and keep the game up while one of them
restarts. Render shares players between instances by itself. Either way:
- Use PostgreSQL (`DATABASE_URL`, for example Render Postgres), not SQLite. Render can't run more than one
  instance of a service with a disk, and the database used 1.2-1.5 cores at 500 players, so give it 2 CPUs.
- Set `DB_POOL_SIZE` to 5. Every process keeps up to that many connections: 8 processes use up to 40, and while
  Render deploys a new version the old and new ones run side by side (80). With the default of 10 that would be
  160, more than the 100 connections Render's smaller databases allow (2 CPUs or less, up to 4 GB).
- Memory is no concern: a process takes 60-80 MB.

What would help, biggest first:
1. For more than 500 players, more CPUs at 60 players each: more Pro Plus instances, all on one PostgreSQL.
2. Then PostgreSQL: it needs about one CPU per 400 players (2-3 ms a request), so a 2-CPU database fills up at
   around 700 players.
3. Checking a little less often while a bot is about to move (1 s instead of 0.7 s).

## Old games and the database size
Neon's free plan stops at 1 GB. Each server process looks once an hour (`cleanup.py`); when the database is 800 MB
or more, it deletes the oldest quarter of the games nobody plays any more (finished, or untouched for 2 days) with
their moves, seats and chat, keeps the newest 200 games whatever happens, and writes a line starting with
`Cleanup:` to the log. Deleted games leave "My games" and the leaderboard. Players' accounts stay.

PostgreSQL reuses the space of deleted rows instead of giving it back, so the size stays the same after a cleanup;
the next one waits until it has grown 25 MB past the size the last one saw. `python cleanup.py` (with
`DATABASE_URL` set) shows the size and what a cleanup would delete now, without deleting anything.

| Setting | Default | What it does |
|---|---|---|
| `CLEANUP_AT_MB` | 800 | Size at which cleanups start |
| `CLEANUP_STEP_MB` | 25 | Growth past the last cleanup's size before the next one |
| `CLEANUP_SHARE` | 0.25 | Share of all games deleted in one cleanup (only from the old ones) |
| `CLEANUP_IDLE_DAYS` | 2 | An unfinished game untouched this long counts as old |
| `KEEP_GAMES` | 200 | The newest games, never deleted |
| `CLEANUP_EVERY_MINUTES` | 60 | How often to look; 0 turns it off |

## Before inviting a crowd
- [ ] HTTPS works and port 8000 and the database are not reachable from the internet
- [ ] The server's log doesn't show a limit turning away a proxy's address (see Players' addresses)
- [ ] A backup was restored successfully once
- [ ] Something alerts you when `https://YOUR-DOMAIN/readyz` stops answering (any uptime monitor)
- [ ] Load test (`tools/loadtest.py`) run against a test copy the size of the real server
- [ ] A privacy notice: you store usernames and countries

## Known limits
- No passwords or account recovery. Players who clear their browser lose their account.
- No way to ban players or filter offensive usernames.
- Old games are deleted only when the database nears its size limit (see Old games and the database size).
- Rate limits are counted per server process, so the real limit is higher with more processes.
- The per-address limits slow a determined abuser down but can't stop one. An IPv6 player counts as their whole /64
  (so everyone on one IPv6 network shares the limits), but someone with a bigger block can switch between /64s. The
  game also believes whatever arrives from Cloudflare's addresses, and some Cloudflare services anyone can use (such
  as Workers) send from them.
- No database migration tool yet: a future change to the tables needs one.

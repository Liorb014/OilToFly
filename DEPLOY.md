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

## Bigger than one server
Not set up yet: this repository has no Kubernetes files, no GitHub Actions workflow and no load-test script.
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
- A player who leaves stalls their game (no turn timer).
- No way to ban players or filter offensive usernames.
- Old games are never deleted.
- Rate limits are counted per server process, so the real limit is higher with more processes.
- No database migration tool yet: a future change to the tables needs one.

"""Load test: lots of simulated players on OilToFly at the same time, to find where the server starts to struggle.

Every simulated player does what the web page does. It opens the page, loads the maps and signs up, then sits at a
table with two other players and a bot. It checks the game's stamp every 2 seconds (every 0.7 s while a bot is about
to move), fetches the whole game when something changed, checks for messages every 4th time, and makes its moves
after a few seconds of "thinking". About a third have Premium and chat, send emotes or write to someone now and then.
One in ten waits in the list of open games instead. When a game ends, the table plays a rematch.

The game's limits count requests and sign-ups per address, and every simulated player comes from this computer. So
each one writes its own made-up address in X-Forwarded-For, and the game under test has to believe it. The dev server
does by itself (it believes X-Forwarded-For from 127.0.0.1). Kubernetes believes no one's (k8s/app.yaml), so let
it for the test, then put it back:
  kubectl --context docker-desktop -n oiltofly set env deployment/oiltofly "FORWARDED_ALLOW_IPS=*"
  kubectl --context docker-desktop -n oiltofly set env deployment/oiltofly "FORWARDED_ALLOW_IPS=127.0.0.1"
The test checks this and waits until every pod has it. Never on the real game: anyone could then get past its limits
with a made-up address.

Only for your own computer (Docker Desktop's Kubernetes, or the dev server): it signs up thousands of test players.
  pip install -r requirements-dev.txt
  python tools/loadtest.py                                 # 100, 250, 500 and 750 players, 2 minutes each
  python tools/loadtest.py --players 30 --minutes 0.5      # a quick try
  python tools/loadtest.py --players 1000,1500 --url http://127.0.0.1:8000
"""
import argparse
import asyncio
import json
import multiprocessing as mp
import os
import random
import secrets
import socket
import subprocess
import sys
import time
import zlib
from collections import Counter
from urllib.parse import urlparse

import httpx2 as httpx

THINK = (1.5, 5.0)        # seconds a person takes to choose a move
SECOND_CARD = (0.5, 1.5)  # and to take their second card
AUTO_SEATS = ("bot", "away", "kicked")
LEVELS = ("easy", "medium", "hard")
EMOTES = ("clap", "gg", "shock", "laugh", "fire", "cool", "cry", "heart")
TEXTS = ("gl hf", "nice one", "who took my route?!", "almost there", "gg", "one more card...", "lol", "wp")
KUBE = ["kubectl", "--context", "docker-desktop", "-n", "oiltofly"]
GROUPS = ("stamp", "game", "move", "unread", "lobby", "talk", "setup")


def send_like_a_browser():
    """Chrome sends a small request body in the same packet as the headers. httpcore2 (under httpx2) sends them
    apart, and through Docker Desktop's port forwarding every POST then waits ~40 ms for a TCP ack: time the real
    game never spends."""
    try:
        import h11
        from httpcore2._async.http11 import AsyncHTTP11Connection
    except ImportError:
        return

    async def send(self, event, timeout=None):
        data = self._h11_state.send(event) or b""
        if isinstance(event, h11.Request) and any(k.lower() == b"content-length" and v != b"0" for k, v in event.headers):
            self._held_headers = data  # wait for the body
            return
        data, self._held_headers = getattr(self, "_held_headers", b"") + data, b""
        if data:
            await self._network_stream.write(data, timeout=timeout)

    AsyncHTTP11Connection._send_event = send


class Failed(Exception):
    """A request went wrong. It is already counted."""


class Run:
    """One worker process's share of the players, and what they measured."""

    def __init__(self, job):
        self.until, self.measure_from = job["until"], job["measure_from"]
        self.arrived = []  # usernames of this process's players who have signed up, to write to
        self.samples = {g: [] for g in GROUPS}  # milliseconds, during the measured time
        self.arrivals = []                      # milliseconds for opening the page and signing up
        self.errors = Counter()                 # "kind group" -> how many
        self.counts = Counter()
        self.gaps = []                          # seconds between one player's checks: how old their screen gets
        self.maps = None
        self.client = None

    @property
    def running(self):
        return time.time() < self.until

    def took(self, group, start, seconds):
        if group == "page":
            self.arrivals.append(seconds * 1000)
        elif start >= self.measure_from and start < self.until:
            self.samples[group].append(seconds * 1000)

    def fail(self, kind, group):
        self.errors[f"{kind} {group}"] += 1


class Player:
    def __init__(self, run, name, address, premium):
        self.run, self.name, self.premium = run, name, premium
        self.headers = {"X-Forwarded-For": address}
        self.id = None
        self.gone = False

    async def call(self, group, method, path, body=None, raw=False, refused_ok=False):
        start = time.time()
        try:
            r = await self.run.client.request(method, path, json=body, headers=self.headers)
        except httpx.TimeoutException:
            self.run.fail("timeout", group)
            raise Failed
        except httpx.HTTPError as error:
            self.run.fail(f"connection ({type(error).__name__})", group)
            raise Failed
        self.run.took(group, start, time.time() - start)
        if r.status_code == 409 and refused_ok:
            return r
        if r.status_code >= 400:
            self.run.fail(str(r.status_code), group)
            raise Failed
        return r if raw else r.json()

    async def arrive(self):
        """Open the page and sign up, as a new visitor does."""
        await self.call("page", "GET", "/", raw=True)
        maps = await self.call("page", "GET", "/maps", raw=True)
        if self.run.maps is None:
            self.run.maps = maps.json()
        me = await self.call("page", "POST", "/players", {"username": self.name})
        self.id = me["player_id"]
        self.headers["Authorization"] = f"Bearer {me['token']}"
        await self.call("page", "GET", "/me")
        if self.premium:
            await self.call("page", "POST", "/me/premium", {"on": True})
        self.run.arrived.append(self.name)

    async def play(self, gid):
        """The page's loop in a game. Returns True when the game is over."""
        stamp_seen, game, due, last, polls = None, None, None, None, 0
        while self.run.running:
            now = time.time()
            if last and now >= self.run.measure_from:
                self.run.gaps.append(now - last)
            last = now
            try:
                stamp = (await self.call("stamp", "GET", f"/games/{gid}/stamp"))["stamp"]
                if stamp != stamp_seen:
                    game = await self.call("game", "GET", f"/games/{gid}")
                    stamp_seen = stamp
                polls += 1
                if polls % 4 == 0:
                    await self.read_mail()
            except Failed:
                pass
            if game and game["status"] == "finished":
                return True
            if game:
                self.notice_gone(game)
            next_poll = time.time() + (0.7 if game and bot_busy(game) else 2.0) + random.random() * 0.4
            if game and self.my_turn(game):
                if due is None:
                    due = time.time() + random.uniform(*(SECOND_CARD if game["board"]["drawn"] else THINK))
                if due <= next_poll:
                    await asyncio.sleep(max(0, due - time.time()))
                    due = None
                    try:
                        if await self.move(gid, game) is None:
                            stamp_seen = None  # refused: look at the game again
                    except Failed:
                        pass
            else:
                due = None
            if self.premium:
                await self.talk(gid)
            await asyncio.sleep(max(0, next_poll - time.time()))
        return False

    async def read_mail(self):
        if (await self.call("unread", "GET", "/me/unread"))["messages"] and random.random() < 0.3:
            await self.call("unread", "GET", "/me/messages")

    def notice_gone(self, game):
        """The server thinks this player left: its checks came too late. Real players would see a bot take over."""
        mine = next((p for p in game["players"] if p["player_id"] == self.id), None)
        gone = bool(mine) and game["status"] == "active" and mine["status"] != "here"
        if gone and not self.gone and time.time() >= self.run.measure_from:
            self.run.counts["players shown as gone"] += 1
        self.gone = gone

    def my_turn(self, game):
        board = game.get("board")
        if game["status"] != "active" or not board:
            return False
        return bool(board["me"]["offer"]) or (board["phase"] == "play" and board["current_player_id"] == self.id)

    async def move(self, gid, game):
        choice = self.choose(game)
        if not choice:
            return None
        r = await self.call("move", "POST", f"/games/{gid}/moves", {"version": game["version"], **choice},
                            raw=True, refused_ok=True)
        if r.status_code == 409:
            self.run.counts[f"move refused: {r.json().get('detail')}"] += 1
            return None
        self.run.counts["moves"] += 1
        return r.json()

    def choose(self, game):
        board = game["board"]
        offer = [t["id"] for t in board["me"]["offer"]]
        if offer:
            need = min(len(offer), 2 if board["phase"] == "setup" else 1)
            return {"type": "keep_tickets", "tickets": offer[:random.randint(need, len(offer))]}
        claim = None if board["drawn"] else self.best_claim(game)
        if claim and random.random() < 0.85:
            return claim
        if not board["drawn"] and board["tickets_left"] and random.random() < 0.04:
            return {"type": "draw_tickets"}
        market = [i for i, card in enumerate(board["market"]) if card != "wild" or not board["drawn"]]
        if market and (random.random() < 0.35 or not board["deck_count"]):
            return {"type": "draw_market", "index": random.choice(market)}
        if board["deck_count"]:
            return {"type": "draw_deck"}
        if claim:
            return claim
        if board["tickets_left"] and not board["drawn"]:
            return {"type": "draw_tickets"}
        return {"type": "pass"} if board["can_pass"] else None

    def best_claim(self, game):
        """The longest route the cards in hand pay for."""
        board, colors = game["board"], self.run.maps["colors"]
        hand, owners = board["me"]["hand"], board["owners"]
        planes, wild = board["stats"][str(self.id)]["planes"], board["me"]["hand"].count("wild")
        best = None
        for route in self.run.maps["maps"][game["map"]]["routes"]:
            length, twin = route["length"], route.get("twin")
            if str(route["id"]) in owners or length > planes or (best and best[0] >= length):
                continue
            if twin is not None and owners.get(str(twin)) == self.id:
                continue
            for color in ([route["color"]] if route["color"] != "any" else colors):
                if min(hand.count(color), length) + wild >= length:
                    best = (length, route["id"], color)
                    break
        return {"type": "claim", "route": best[1], "color": best[2]} if best else None

    async def talk(self, gid):
        roll = random.random()
        try:
            if roll < 0.04:
                await self.call("talk", "POST", f"/games/{gid}/chat", {"text": random.choice(TEXTS)})
                self.run.counts["chat messages"] += 1
            elif roll < 0.07:
                await self.call("talk", "POST", f"/games/{gid}/emote", {"emote": random.choice(EMOTES)})
                self.run.counts["emotes"] += 1
            elif roll < 0.075:
                other = random.choice(self.run.arrived)
                if other != self.name:
                    await self.call("talk", "POST", "/me/messages", {"to": other, "text": random.choice(TEXTS)})
                    self.run.counts["direct messages"] += 1
        except Failed:
            pass


def bot_busy(game):
    """As the page: a bot (or a bot playing for someone) is about to move, so check more often."""
    board = game.get("board")
    return game["status"] == "active" and bool(board) and any(
        p["status"] in AUTO_SEATS and (board["phase"] == "setup" or p["player_id"] == board["current_player_id"])
        for p in game["players"])


async def arrive(run, player):
    while run.running:
        try:
            return await player.arrive()
        except Failed:
            await asyncio.sleep(3)


async def table(run, players, start_at):
    """Three people and a bot: one opens the game, adds the bot, the others join, they play, then a rematch."""
    await asyncio.sleep(max(0, start_at - time.time()))
    for p in players:
        await arrive(run, p)
    host, gid = players[0], None
    while run.running:
        try:
            if gid is None:
                gid = (await host.call("setup", "POST", "/games", {
                    "name": f"Load test {host.name[-8:]}", "max_players": 4,
                    "map": random.choice(list(run.maps["maps"])), "length": "quick"}))["id"]
                await host.call("setup", "POST", f"/games/{gid}/bots", {"level": random.choice(LEVELS)})
                for p in players[1:]:
                    await p.call("setup", "POST", f"/games/{gid}/join")
            await host.call("setup", "POST", f"/games/{gid}/start")
        except Failed:
            gid = None
            await asyncio.sleep(3)
            continue
        over = await asyncio.gather(*(p.play(gid) for p in players))
        if not all(over) or not run.running:
            break
        run.counts["games finished"] += 1
        await asyncio.sleep(random.uniform(3, 8))  # looking at the results
        try:
            for p in players:  # the first to ask opens the new game (with the same bot); the others join it
                again = await p.call("setup", "POST", f"/games/{gid}/rematch")
            gid = again["id"]
        except Failed:
            gid = None


async def browse(run, player, start_at):
    """Someone in the list of open games: the page refreshes it every 2 seconds."""
    await asyncio.sleep(max(0, start_at - time.time()))
    await arrive(run, player)
    polls = 0
    while run.running:
        try:
            await player.call("lobby", "GET", "/games")
            await player.call("lobby", "GET", "/me/games")
            polls += 1
            if polls % 4 == 0:
                await player.read_mail()
        except Failed:
            pass
        await asyncio.sleep(2 + random.random() * 0.4)


async def guard(run, work):
    """A mistake in this script stops only that table, and is reported."""
    try:
        await work
    except Exception as error:  # noqa: BLE001 - counted and shown at the end
        run.counts[f"load test bug: {type(error).__name__}: {error}"] += 1


async def work(job):
    run = Run(job)
    limits = httpx.Limits(max_connections=None, max_keepalive_connections=None)
    send_like_a_browser()
    nodelay = httpx.AsyncHTTPTransport(limits=limits, socket_options=[(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)])
    async with httpx.AsyncClient(base_url=job["url"], timeout=30, transport=nodelay) as client:
        run.client = client
        tasks = []
        for names, start_at in job["tables"]:
            players = [Player(run, n, address(n), random.random() < 0.33) for n in names]
            tasks.append(guard(run, table(run, players, start_at)))
        for name, start_at in job["lobby"]:
            tasks.append(guard(run, browse(run, Player(run, name, address(name), False), start_at)))
        await asyncio.gather(*tasks)
    return {"samples": run.samples, "arrivals": run.arrivals, "errors": run.errors, "counts": run.counts,
            "gaps": run.gaps, "cpu": time.process_time()}


def address(name):
    """A made-up address per player, so the server's per-address limits treat them as different people (only where
    the server believes it: see the top of this file)."""
    n = zlib.crc32(name.encode())
    return f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"


def worker(job, out):
    random.seed(job["seed"])
    out.put(asyncio.run(work(job)))


# ---------------- Docker Desktop's Kubernetes: whether it believes the made-up addresses, and the pods' CPU and memory

def believes_made_up_addresses(url):
    """False if url is the game in Docker Desktop's Kubernetes and it believes no X-Forwarded-For: then every
    simulated player counts as one address and the limits turn most of them away. Waits until every pod has it."""
    try:
        out = subprocess.run(KUBE + ["get", "deployment/oiltofly", "service/oiltofly", "-o", "json"],
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return True  # no Kubernetes here: the dev server, which believes this computer
    if out.returncode:
        return True
    found = {item["kind"]: item for item in json.loads(out.stdout)["items"]}
    if urlparse(url).port not in [p["port"] for p in found["Service"]["spec"]["ports"]]:
        return True
    env = found["Deployment"]["spec"]["template"]["spec"]["containers"][0].get("env", [])
    setting = next((e.get("value") for e in env if e["name"] == "FORWARDED_ALLOW_IPS"), "*")  # unset: older k8s files
    if setting != "*":
        return False
    subprocess.run(KUBE + ["rollout", "status", "deployment/oiltofly", "--timeout=150s"], timeout=170)
    return True


def pod_usage():
    """{pod: (cpu seconds used so far, memory bytes now)}, or {} if Kubernetes can't be reached."""
    try:
        names = subprocess.run(KUBE + ["get", "pods", "-o", "name"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    pods = [n.split("/", 1)[1] for n in names.split()]
    reads = {p: subprocess.Popen(KUBE + ["exec", p, "--", "cat", "/sys/fs/cgroup/cpu.stat", "/sys/fs/cgroup/memory.current"],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) for p in pods}
    usage = {}
    for pod, proc in reads.items():
        try:
            text = proc.communicate(timeout=20)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            continue
        stats = dict(line.split() for line in text.splitlines() if len(line.split()) == 2)
        memory = [line for line in text.splitlines() if line.strip().isdigit()]
        if "usage_usec" in stats:
            usage[pod] = (int(stats["usage_usec"]) / 1e6, int(memory[-1]) if memory else 0)
    return usage


# ---------------- one stage and its report

def pct(values, p):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(len(values) * p / 100))]


def cores(value):
    return "-" if value is None else f"{value:.2f} cores"


def ms(value):
    return "-" if value is None else f"{value / 1000:.1f} s" if value >= 1000 else f"{value:.0f} ms"


def stage(args, size, run_id):
    lobby = round(size * 0.1)
    tables = (size - lobby) // 3
    lobby = size - tables * 3
    ramp = min(60.0, max(10.0, size / 20))
    start = time.time() + 3  # time for the worker processes to start
    measure_from = start + ramp + 10
    until = measure_from + args.minutes * 60
    names = [f"lt{run_id}_{size}_{i}" for i in range(size)]
    procs = max(1, min(args.procs, tables or 1))
    jobs = [{"url": args.url, "until": until, "measure_from": measure_from, "seed": random.random(),
             "tables": [], "lobby": []} for _ in range(procs)]
    for t in range(tables):
        jobs[t % procs]["tables"].append((names[t * 3:t * 3 + 3], start + ramp * t / max(1, tables)))
    for i, name in enumerate(names[tables * 3:]):
        jobs[i % procs]["lobby"].append((name, start + ramp * i / max(1, lobby)))

    print(f"\n=== {size} players: {tables} tables of 3 + a bot, {lobby} in the games list. "
          f"Arriving over {ramp:.0f} s, then measuring for {args.minutes:g} min ===", flush=True)
    out = mp.Queue()
    workers = [mp.Process(target=worker, args=(job, out)) for job in jobs]
    for w in workers:
        w.start()
    time.sleep(max(0, measure_from - time.time()))
    before, measured_at = pod_usage(), time.time()
    time.sleep(max(0, until - time.time()))
    after, measured_for = pod_usage(), time.time() - measured_at
    results = [out.get() for _ in workers]
    for w in workers:
        w.join()
    generator_cpu = sum(r["cpu"] for r in results) / (time.time() - start)

    samples = {g: [x for r in results for x in r["samples"][g]] for g in GROUPS}
    every = [x for g in GROUPS for x in samples[g]]
    arrivals = [x for r in results for x in r["arrivals"]]
    gaps = [x * 1000 for r in results for x in r["gaps"]]
    errors, counts = Counter(), Counter()
    for r in results:
        errors.update(r["errors"])
        counts.update(r["counts"])
    rate = len(every) / (args.minutes * 60)

    print(f"{rate:.0f} requests a second while measured ({len(every)} requests)")
    print(f"  {'':10} {'half within':>12} {'95% within':>12} {'99% within':>12} {'slowest':>10} {'requests':>9}")
    for g in GROUPS + ("all",):
        values = every if g == "all" else samples[g]
        if values:
            print(f"  {g:10} {ms(pct(values, 50)):>12} {ms(pct(values, 95)):>12} {ms(pct(values, 99)):>12} "
                  f"{ms(max(values)):>10} {len(values):>9}")
    print(f"  opening the page and signing up: half within {ms(pct(arrivals, 50))}, 99% within {ms(pct(arrivals, 99))}")
    print(f"  time between a player's checks (2 s or 0.7 s when all is well): half within {ms(pct(gaps, 50))}, "
          f"99% within {ms(pct(gaps, 99))}, longest {ms(max(gaps) if gaps else None)}")
    failed = sum(errors.values())
    print(f"  errors: {', '.join(f'{k}: {v}' for k, v in errors.most_common()) if failed else 'none'}")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")
    cpu = {}
    for pod in sorted(set(before) & set(after)):
        cpu[pod] = (after[pod][0] - before[pod][0]) / measured_for
        print(f"  {pod}: {cpu[pod]:.2f} CPU cores, {after[pod][1] / 2**20:.0f} MB memory")
    print(f"  this load test itself used {generator_cpu:.2f} CPU cores", flush=True)
    app = sum(v for k, v in cpu.items() if not k.startswith("db-"))
    db_cpu = sum(v for k, v in cpu.items() if k.startswith("db-"))
    return {"players": size, "rate": rate, "p50": pct(every, 50), "p99": pct(every, 99), "gap99": pct(gaps, 99),
            "errors": failed, "requests": len(every), "gone": counts["players shown as gone"],
            "refused": sum(n for kind, n in errors.items() if kind.startswith("429 ")),
            "app_cpu": app if cpu else None, "db_cpu": db_cpu if cpu else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--url", default="http://127.0.0.1:8080",
                        help="the game to test (default: Docker Desktop's Kubernetes). 127.0.0.1, not localhost: "
                             "on Windows 'localhost' adds a 0.2 s wait to every new connection")
    parser.add_argument("--players", default="100,250,500,750", help="players in each stage, one stage after another")
    parser.add_argument("--minutes", type=float, default=2, help="how long to measure each stage")
    parser.add_argument("--procs", type=int, default=max(1, min(4, (os.cpu_count() or 2) // 3)),
                        help="processes that run the simulated players")
    parser.add_argument("--keep-going", action="store_true", help="run every stage even after one fails badly")
    parser.add_argument("--not-my-computer", action="store_true",
                        help="allow a server that isn't on this computer. Never the real game: players would feel it")
    args = parser.parse_args()
    host = urlparse(args.url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1") and not host.endswith(".localhost") and not args.not_my_computer:
        sys.exit(f"{host} is not this computer. This test would slow it down for everyone on it; "
                 "add --not-my-computer only for a test copy of the game.")
    try:
        httpx.get(f"{args.url}/readyz", timeout=10).raise_for_status()
    except httpx.HTTPError as error:
        sys.exit(f"The game at {args.url} isn't answering ({error}). Start it first.")
    if not believes_made_up_addresses(args.url):
        kube = " ".join(KUBE)
        sys.exit("Kubernetes counts all the simulated players as one address (k8s/app.yaml believes no X-Forwarded-For),\n"
                 "so its limits would turn most of them away. Let it believe the test's made-up addresses:\n"
                 f'  {kube} set env deployment/oiltofly "FORWARDED_ALLOW_IPS=*"\n'
                 "then run this again. Afterwards put it back:\n"
                 f'  {kube} set env deployment/oiltofly "FORWARDED_ALLOW_IPS=127.0.0.1"')

    run_id = secrets.token_hex(2)
    report = []
    for size in [int(n) for n in args.players.split(",")]:
        report.append(stage(args, size, run_id))
        last = report[-1]
        if not args.keep_going and last["requests"] and last["errors"] / last["requests"] > 0.2:
            print("\nMore than 1 request in 5 failed: stopping here (add --keep-going to run the bigger stages anyway).")
            break
        time.sleep(15)  # let the server settle before the next stage

    print("\n| Players | Requests/s | Half within | 99% within | Longest wait between checks (99%) | Errors "
          "| Shown as gone | Game server CPU | Database CPU |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in report:
        print(f"| {r['players']} | {r['rate']:.0f} | {ms(r['p50'])} | {ms(r['p99'])} | {ms(r['gap99'])} "
              f"| {r['errors']} | {r['gone']} | {cores(r['app_cpu'])} | {cores(r['db_cpu'])} |")
    if any(r["refused"] for r in report):
        print("\n429 means the game's limits turned simulated players away: it counted several of them as one address. "
              "The game under test has to believe their made-up addresses: see the top of tools/loadtest.py.")


if __name__ == "__main__":
    main()

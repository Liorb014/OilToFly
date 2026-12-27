"""OilToFly game server: accounts, lobby, saved games, bots, chat and Premium. Rules live in game.py."""
import base64
import functools
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

import activity
import bots
import cleanup
import db
import entries
import game as rules
import limits
import maps
import push

MIN_PLAYERS, MAX_PLAYERS = 2, 5
MY_GAMES_LIMIT = 50  # newest finished games shown in "My games"; unfinished ones always come first
LEADERBOARD_SIZE = 20  # players shown on the leaderboard

# Someone whose screen stops asking about a running game for AWAY_AFTER seconds has left. The others are told
# and wait WAIT_FOR_RETURN seconds more; then a bot plays that seat until the player is back.
AWAY_AFTER = 8
WAIT_FOR_RETURN = 10
TOUCH_EVERY = 2.5  # seconds between "still here" notes, to keep database writes down
BOT_DELAY = 1.2  # seconds between two bot moves, so people can follow them
STAND_IN = "medium"  # the bot that plays for someone who left or was removed
AUTO = ("bot", "away", "kicked")  # seats a bot plays
PLAYING_WINDOW = AWAY_AFTER + WAIT_FOR_RETURN + 2  # seconds: a screen that asked this recently is still in the game

SEAT_COLORS = ["#ff5fa2", "#00d1c1", "#ff8a3d", "#a98bff", "#a6e22e"]
PALETTE = SEAT_COLORS + ["#e040fb", "#4fc3f7", "#ff6f61", "#64ffda", "#7c4dff", "#8d6e63", "#f48fb1"]  # ready-made Premium colours
HEX = re.compile(r"#[0-9a-fA-F]{6}")  # a Premium player can also pick any colour of their own
ALIKE = 18  # colours closer than this (CIE76 difference) look nearly the same; the palette's are all farther apart
EMOTES = ("clap", "gg", "shock", "laugh", "fire", "cool", "cry", "heart")
EMOTE_SHOWN = 8  # seconds an emote stays in the game view
CODE_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
AVATAR_BYTES = 60_000
AVATAR_TYPES = {"image/jpeg": b"\xff\xd8\xff", "image/png": b"\x89PNG", "image/webp": b"RIFF"}

# Made by k8s/app.yaml's preStop hook a few seconds before Kubernetes stops this copy. Unset: never stopping early.
DRAIN_FILE = os.getenv("DRAIN_FILE", "")


class CloseWhenStopping:
    """Once DRAIN_FILE exists, every reply says "Connection: close", so each player's next request opens a new
    connection, which Kubernetes sends to a copy that stays. Otherwise this copy closes their kept-alive connections
    when it stops, and a request sent at that moment fails with no reply."""

    def __init__(self, app):
        self.app, self.stopping, self.checked = app, False, 0.0

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.is_stopping():
            return await self.app(scope, receive, send)

        async def send_closing(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), (b"connection", b"close")]}
            await send(message)
        await self.app(scope, receive, send_closing)

    def is_stopping(self):
        if DRAIN_FILE and not self.stopping and time.monotonic() - self.checked >= 1:  # look at most once a second
            self.checked, self.stopping = time.monotonic(), os.path.exists(DRAIN_FILE)
        return self.stopping


db.init()
cleanup.start()  # deletes the oldest games when the database nears its size limit
activity.start(PLAYING_WINDOW)  # writes how many are playing to the log
app = FastAPI(title="OilToFly game server")
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(CloseWhenStopping)


def address(request):
    """The player's address, which the rate limits count. Behind a proxy it comes from X-Forwarded-For, read as
    FORWARDED_ALLOW_IPS says (see the Dockerfile). An IPv6 player counts as their whole /64, such as
    2001:db8:1:2::/64: they usually get one and can switch addresses inside it freely."""
    host = request.client.host if request.client else "unknown"
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host  # not an address, such as the tests' "testclient"
    if ip.version == 4:
        return host
    if ip.ipv4_mapped:  # ::ffff:1.2.3.4 is the IPv4 player 1.2.3.4
        return str(ip.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(ip), 64), strict=False))


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path not in ("/healthz", "/readyz") and not limits.requests.allow(address(request)):
        limits.refused("requests", address(request))
        return JSONResponse({"detail": "Too many requests, slow down"}, status_code=429,
                            headers={"Retry-After": "2", "X-Game": "oiltofly"})
    response = await call_next(request)
    response.headers["X-Game"] = "oiltofly"  # tells loading/sw.js that the game answered, not the host's waking page
    return response


# The owner's activity page (leads/) is a site of its own. With the owner's key it asks here for the numbers and the
# history, and turns notifications on and off (POST). Added last, so that its answers about the page's address are on
# refusals too, such as a wrong key.
LEADS = "https://game-leads.onrender.com"
app.add_middleware(CORSMiddleware, allow_origins=[LEADS], allow_methods=["GET", "POST"],
                   allow_headers=["Authorization", "Content-Type"])


@app.get("/healthz")
def alive():
    # The loading page asks this from its own address too, to know when the game is up.
    return JSONResponse({"ok": True}, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})


@app.get("/readyz")
def ready():
    db.one("SELECT 1")
    return {"ok": True}


def moment():
    return datetime.now(timezone.utc)


def now():
    return moment().isoformat()


def seconds_since(stamp, at):
    return (at - datetime.fromisoformat(stamp)).total_seconds()


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


USERNAME = Field(min_length=3, max_length=24, pattern=r"^[\w-]+$")  # bots have a space in their name, people can't


class NewPlayer(BaseModel):
    username: str = USERNAME
    country: str | None = Field(None, max_length=56)


class NewName(BaseModel):
    username: str = USERNAME


class NewGame(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    max_players: int = Field(MAX_PLAYERS, ge=MIN_PLAYERS, le=MAX_PLAYERS)
    map: str = "world"
    length: str = "normal"
    private: bool = False


class Settings(BaseModel):
    map: str
    length: str


class Move(BaseModel):
    version: int  # game version the client is looking at; blocks double-sends and stale screens
    type: str = Field(max_length=20)
    route: int | None = None
    color: str | None = Field(None, max_length=10)
    index: int | None = None
    tickets: list[int] | None = Field(None, max_length=3)


class NewBot(BaseModel):
    level: str = Field(pattern="^(easy|medium|hard)$")


class Seat(BaseModel):
    player_id: int


class Code(BaseModel):
    code: str = Field(min_length=4, max_length=12)


class Text(BaseModel):
    text: str = Field(min_length=1, max_length=200)


class Letter(BaseModel):
    to: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=500)


class Emote(BaseModel):
    emote: str = Field(max_length=10)


class Switch(BaseModel):
    on: bool


class Color(BaseModel):
    color: str | None = Field(None, max_length=9)


class Picture(BaseModel):
    image: str | None = Field(None, max_length=90_000)


def current_player(authorization: str = Header("")):
    token = authorization.removeprefix("Bearer ").strip()
    row = db.one("""SELECT id, username, country, premium, color, avatar_at FROM players
                    WHERE token_hash = ? AND bot IS NULL""", (digest(token),))
    if not row:
        raise HTTPException(401, "Missing or invalid token")
    return {**dict(row), "premium": bool(row["premium"])}


def premium_player(me=Depends(current_player)):
    if not me["premium"]:
        raise HTTPException(403, "Premium only")
    return me


def signed_in_or_not(authorization: str = Header("")):
    """The player, or None for a visitor who has not signed up."""
    try:
        return current_player(authorization) if authorization else None
    except HTTPException:
        return None


def check_settings(body):
    if body.map not in maps.MAPS or body.length not in maps.LENGTHS:
        raise HTTPException(422, "Unknown map or game length")


# With the game, in the same query: when its last move was made and its latest chat or emote (what a stamp needs).
LATEST = """, (SELECT MAX(created_at) FROM moves WHERE game_id = games.id) AS last_move,
  (SELECT MAX(id) FROM messages WHERE game_id = games.id) AS said"""


def find_game(con, game_id, lock=False, latest=False):
    if not 0 < game_id < 2**31:
        raise HTTPException(404, "Game not found")
    # PostgreSQL: hold the game row until the change is saved. SQLite already locks the whole write.
    suffix = " FOR UPDATE" if lock and db.IS_POSTGRES else ""
    game = con.one(f"SELECT *{LATEST if latest else ''} FROM games WHERE id = ?{suffix}", (game_id,))
    if not game:
        raise HTTPException(404, "Game not found")
    return game


def require_member(con, game_id, player_id):
    return member(con.one("SELECT * FROM participants WHERE game_id = ? AND player_id = ?", (game_id, player_id)))


def member(row):
    """The player's seat, from the participants table or seats(); refused if they aren't (or no longer) in the game."""
    if not row:
        raise HTTPException(403, "You are not in this game")
    if row["kicked"]:
        raise HTTPException(403, "You were removed from this game")
    return row


def seats(con, game_id):
    return [dict(r) for r in con.execute(
        """SELECT p.player_id, p.seat, p.seen, p.kicked, u.username, u.country, u.bot, u.premium, u.color, u.avatar_at
           FROM participants p JOIN players u ON u.id = p.player_id WHERE game_id = ? ORDER BY seat""", (game_id,))]


def presence(person, active, at):
    """here, left (the others are waiting for them), away (a bot plays for them), kicked or bot; and seconds left to wait."""
    if person["bot"]:
        return "bot", None
    if person["kicked"]:
        return "kicked", None
    if not active or person["seen"] is None:
        return "here", None
    gone = seconds_since(person["seen"], at)
    if gone < AWAY_AFTER:
        return "here", None
    if gone < AWAY_AFTER + WAIT_FOR_RETURN:
        return "left", max(1, round(AWAY_AFTER + WAIT_FOR_RETURN - gone))
    return "away", None


@functools.lru_cache(maxsize=4096)
def lab(color):
    """A #rrggbb colour in CIE Lab, where the distance between two colours follows how different they look."""
    def linear(v):
        v /= 255
        return v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4

    def f(t):
        return t ** (1 / 3) if t > .008856 else 7.787 * t + 16 / 116

    r, g, b = (linear(int(color[i:i + 2], 16)) for i in (1, 3, 5))
    x = f((r * .4124 + g * .3576 + b * .1805) / .95047)
    y = f(r * .2126 + g * .7152 + b * .0722)
    z = f((r * .0193 + g * .1192 + b * .9505) / 1.08883)
    return 116 * y - 16, 500 * (x - y), 200 * (y - z)


def alike(color, others):
    return any(math.dist(lab(color), lab(c)) < ALIKE for c in others)


def colors(people):
    """Each seat's colour: a Premium player's own colour, unless it looks like the colour of someone earlier in the
    seat order. Then, and for everyone else, the seat's colour or the first one that looks like nobody's before."""
    used, out = [], {}
    for p in people:
        mine = p["color"] if p["premium"] and p["color"] and HEX.fullmatch(p["color"]) else None
        choices = [SEAT_COLORS[p["seat"] % len(SEAT_COLORS)]] + SEAT_COLORS + PALETTE
        color = mine if mine and not alike(mine, used) else next(
            (c for c in choices if not alike(c, used)), None) or next(c for c in choices if c not in used)
        used.append(color)
        out[p["player_id"]] = color
    return out


def public(person, color, active, at):
    status, back_in = presence(person, active, at)
    return {"player_id": person["player_id"], "username": person["username"], "country": person["country"],
            "seat": person["seat"], "bot": person["bot"], "status": status, "back_in": back_in, "color": color,
            "avatar": person["avatar_at"] if person["premium"] else None, "premium": bool(person["premium"])}


def view(con, game_id, viewer_id, row=None):
    """The game as viewer_id sees it. row: the game's row if this transaction just read it."""
    row, at = find_game(con, game_id) if row is None else row, moment()
    active = row["status"] == "active"
    item = {k: row[k] for k in ("id", "name", "map", "length", "host_id", "status", "max_players", "version", "winner_id",
                                "code", "rematch_id")}
    item["private"] = bool(row["private"])
    people = seats(con, game_id)
    paint = colors(people)
    item["players"] = [public(p, paint[p["player_id"]], active, at) for p in people]
    item["board"] = rules.view(json.loads(row["state"]), viewer_id) if row["state"] else None
    item["log"] = [{**dict(r), "description": told(r["description"])} for r in con.execute(
        "SELECT move_number, player_id, description FROM moves WHERE game_id = ? ORDER BY move_number DESC LIMIT 12",
        (game_id,))]
    talk = con.all("""SELECT id, from_id, kind, text, created_at FROM messages WHERE game_id = ?
                      ORDER BY id DESC LIMIT 60""", (game_id,))
    item["chat"] = [{"id": m["id"], "player_id": m["from_id"], "text": m["text"], "at": m["created_at"]}
                    for m in reversed(talk) if m["kind"] == "chat"][-40:]
    item["emotes"] = [{"id": m["id"], "player_id": m["from_id"], "emote": m["text"]} for m in reversed(talk)
                      if m["kind"] == "emote" and seconds_since(m["created_at"], at) < EMOTE_SHOWN]
    return item


def told(description):
    """Points are private until the end; moves saved before that still say when a ticket was completed."""
    return description.split(" and completed a ticket")[0]


def save(con, game_id, state):
    """Store the game and each participant's advancement."""
    finished = state["phase"] == "finished"
    con.execute("UPDATE games SET state = ?, version = version + 1, status = ?, winner_id = ? WHERE id = ?",
                (json.dumps(state), "finished" if finished else "active",
                 rules.winner(state) if finished else None, game_id))
    for pid, p in state["players"].items():
        con.execute("""UPDATE participants SET score = ?, planes = ?, routes = ?, cards = ?, tickets = ?
            WHERE game_id = ? AND player_id = ?""",
                    (p["score"], p["planes"], json.dumps(p["routes"]), json.dumps(p["hand"]),
                     json.dumps(p["tickets"]), game_id, int(pid)))


def record(con, game_id, version, pid, state, move):
    """Apply one move, save it and add it to the history."""
    description = rules.apply(state, pid, move)
    save(con, game_id, state)
    mine = state["players"][str(pid)]
    con.execute("INSERT INTO moves VALUES (?,?,?,?,?,?,?)",
                (game_id, version, pid, description, mine["score"], mine["planes"], now()))
    return description


TOUCH = "UPDATE participants SET seen = ? WHERE game_id = ? AND player_id = ?"


def touch(con, game_id, player_id, at=None):
    con.execute(TOUCH, ((at or moment()).isoformat(), game_id, player_id))


def autoplayed(people, at):
    """Seats a bot plays right now, with the bot's level."""
    out = {}
    for p in people:
        status = presence(p, True, at)[0]
        if status in AUTO:
            out[p["player_id"]] = p["bot"] if status == "bot" else STAND_IN
    return out


def bot_turn(state, auto, last_move, at):
    """Who a bot should move for now, or None."""
    if state["phase"] == "setup":
        return next((pid for pid in auto if state["players"][str(pid)]["offer"]), None)
    if state["phase"] != "play" or rules.current(state) not in auto:
        return None
    return rules.current(state) if last_move is None or seconds_since(last_move, at) >= BOT_DELAY else None


def drive(con, game_id, at):
    """Let bots make the moves that are due: every bot's opening tickets, or one move of the player whose turn it is."""
    row = find_game(con, game_id, lock=True)
    if row["status"] != "active":
        return
    state, version = json.loads(row["state"]), row["version"]
    auto = autoplayed(seats(con, game_id), at)
    last_move = con.one("SELECT MAX(created_at) AS at FROM moves WHERE game_id = ?", (game_id,))["at"]
    while (pid := bot_turn(state, auto, last_move, at)) is not None:
        record(con, game_id, version, pid, state, bots.choose(state, pid, auto[pid]))
        version, last_move = version + 1, at.isoformat()
        if state["phase"] != "setup":
            break  # one move at a time during play, so people can follow it


@app.get("/")
def index():
    # no-cache: a browser asks each time whether the page changed, so a fix reaches everyone the next time they open it
    return FileResponse(Path(__file__).parent / "static" / "index.html", headers={"Cache-Control": "no-cache"})


# ---- The page players see while a sleeping server wakes up, and the service worker that shows it (see loading/) ----
LOADING = Path(__file__).parent / "loading"
LOADING_PAGE = (LOADING / "site" / "index.html").read_bytes()
# The worker carries the page's fingerprint, so browsers fetch the page again when it changes.
LOADING_WORKER = (LOADING / "sw.js").read_text(encoding="utf-8").replace(
    "__VERSION__", hashlib.sha256(LOADING_PAGE).hexdigest()[:12])


@app.get("/loading.html")
def loading_page():
    return Response(LOADING_PAGE, media_type="text/html", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def loading_worker():
    return Response(LOADING_WORKER, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


# ---- How many are playing: numbers only, for the owner's activity page (leads/) ----
HERE_WINDOW = 75  # seconds: a tab says it is open every 30 seconds while on screen (static/index.html)
VISITOR_ID = re.compile(r"[\w-]{8,64}")


def owner_only(authorization: str = Header("")):
    """The activity numbers are for the owner alone: the request must carry the key in STATS_KEY as
    'Authorization: Bearer <key>'. With no STATS_KEY set, the numbers are off and the address answers 404."""
    key = os.environ.get("STATS_KEY", "").strip()
    if not key:
        raise HTTPException(404, "Not found")
    given = authorization[7:].strip() if authorization[:7].lower() == "bearer " else ""
    if not secrets.compare_digest(given.encode(), key.encode()):
        raise HTTPException(401, "Wrong key", headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})


def memory_now():
    """The memory the server uses now and its limit, in MB: the container's own numbers where the host runs one
    (what Render's Metrics shows), else this process's, with no limit known."""
    def read(*files):
        for f in files:
            try:
                v = Path(f).read_text().strip()
            except OSError:
                continue
            return int(v) if v.isdigit() and int(v) < 2 ** 50 else None
        return None
    used = read("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes")
    limit = read("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if used is None:
        try:  # resident pages of this process
            used = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError, IndexError):
            used = 0
    mb = lambda b: round(b / 1048576)
    return {"memory_mb": mb(used), "memory_limit_mb": None if limit is None else mb(limit)}


@app.post("/here", status_code=204)
def tab_is_open(body: dict = Body(...)):
    """A tab saying it has the game open (static/index.html, every 30 seconds while on screen): a random id only,
    counted on the owner's activity page as a visitor while it isn't in a game. playing: a game is open in the tab."""
    tab = str(body.get("id", ""))
    if not VISITOR_ID.fullmatch(tab):
        raise HTTPException(400, "Bad id")
    at = moment()
    with db.transaction(write=True) as con:
        con.execute("DELETE FROM visitors WHERE seen < ?", ((at - timedelta(seconds=HERE_WINDOW * 4)).isoformat(),))
        entry = entries.tab_here(con, tab, body.get("playing") is True, at)
        con.execute("""INSERT INTO visitors (id, seen, entry) VALUES (?, ?, ?)
            ON CONFLICT (id) DO UPDATE SET seen = excluded.seen, entry = excluded.entry""", (tab, at.isoformat(), entry))
    return Response(status_code=204)


@app.get("/stats", dependencies=[Depends(owner_only)])
def stats():
    """Who is playing right now, as counts only: never a name, a game's name or a join code.
    Only the owner can read it (see owner_only); the activity page asks for the key once.
    players: people (not bots) whose game screen asked about a running game in the last PLAYING_WINDOW seconds;
    rooms: the running games they are in (a game left behind stays 'active' forever, so status alone overcounts);
    waiting: public lobbies someone opened in the last hour; games_24h: games with a move in the last 24 hours;
    bots: computer players in those running games; visitors: tabs with the game open (see /here) beyond those players;
    memory_mb / memory_limit_mb: see memory_now; last_seen: when anyone's game screen last asked about a running game."""
    at = moment()
    playing = at - timedelta(seconds=PLAYING_WINDOW)
    with db.transaction() as con:
        rooms, names = activity.playing(con.all, playing)
        players = len(names)  # only how many: the names stay here
        bots = con.one("""SELECT COUNT(*) AS n FROM participants p JOIN players u ON u.id = p.player_id
            WHERE p.kicked = 0 AND u.bot IS NOT NULL AND u.bot != '' AND p.game_id IN (
                SELECT p2.game_id FROM participants p2 JOIN games g ON g.id = p2.game_id
                JOIN players h ON h.id = p2.player_id WHERE g.status = 'active' AND p2.kicked = 0
                AND (h.bot IS NULL OR h.bot = '') AND p2.seen >= ?)""", (playing.isoformat(),))
        tabs = con.one("SELECT COUNT(*) AS n FROM visitors WHERE seen >= ?",
                       ((at - timedelta(seconds=HERE_WINDOW)).isoformat(),))
        waiting = con.one("""SELECT COUNT(*) AS n FROM games WHERE status = 'waiting' AND private = 0
            AND created_at >= ?""", ((at - timedelta(hours=1)).isoformat(),))
        recent = con.one("SELECT COUNT(DISTINCT game_id) AS n FROM moves WHERE created_at >= ?",
                         ((at - timedelta(hours=24)).isoformat(),))
        last = con.one("""SELECT MAX(p.seen) AS at FROM participants p JOIN players u ON u.id = p.player_id
            WHERE u.bot IS NULL OR u.bot = ''""")
    return JSONResponse({"game": "OilToFly", "players": players, "rooms": rooms,
                         "bots": bots["n"], "visitors": max(0, tabs["n"] - players),
                         "waiting": waiting["n"], "games_24h": recent["n"], "last_seen": last["at"],
                         **memory_now(), "at": at.isoformat()},
                        headers={"Cache-Control": "no-store"})


class SentEntry(BaseModel):
    """An entry as another game sends it; times in milliseconds since 1970."""
    id: str = Field(pattern=r"^[\w-]{8,64}$")
    game: str = Field(pattern=f"^({'|'.join(entries.SENDERS)})$")
    kind: str = Field("visitor", pattern="^(player|visitor)$")
    start: int = Field(0, ge=0, le=2 ** 42)
    end: int = Field(0, ge=0, le=2 ** 42)
    inside: bool = False  # still in, as far as the game knows
    drop: bool = False  # a visitor who went into a room: forget the visitor row
    name: Any = None  # a player's name, for the owner's notification and history. Whatever stands here, the entry itself
    # is taken


class SentEntries(BaseModel):
    entries: list[SentEntry] = Field(max_length=200)


@app.post("/entries", status_code=204)
def take_entries(body: SentEntries, authorization: str = Header(""), x_entry_proof: str = Header("")):
    """The other games send their entries here as they happen (see entries.py), with the owner's key, or with a proof
    that the game itself confirms."""
    if authorization or not x_entry_proof:
        owner_only(authorization)
    elif not entries.proven((e.game for e in body.entries), x_entry_proof):
        raise HTTPException(401, "Not proven")
    entries.take(body.entries, moment())
    return Response(status_code=204)


@app.get("/entries", dependencies=[Depends(owner_only)])
def entry_history(kind: str = Query("player", pattern="^(player|visitor)$"),
                  game: str | None = Query(None, pattern=f"^({'|'.join(entries.GAMES)})$"),
                  before: datetime | None = None, limit: int = Query(100, ge=1, le=500)):
    """Entries to the four games, newest first: when each started and ended, and a player's name. Only for the owner."""
    return JSONResponse(entries.page(moment(), kind, game, before, limit), headers={"Cache-Control": "no-store"})


# ---- A notification on the owner's phone for each entry (push.py), turned on and off by the activity page ----
class Phone(BaseModel):
    """What a browser gives when it allows notifications: PushSubscription.toJSON(), flat."""
    address: str = Field(max_length=1000)
    p256dh: str = Field(max_length=120)
    auth: str = Field(max_length=60)
    hello: bool = False  # send the first notification now
    app: bool = False  # the Game Leads app, after the first one arrived there: from now on it alone gets them


class PhoneAddress(BaseModel):
    address: str = Field(max_length=1000)


@app.get("/push", dependencies=[Depends(owner_only)])
def push_key():
    """The server's public key, which a browser needs to allow notifications from here."""
    return JSONResponse({"key": push.public()}, headers={"Cache-Control": "no-store"})


@app.post("/push", dependencies=[Depends(owner_only)])
def push_on(body: Phone):
    """Turns them on for one browser or the app. sent: whether its push service took the first notification (asked with
    hello). app: whether they go to the app now, and not to browsers."""
    try:
        push.add(body.address, body.p256dh, body.auth, body.app)
    except ValueError:
        raise HTTPException(422, "This browser's notifications can't be reached from here")
    return JSONResponse({"sent": push.hello(body.address) if body.hello else None, "app": push.in_app()},
                        headers={"Cache-Control": "no-store"})


@app.post("/push/off", status_code=204, dependencies=[Depends(owner_only)])
def push_off(body: PhoneAddress):
    push.remove(body.address)
    return Response(status_code=204)


@app.get("/live")
@app.get("/live/")
def activity_page_moved():
    """The activity page stood here before it got an address of its own."""
    return RedirectResponse(f"{LEADS}/", headers={"Cache-Control": "no-cache"})


@app.get("/live/sw.js")
def old_activity_page_worker():
    """Phones that had the page here ask for its worker again: this one clears the copy they kept."""
    return FileResponse(Path(__file__).parent / "static" / "live" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/maps")
def all_maps():
    return {"colors": maps.COLORS, "maps": {
        key: {**{k: m[k] for k in ("name", "wrap", "size", "land", "coast", "areas", "cities", "countries", "labels", "routes", "ships")},
              "planes": {length: maps.planes(key, length) for length in maps.LENGTHS}}
        for key, m in maps.MAPS.items()}}


@app.get("/me")
def whoami(me=Depends(current_player)):
    return {**me, "palette": PALETTE}


@app.post("/players", status_code=201)
def register(body: NewPlayer, request: Request):
    if not limits.signups.allow(address(request)):
        limits.refused("signups", address(request))
        raise HTTPException(429, "Too many new accounts from this network, try later")
    token = secrets.token_urlsafe(32)
    try:
        pid = db.one("INSERT INTO players (username, country, token_hash, created_at) VALUES (?,?,?,?) RETURNING id",
                     (body.username, body.country, digest(token), now()))["id"]
    except db.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return {"player_id": pid, "username": body.username, "token": token}


# ---------------- Premium: a free switch while testing; payments come later
@app.post("/me/premium")
def set_premium(body: Switch, me=Depends(current_player)):
    db.run("UPDATE players SET premium = ? WHERE id = ?", (int(body.on), me["id"]))
    return whoami(current_player_by_id(me["id"]))


def current_player_by_id(pid):
    row = db.one("SELECT id, username, country, premium, color, avatar_at FROM players WHERE id = ?", (pid,))
    return {**dict(row), "premium": bool(row["premium"])}


@app.post("/me/name")
def rename(body: NewName, me=Depends(premium_player)):
    try:
        db.run("UPDATE players SET username = ? WHERE id = ?", (body.username, me["id"]))
    except db.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return whoami(current_player_by_id(me["id"]))


@app.post("/me/color")
def recolor(body: Color, me=Depends(premium_player)):
    """One of the palette or any other #rrggbb colour; None goes back to the seat colours."""
    if body.color is not None and not HEX.fullmatch(body.color):
        raise HTTPException(422, "That isn't a colour")
    db.run("UPDATE players SET color = ? WHERE id = ?", (body.color and body.color.lower(), me["id"]))
    return whoami(current_player_by_id(me["id"]))


@app.post("/me/avatar")
def set_avatar(body: Picture, me=Depends(premium_player)):
    stored = None
    if body.image is not None:
        found = re.fullmatch(r"data:(image/(?:jpeg|png|webp));base64,([A-Za-z0-9+/]+=*)", body.image)
        try:
            raw = base64.b64decode(found.group(2), validate=True) if found else b""
        except ValueError:
            raw = b""
        kind = found.group(1) if found else None
        if not raw or len(raw) > AVATAR_BYTES or not raw.startswith(AVATAR_TYPES[kind]) \
                or (kind == "image/webp" and raw[8:12] != b"WEBP"):
            raise HTTPException(422, "That picture can't be used")
        stored = f"{kind},{found.group(2)}"
    db.run("UPDATE players SET avatar = ?, avatar_at = ? WHERE id = ?", (stored, now() if stored else None, me["id"]))
    return whoami(current_player_by_id(me["id"]))


@app.get("/players/{player_id}/avatar")
def avatar(player_id: int):
    row = db.one("SELECT avatar, premium FROM players WHERE id = ?", (player_id,)) if 0 < player_id < 2**31 else None
    if not row or not row["avatar"] or not row["premium"]:
        raise HTTPException(404, "No picture")
    kind, data = row["avatar"].split(",", 1)
    return Response(base64.b64decode(data), media_type=kind,
                    headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"})


@app.get("/me/games")
def my_games(me=Depends(current_player)):
    rows = db.rows("""SELECT g.id, g.name, g.status, p.score, p.planes, g.winner_id FROM participants p
        JOIN games g ON g.id = p.game_id WHERE p.player_id = ? AND p.kicked = 0
        ORDER BY g.status = 'finished', g.id DESC LIMIT ?""", (me["id"], MY_GAMES_LIMIT))
    return [dict(r) for r in rows]


def new_code(con):
    while True:
        code = "".join(secrets.choice(CODE_LETTERS) for _ in range(6))
        if not con.one("SELECT 1 AS x FROM games WHERE code = ? AND status = 'waiting'", (code,)):
            return code


def open_game(con, me, name, max_players, map_id, length, private):
    gid = con.one("""INSERT INTO games (name, host_id, max_players, map, length, private, code, created_at)
                     VALUES (?,?,?,?,?,?,?,?) RETURNING id""",
                  (name, me["id"], max_players, map_id, length, int(private), new_code(con) if private else None, now()))["id"]
    con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,0)", (gid, me["id"]))
    return gid


@app.post("/games", status_code=201)
def create_game(body: NewGame, me=Depends(current_player)):
    check_settings(body)
    if body.private and not me["premium"]:
        raise HTTPException(403, "Premium only")
    with db.transaction(write=True) as con:
        gid = open_game(con, me, body.name, body.max_players, body.map, body.length, body.private)
        return view(con, gid, me["id"])


@app.get("/games")
def open_games(me=Depends(current_player)):
    rows = db.rows("""SELECT g.id, g.name, g.map, g.length, g.max_players, COUNT(p.player_id) AS players
        FROM games g JOIN participants p ON p.game_id = g.id WHERE g.status = 'waiting' AND g.private = 0
        GROUP BY g.id HAVING COUNT(p.player_id) < g.max_players ORDER BY g.id DESC LIMIT 100""")
    return [dict(r) for r in rows]


def take_seat(con, game, player_id):
    if game["status"] != "waiting":
        raise HTTPException(409, "Game already started")
    ids = [r["player_id"] for r in con.execute("SELECT player_id FROM participants WHERE game_id = ?", (game["id"],))]
    if player_id in ids:
        raise HTTPException(409, "You already joined")
    if len(ids) >= game["max_players"]:
        raise HTTPException(409, "Game is full")
    con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,?)", (game["id"], player_id, len(ids)))


@app.post("/games/{game_id}/join")
def join(game_id: int, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["private"]:
            raise HTTPException(403, "This game is private: join it with its code")
        take_seat(con, game, me["id"])
        return view(con, game_id, me["id"])


@app.post("/games/join-code")
def join_with_code(body: Code, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        found = con.one("SELECT id FROM games WHERE code = ? AND status = 'waiting'", (body.code.strip().upper(),))
        if not found:
            raise HTTPException(404, "No game is waiting with that code")
        game = find_game(con, found["id"], lock=True)
        take_seat(con, game, me["id"])
        return view(con, game["id"], me["id"])


@app.post("/games/{game_id}/settings")
def change_settings(game_id: int, body: Settings, me=Depends(current_player)):
    check_settings(body)
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can change the map")
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        con.execute("UPDATE games SET map = ?, length = ? WHERE id = ?", (body.map, body.length, game_id))
        return view(con, game_id, me["id"])


def bot_account(con, level, taken):
    """A computer player of this level that isn't in the game yet (made the first time it's needed)."""
    for n in range(1, MAX_PLAYERS + 1):
        name = f"Bot {level.title()} {n}"
        row = con.one("SELECT id FROM players WHERE username = ?", (name,))
        if not row:
            row = con.one("""INSERT INTO players (username, country, token_hash, created_at, bot)
                             VALUES (?,?,?,?,?) RETURNING id""", (name, None, digest(secrets.token_urlsafe(32)), now(), level))
        if row["id"] not in taken:
            return row["id"]
    raise HTTPException(409, "Game is full")


@app.post("/games/{game_id}/bots")
def add_bot(game_id: int, body: NewBot, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can add bots")
        taken = {r["player_id"] for r in con.execute("SELECT player_id FROM participants WHERE game_id = ?", (game_id,))}
        take_seat(con, game, bot_account(con, body.level, taken))
        return view(con, game_id, me["id"])


@app.post("/games/{game_id}/kick")
def kick(game_id: int, body: Seat, me=Depends(current_player)):
    """The host removes a bot before the start, or (Premium) a person: before the start they lose their seat,
    during the game a bot takes it over."""
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can remove players")
        target = next((p for p in seats(con, game_id) if p["player_id"] == body.player_id), None)
        if not target or target["kicked"]:
            raise HTTPException(404, "That player is not in this game")
        if target["player_id"] == me["id"]:
            raise HTTPException(409, "You can't remove yourself")
        if not target["bot"] and not me["premium"]:
            raise HTTPException(403, "Premium only")
        if game["status"] == "waiting":
            con.execute("DELETE FROM participants WHERE game_id = ? AND player_id = ?", (game_id, target["player_id"]))
            for p in seats(con, game_id):  # close the gap, lowest seat first so seats never collide
                if p["seat"] > target["seat"]:
                    con.execute("UPDATE participants SET seat = ? WHERE game_id = ? AND player_id = ?",
                                (p["seat"] - 1, game_id, p["player_id"]))
        elif game["status"] == "active" and not target["bot"]:
            con.execute("UPDATE participants SET kicked = 1 WHERE game_id = ? AND player_id = ?", (game_id, target["player_id"]))
        else:
            raise HTTPException(409, "That player can't be removed now")
        return view(con, game_id, me["id"])


@app.post("/games/{game_id}/start")
def start(game_id: int, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can start the game")
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        ids = [r["player_id"] for r in con.execute(
            "SELECT player_id FROM participants WHERE game_id = ? ORDER BY seat", (game_id,))]
        if len(ids) < MIN_PLAYERS:
            raise HTTPException(409, f"Need at least {MIN_PLAYERS} players")
        save(con, game_id, rules.new_game(ids, game["map"], game["length"]))
        con.execute("UPDATE participants SET seen = ? WHERE game_id = ?", (now(), game_id))
        return view(con, game_id, me["id"])


@app.post("/games/{game_id}/rematch")
def rematch(game_id: int, me=Depends(current_player)):
    """Play again with the same people, bots and map. The first to ask opens the new game; the others join it."""
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        require_member(con, game_id, me["id"])
        if game["status"] != "finished":
            raise HTTPException(409, "The game is not over yet")
        if game["rematch_id"]:
            again = find_game(con, game["rematch_id"], lock=True)
            if not con.one("SELECT 1 AS x FROM participants WHERE game_id = ? AND player_id = ?", (again["id"], me["id"])):
                take_seat(con, again, me["id"])
            return view(con, again["id"], me["id"])
        gid = open_game(con, me, game["name"], game["max_players"], game["map"], game["length"], game["private"])
        for seat, p in enumerate((p for p in seats(con, game_id) if p["bot"]), 1):
            con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,?)", (gid, p["player_id"], seat))
        con.execute("UPDATE games SET rematch_id = ? WHERE id = ?", (gid, game_id))
        return view(con, gid, me["id"])


@app.get("/games/{game_id}/stamp")
def stamp(game_id: int, me=Depends(current_player)):
    """A tiny fingerprint that clients poll; they fetch the whole game only when it changes.
    Polling also tells the server who is still here, and lets bots make the moves that are due.
    It is the most frequent request, so it keeps its trips to the database few: one read (the game with its last move
    and latest message, then the seats), plus one statement every TOUCH_EVERY seconds, or a write when a bot is due."""
    at = moment()
    with db.transaction() as con:
        game = find_game(con, game_id, latest=True)
        people = seats(con, game_id)
    mine = member(next((p for p in people if p["player_id"] == me["id"]), None))
    active = game["status"] == "active"
    if active:
        activity.asked.set()
    stale = active and (mine["seen"] is None or seconds_since(mine["seen"], at) >= TOUCH_EVERY)
    auto = autoplayed(people, at) if active else {}
    due = bool(auto) and bot_turn(json.loads(game["state"]), auto, game["last_move"], at) is not None
    if due:
        with db.transaction(write=True) as con:
            # The game before the seat, the order moves lock them in; the other way round two requests can wait
            # for each other forever (Postgres then kills one: a 500).
            find_game(con, game_id, lock=True)
            if stale:
                touch(con, game_id, me["id"], at)
            drive(con, game_id, at)
            game, people = find_game(con, game_id, latest=True), seats(con, game_id)
    elif stale:  # just "still here": one statement on its own. The read above stands, with this seat seen now.
        db.run(TOUCH, (at.isoformat(), game_id, me["id"]))
        mine["seen"] = at.isoformat()
    if game["status"] != "finished":
        entries.player_here(me["id"], at, me["username"])
    states = "".join(presence(p, active, at)[0][0] for p in people)
    return {"stamp": f"{game['version']}.{len(people)}.{game['status']}.{game['map']}.{game['length']}."
                     f"{states}.{game['said']}.{game['rematch_id']}"}


@app.post("/games/{game_id}/leave")
def leave(game_id: int, body: dict | None = Body(None), authorization: str = Header("")):
    """The player closed the game screen. The token may come in the body, from a page that is closing."""
    token = (body or {}).get("token") if not authorization else None
    me = current_player(authorization or f"Bearer {token if isinstance(token, str) else ''}")
    with db.transaction(write=True) as con:
        game = find_game(con, game_id)
        require_member(con, game_id, me["id"])
        if game["status"] == "active":  # counts as gone right away; the others still wait for them
            touch(con, game_id, me["id"], moment() - timedelta(seconds=AWAY_AFTER))
    entries.player_left(me["id"], moment())
    return {"ok": True}


@app.get("/games/{game_id}")
def get_game(game_id: int, me=Depends(current_player)):
    with db.transaction() as con:
        row = find_game(con, game_id)
        require_member(con, game_id, me["id"])
        return view(con, game_id, me["id"], row)


@app.post("/games/{game_id}/moves")
def play_move(game_id: int, body: Move, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        row = find_game(con, game_id, lock=True)
        require_member(con, game_id, me["id"])
        if row["status"] != "active":
            raise HTTPException(409, "Game is not active")
        state = json.loads(row["state"])
        # Opening tickets are chosen by everyone at once, so another player's choice isn't a conflict.
        at_once = state["phase"] == "setup" and body.type == "keep_tickets"
        if body.version != row["version"] and not at_once:
            raise HTTPException(409, "The game changed, try again")
        try:
            record(con, game_id, row["version"], me["id"], state, body.model_dump(exclude={"version"}))
        except rules.RuleError as error:
            raise HTTPException(409, str(error))
        touch(con, game_id, me["id"])
        return view(con, game_id, me["id"])


@app.get("/games/{game_id}/moves")
def history(game_id: int, me=Depends(current_player)):
    with db.transaction() as con:
        row = find_game(con, game_id)
        require_member(con, game_id, me["id"])
        moves = [dict(r) for r in con.execute(
            "SELECT * FROM moves WHERE game_id = ? ORDER BY move_number", (game_id,))]
    for m in moves:  # other players' points stay hidden until the end
        m["description"] = told(m["description"])
        if row["status"] != "finished" and m["player_id"] != me["id"]:
            m["score_after"] = None
    return moves


# ---------------- talking: game chat and emotes for everyone in a game, direct messages between two players
def say(con, me, game_id, to_id, kind, text):
    if not limits.messages.allow(me["id"]):
        raise HTTPException(429, "Too many requests, slow down")
    con.execute("INSERT INTO messages (game_id, from_id, to_id, kind, text, created_at) VALUES (?,?,?,?,?,?)",
                (game_id, me["id"], to_id, kind, text, now()))


@app.post("/games/{game_id}/chat")
def chat(game_id: int, body: Text, me=Depends(premium_player)):
    with db.transaction(write=True) as con:
        find_game(con, game_id)
        require_member(con, game_id, me["id"])
        say(con, me, game_id, None, "chat", body.text.strip() or "…")
    return {"ok": True}


@app.post("/games/{game_id}/emote")
def emote(game_id: int, body: Emote, me=Depends(premium_player)):
    if body.emote not in EMOTES:
        raise HTTPException(422, "Unknown emote")
    with db.transaction(write=True) as con:
        find_game(con, game_id)
        require_member(con, game_id, me["id"])
        say(con, me, game_id, None, "emote", body.emote)
    return {"ok": True}


@app.post("/me/messages", status_code=201)
def send_message(body: Letter, me=Depends(premium_player)):
    with db.transaction(write=True) as con:
        other = con.one("SELECT id FROM players WHERE lower(username) = lower(?) AND bot IS NULL", (body.to.strip(),))
        if not other:
            raise HTTPException(404, "No player with that name")
        if other["id"] == me["id"]:
            raise HTTPException(409, "You can't write to yourself")
        say(con, me, None, other["id"], "dm", body.text.strip() or "…")
    return {"ok": True, "player_id": other["id"]}


@app.get("/me/messages")
def conversations(me=Depends(current_player)):
    """Everyone this player has written with, newest first, with the last message and how many are unread."""
    with db.transaction() as con:
        rows = con.all("""SELECT m.from_id, m.to_id, m.text, m.created_at, m.seen FROM messages m
            WHERE m.kind = 'dm' AND (m.from_id = ? OR m.to_id = ?) ORDER BY m.id DESC LIMIT 1000""", (me["id"], me["id"]))
        talks = {}
        for m in rows:
            other = m["to_id"] if m["from_id"] == me["id"] else m["from_id"]
            talk = talks.setdefault(other, {"player_id": other, "last": m["text"], "at": m["created_at"], "unread": 0})
            talk["unread"] += int(m["to_id"] == me["id"] and not m["seen"])
        for other, talk in talks.items():
            p = con.one("SELECT username, premium, avatar_at FROM players WHERE id = ?", (other,))
            talk.update(username=p["username"], avatar=p["avatar_at"] if p["premium"] else None)
    return list(talks.values())


@app.get("/me/messages/{other_id}")
def conversation(other_id: int, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        other = con.one("SELECT id, username, premium, avatar_at FROM players WHERE id = ? AND bot IS NULL",
                        (other_id,)) if 0 < other_id < 2**31 else None
        if not other:
            raise HTTPException(404, "No player with that name")
        rows = con.all("""SELECT id, from_id, text, created_at FROM messages WHERE kind = 'dm'
            AND ((from_id = ? AND to_id = ?) OR (from_id = ? AND to_id = ?)) ORDER BY id DESC LIMIT 100""",
                       (me["id"], other_id, other_id, me["id"]))
        con.execute("UPDATE messages SET seen = 1 WHERE kind = 'dm' AND to_id = ? AND from_id = ? AND seen = 0",
                    (me["id"], other_id))
    return {"with": {"player_id": other["id"], "username": other["username"],
                     "avatar": other["avatar_at"] if other["premium"] else None},
            "messages": [{"id": m["id"], "from_id": m["from_id"], "text": m["text"], "at": m["created_at"]}
                         for m in reversed(rows)]}


@app.get("/me/unread")
def unread(me=Depends(current_player)):
    n = db.one("SELECT COUNT(*) AS n FROM messages WHERE kind = 'dm' AND to_id = ? AND seen = 0", (me["id"],))["n"]
    return {"messages": n}


# Each person's best finished game. Points are secret during a game, so only finished games count; bots don't.
BEST = """WITH played AS (
    SELECT p.player_id, p.score, g.map,
           ROW_NUMBER() OVER (PARTITION BY p.player_id ORDER BY p.score DESC, g.id) AS n,
           COUNT(*) OVER (PARTITION BY p.player_id) AS games,
           SUM(CASE WHEN g.winner_id = p.player_id THEN 1 ELSE 0 END) OVER (PARTITION BY p.player_id) AS wins
    FROM participants p JOIN games g ON g.id = p.game_id WHERE g.status = 'finished' AND p.kicked = 0)
  SELECT u.id AS player_id, u.username, u.country, b.score, b.map, b.games, b.wins
  FROM played b JOIN players u ON u.id = b.player_id WHERE b.n = 1 AND u.bot IS NULL"""


@app.get("/leaderboard")
def leaderboard(me=Depends(signed_in_or_not)):
    """The highest scores of all finished games, one line per player, best first. Open to visitors too."""
    with db.transaction() as con:
        top = [dict(r) for r in con.execute(
            f"{BEST} ORDER BY b.score DESC, b.wins DESC, lower(u.username) LIMIT ?", (LEADERBOARD_SIZE,))]
        mine = me and con.one(f"SELECT * FROM ({BEST}) best WHERE player_id = ?", (me["id"],))
        if mine:
            mine = dict(mine)
            ahead = con.one(f"""SELECT COUNT(*) AS n FROM ({BEST}) best WHERE score > ?
                OR (score = ? AND (wins > ? OR (wins = ? AND lower(username) < lower(?))))""",
                            (mine["score"], mine["score"], mine["wins"], mine["wins"], mine["username"]))
            mine["rank"] = ahead["n"] + 1
    for rank, row in enumerate(top, 1):
        row["rank"] = rank
    return {"top": top, "me": mine}

"""OilToFly game server: accounts, lobby and saved games. Rules live in game.py."""
import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

import db
import game as rules
import limits
import maps

MIN_PLAYERS, MAX_PLAYERS = 2, 5
MY_GAMES_LIMIT = 50  # newest finished games shown in "My games"; unfinished ones always come first
LEADERBOARD_SIZE = 20  # players shown on the leaderboard

db.init()
app = FastAPI(title="OilToFly game server")
app.add_middleware(GZipMiddleware, minimum_size=1000)


def address(request):
    return request.client.host if request.client else "unknown"


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path not in ("/healthz", "/readyz") and not limits.requests.allow(address(request)):
        return JSONResponse({"detail": "Too many requests, slow down"}, status_code=429, headers={"Retry-After": "2"})
    return await call_next(request)


@app.get("/healthz")
def alive():
    return {"ok": True}


@app.get("/readyz")
def ready():
    with db.transaction() as con:
        con.one("SELECT 1")
    return {"ok": True}


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class NewPlayer(BaseModel):
    username: str = Field(min_length=3, max_length=24, pattern=r"^[\w-]+$")
    country: str | None = Field(None, max_length=56)


class NewGame(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    max_players: int = Field(MAX_PLAYERS, ge=MIN_PLAYERS, le=MAX_PLAYERS)
    map: str = "world"
    length: str = "normal"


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


def current_player(authorization: str = Header("")):
    token = authorization.removeprefix("Bearer ").strip()
    with db.transaction() as con:
        row = con.one("SELECT id, username, country FROM players WHERE token_hash = ?", (digest(token),))
    if not row:
        raise HTTPException(401, "Missing or invalid token")
    return dict(row)


def signed_in_or_not(authorization: str = Header("")):
    """The player, or None for a visitor who has not signed up."""
    try:
        return current_player(authorization) if authorization else None
    except HTTPException:
        return None


def check_settings(body):
    if body.map not in maps.MAPS or body.length not in maps.LENGTHS:
        raise HTTPException(422, "Unknown map or game length")


def find_game(con, game_id, lock=False):
    if not 0 < game_id < 2**31:
        raise HTTPException(404, "Game not found")
    # PostgreSQL: hold the game row until the change is saved. SQLite already locks the whole write.
    suffix = " FOR UPDATE" if lock and db.IS_POSTGRES else ""
    game = con.one("SELECT * FROM games WHERE id = ?" + suffix, (game_id,))
    if not game:
        raise HTTPException(404, "Game not found")
    return game


def require_member(con, game_id, player_id):
    row = con.execute("SELECT * FROM participants WHERE game_id = ? AND player_id = ?",
                      (game_id, player_id)).fetchone()
    if not row:
        raise HTTPException(403, "You are not in this game")
    return row


def view(con, game_id, viewer_id):
    row = find_game(con, game_id)
    item = {k: row[k] for k in ("id", "name", "map", "length", "host_id", "status", "max_players", "version", "winner_id")}
    item["players"] = [dict(r) for r in con.execute(
        """SELECT p.player_id, u.username, u.country, p.seat FROM participants p
           JOIN players u ON u.id = p.player_id WHERE game_id = ? ORDER BY seat""", (game_id,))]
    item["board"] = rules.view(json.loads(row["state"]), viewer_id) if row["state"] else None
    item["log"] = [{**dict(r), "description": told(r["description"])} for r in con.execute(
        "SELECT move_number, player_id, description FROM moves WHERE game_id = ? ORDER BY move_number DESC LIMIT 12",
        (game_id,))]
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


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/maps")
def all_maps():
    return {"colors": maps.COLORS, "maps": {
        key: {**{k: m[k] for k in ("name", "wrap", "size", "land", "coast", "areas", "cities", "countries", "labels", "routes", "ships")},
              "planes": {length: maps.planes(key, length) for length in maps.LENGTHS}}
        for key, m in maps.MAPS.items()}}


@app.get("/me")
def whoami(me=Depends(current_player)):
    return me


@app.post("/players", status_code=201)
def register(body: NewPlayer, request: Request):
    if not limits.signups.allow(address(request)):
        raise HTTPException(429, "Too many new accounts from this network, try later")
    token = secrets.token_urlsafe(32)
    try:
        with db.transaction(write=True) as con:
            pid = con.one("INSERT INTO players (username, country, token_hash, created_at) VALUES (?,?,?,?) RETURNING id",
                          (body.username, body.country, digest(token), now()))["id"]
    except db.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return {"player_id": pid, "username": body.username, "token": token}


@app.get("/me/games")
def my_games(me=Depends(current_player)):
    with db.transaction() as con:
        rows = con.execute("""SELECT g.id, g.name, g.status, p.score, p.planes, g.winner_id FROM participants p
            JOIN games g ON g.id = p.game_id WHERE p.player_id = ?
            ORDER BY g.status = 'finished', g.id DESC LIMIT ?""", (me["id"], MY_GAMES_LIMIT)).fetchall()
    return [dict(r) for r in rows]


@app.post("/games", status_code=201)
def create_game(body: NewGame, me=Depends(current_player)):
    check_settings(body)
    with db.transaction(write=True) as con:
        gid = con.one(
            "INSERT INTO games (name, host_id, max_players, map, length, created_at) VALUES (?,?,?,?,?,?) RETURNING id",
            (body.name, me["id"], body.max_players, body.map, body.length, now()))["id"]
        con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,0)", (gid, me["id"]))
        return view(con, gid, me["id"])


@app.get("/games")
def open_games(me=Depends(current_player)):
    with db.transaction() as con:
        rows = con.execute("""SELECT g.id, g.name, g.map, g.length, g.max_players, COUNT(p.player_id) AS players
            FROM games g JOIN participants p ON p.game_id = g.id WHERE g.status = 'waiting'
            GROUP BY g.id HAVING COUNT(p.player_id) < g.max_players ORDER BY g.id DESC LIMIT 100""").fetchall()
    return [dict(r) for r in rows]


@app.post("/games/{game_id}/join")
def join(game_id: int, me=Depends(current_player)):
    with db.transaction(write=True) as con:
        game = find_game(con, game_id, lock=True)
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        ids = [r["player_id"] for r in con.execute("SELECT player_id FROM participants WHERE game_id = ?", (game_id,))]
        if me["id"] in ids:
            raise HTTPException(409, "You already joined")
        if len(ids) >= game["max_players"]:
            raise HTTPException(409, "Game is full")
        con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,?)",
                    (game_id, me["id"], len(ids)))
        return view(con, game_id, me["id"])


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
        return view(con, game_id, me["id"])


@app.get("/games/{game_id}/stamp")
def stamp(game_id: int, me=Depends(current_player)):
    """A tiny fingerprint that clients poll; they fetch the whole game only when it changes."""
    with db.transaction() as con:
        game = find_game(con, game_id)
        require_member(con, game_id, me["id"])
        count = con.one("SELECT COUNT(*) AS n FROM participants WHERE game_id = ?", (game_id,))["n"]
    return {"stamp": f"{game['version']}.{count}.{game['status']}.{game['map']}.{game['length']}"}


@app.get("/games/{game_id}")
def get_game(game_id: int, me=Depends(current_player)):
    with db.transaction() as con:
        find_game(con, game_id)
        require_member(con, game_id, me["id"])
        return view(con, game_id, me["id"])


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
            description = rules.apply(state, me["id"], body.model_dump(exclude={"version"}))
        except rules.RuleError as error:
            raise HTTPException(409, str(error))
        save(con, game_id, state)
        mine = state["players"][str(me["id"])]
        con.execute("INSERT INTO moves VALUES (?,?,?,?,?,?,?)",
                    (game_id, row["version"], me["id"], description, mine["score"], mine["planes"], now()))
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


# Each player's best finished game. Points are secret during a game, so only finished games count.
BEST = """WITH played AS (
    SELECT p.player_id, p.score, g.map,
           ROW_NUMBER() OVER (PARTITION BY p.player_id ORDER BY p.score DESC, g.id) AS n,
           COUNT(*) OVER (PARTITION BY p.player_id) AS games,
           SUM(CASE WHEN g.winner_id = p.player_id THEN 1 ELSE 0 END) OVER (PARTITION BY p.player_id) AS wins
    FROM participants p JOIN games g ON g.id = p.game_id WHERE g.status = 'finished')
  SELECT u.id AS player_id, u.username, u.country, b.score, b.map, b.games, b.wins
  FROM played b JOIN players u ON u.id = b.player_id WHERE b.n = 1"""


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

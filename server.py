"""OilToFly game server: accounts, lobby and saved games. Rules live in game.py."""
import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import game as rules
import maps

DB_PATH = os.getenv("OILTOFLY_DB", "oiltofly_v3.db")
MIN_PLAYERS, MAX_PLAYERS = 2, 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS players (
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  country TEXT, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS games (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, host_id INTEGER NOT NULL REFERENCES players(id),
  status TEXT NOT NULL DEFAULT 'waiting', max_players INTEGER NOT NULL CHECK (max_players BETWEEN 2 AND 5),
  map TEXT NOT NULL, length TEXT NOT NULL, state TEXT, version INTEGER NOT NULL DEFAULT 0,
  winner_id INTEGER REFERENCES players(id), created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS participants (
  game_id INTEGER NOT NULL REFERENCES games(id), player_id INTEGER NOT NULL REFERENCES players(id),
  seat INTEGER NOT NULL, score INTEGER NOT NULL DEFAULT 0, planes INTEGER NOT NULL DEFAULT 0,
  routes TEXT NOT NULL DEFAULT '[]', cards TEXT NOT NULL DEFAULT '[]', tickets TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (game_id, player_id), UNIQUE (game_id, seat));
CREATE TABLE IF NOT EXISTS moves (
  game_id INTEGER NOT NULL REFERENCES games(id), move_number INTEGER NOT NULL,
  player_id INTEGER NOT NULL REFERENCES players(id), description TEXT NOT NULL,
  score_after INTEGER NOT NULL, planes_after INTEGER NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (game_id, move_number));
"""

app = FastAPI(title="OilToFly game server")


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


@contextmanager
def db(write=False):
    con = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        # IMMEDIATE locks before reading, so two requests can't take the same seat or turn.
        con.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield con
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    con.close()


init_db()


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
    with db() as con:
        row = con.execute("SELECT id, username, country FROM players WHERE token_hash = ?",
                          (digest(token),)).fetchone()
    if not row:
        raise HTTPException(401, "Missing or invalid token")
    return dict(row)


def check_settings(body):
    if body.map not in maps.MAPS or body.length not in maps.LENGTHS:
        raise HTTPException(422, "Unknown map or game length")


def find_game(con, game_id):
    game = con.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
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
    item["log"] = [dict(r) for r in con.execute(
        "SELECT player_id, description FROM moves WHERE game_id = ? ORDER BY move_number DESC LIMIT 12",
        (game_id,))]
    return item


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
        key: {**{k: m[k] for k in ("name", "wrap", "cities", "countries", "labels", "routes")},
              "planes": {length: maps.planes(key, length) for length in maps.LENGTHS}}
        for key, m in maps.MAPS.items()}}


@app.get("/me")
def whoami(me=Depends(current_player)):
    return me


@app.post("/players", status_code=201)
def register(body: NewPlayer):
    token = secrets.token_urlsafe(32)
    try:
        with db(write=True) as con:
            pid = con.execute("INSERT INTO players (username, country, token_hash, created_at) VALUES (?,?,?,?)",
                              (body.username, body.country, digest(token), now())).lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Username already taken")
    return {"player_id": pid, "username": body.username, "token": token}


@app.get("/me/games")
def my_games(me=Depends(current_player)):
    with db() as con:
        rows = con.execute("""SELECT g.id, g.name, g.status, p.score, p.planes, g.winner_id FROM participants p
            JOIN games g ON g.id = p.game_id WHERE p.player_id = ? ORDER BY g.id DESC""", (me["id"],)).fetchall()
    return [dict(r) for r in rows]


@app.post("/games", status_code=201)
def create_game(body: NewGame, me=Depends(current_player)):
    check_settings(body)
    with db(write=True) as con:
        gid = con.execute(
            "INSERT INTO games (name, host_id, max_players, map, length, created_at) VALUES (?,?,?,?,?,?)",
            (body.name, me["id"], body.max_players, body.map, body.length, now())).lastrowid
        con.execute("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,0)", (gid, me["id"]))
        return view(con, gid, me["id"])


@app.get("/games")
def open_games(me=Depends(current_player)):
    with db() as con:
        rows = con.execute("""SELECT g.id, g.name, g.map, g.length, g.max_players, COUNT(p.player_id) AS players
            FROM games g JOIN participants p ON p.game_id = g.id WHERE g.status = 'waiting'
            GROUP BY g.id HAVING players < g.max_players ORDER BY g.id DESC LIMIT 100""").fetchall()
    return [dict(r) for r in rows]


@app.post("/games/{game_id}/join")
def join(game_id: int, me=Depends(current_player)):
    with db(write=True) as con:
        game = find_game(con, game_id)
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        ids = [r[0] for r in con.execute("SELECT player_id FROM participants WHERE game_id = ?", (game_id,))]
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
    with db(write=True) as con:
        game = find_game(con, game_id)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can change the map")
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        con.execute("UPDATE games SET map = ?, length = ? WHERE id = ?", (body.map, body.length, game_id))
        return view(con, game_id, me["id"])


@app.post("/games/{game_id}/start")
def start(game_id: int, me=Depends(current_player)):
    with db(write=True) as con:
        game = find_game(con, game_id)
        if game["host_id"] != me["id"]:
            raise HTTPException(403, "Only the host can start the game")
        if game["status"] != "waiting":
            raise HTTPException(409, "Game already started")
        ids = [r[0] for r in con.execute(
            "SELECT player_id FROM participants WHERE game_id = ? ORDER BY seat", (game_id,))]
        if len(ids) < MIN_PLAYERS:
            raise HTTPException(409, f"Need at least {MIN_PLAYERS} players")
        save(con, game_id, rules.new_game(ids, game["map"], game["length"]))
        return view(con, game_id, me["id"])


@app.get("/games/{game_id}")
def get_game(game_id: int, me=Depends(current_player)):
    with db() as con:
        find_game(con, game_id)
        require_member(con, game_id, me["id"])
        return view(con, game_id, me["id"])


@app.post("/games/{game_id}/moves")
def play_move(game_id: int, body: Move, me=Depends(current_player)):
    with db(write=True) as con:
        row = find_game(con, game_id)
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
    with db() as con:
        find_game(con, game_id)
        require_member(con, game_id, me["id"])
        return [dict(r) for r in con.execute(
            "SELECT * FROM moves WHERE game_id = ? ORDER BY move_number", (game_id,))]

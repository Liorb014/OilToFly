"""The history of entries to the owner's games: when each one started and how long it lasted.

One row for each entry, for the four games on the owner's activity page (leads/). OilToFly writes its own rows here;
the other games send theirs to POST /entries (server.py). A player's row has the name they play under, for the owner
alone; never an address or a join code. The name also goes into the owner's notification (push.py). Two kinds:
  player   someone who was in a room (in OilToFly: had a game open, from its waiting room on)
  visitor  someone who opened the game and never went into a room; if they do go in, their visitor row is deleted
Someone who drops out and is back within GAP is still in the same entry.
"""
import functools
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import db
import push

log = logging.getLogger("uvicorn.error")  # the server's own log: Render's Logs, docker compose logs, kubectl logs

SENDERS = ("colonist", "fingler", "casino")  # the games that send their entries here
GAMES = ("oiltofly", *SENDERS)
# A game whose server doesn't hold the owner's key sends a proof it made instead, and this address of that game, asked
# directly, says whether the proof is its own (204) or not.
PROVES_AT = {"casino": "https://casino-81.onrender.com/api/entry-proof"}
PROOF = re.compile(r"[\w.-]{20,120}")
GAP = timedelta(minutes=2)
MARK_EVERY = 10  # seconds between "still here" notes for one player, to keep database writes down
PLAYED = "played"  # in visitors.entry: this tab has been in a game, so it is no visitor
VISITORS_A_DAY = 3000  # new visitor rows a day at most, so made-up tabs can't fill the database
# An entry that says it is still open is believed this long after its last sign of life. The other games say so every
# 5 minutes; OilToFly's own screens say so every few seconds, and its visitors' tabs every 30 seconds.
STILL_HERE = {"player": timedelta(seconds=30), "visitor": timedelta(seconds=75)}
STILL_HERE_SENT = timedelta(minutes=12)
NEWS = timedelta(hours=1)  # a player's entry that reaches us later than this gets no notification any more

marked = {}  # player -> when this process last noted that they are here
marking = threading.Lock()


def stamp(at):
    """Every time in the table is written this way, so times compare as text."""
    return at.astimezone(timezone.utc).isoformat(timespec="milliseconds")


def never_in_the_way(fn):
    """The history must never stop anyone from playing: an error goes to the log, and the game goes on."""
    @functools.wraps(fn)
    def safe(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            log.exception("The entry history missed something")
    return safe


@never_in_the_way
def player_here(player_id, at, name=None):
    """This player's screen just asked about their game. Called with every such request; writes every MARK_EVERY seconds.
    name: goes with the entry, if this starts one."""
    now = time.monotonic()
    with marking:
        if now - marked.get(player_id, -MARK_EVERY) < MARK_EVERY:
            return
        if len(marked) > 10_000:
            marked.clear()
        marked[player_id] = now
    # Nearly always the entry is there: one statement on its own.
    if db.rows("""UPDATE entries SET ended = ?, inside = 1
            WHERE id = (SELECT entry FROM players WHERE id = ?) AND ended >= ? RETURNING id""",
               (stamp(at), player_id, stamp(at - GAP))):
        return
    with db.transaction(write=True) as con:
        # Holds the player's row, so two requests at once can't both start an entry. NO KEY: moves and seats that
        # point at this player don't have to wait.
        mine = con.one(f"SELECT entry FROM players WHERE id = ?{' FOR NO KEY UPDATE' if db.IS_POSTGRES else ''}",
                       (player_id,))
        if mine is None or (mine["entry"] and con.one("SELECT 1 AS x FROM entries WHERE id = ? AND ended >= ?",
                                                      (mine["entry"], stamp(at - GAP)))):
            return
        entry = begin(con, "oiltofly", "player", at, name)
        con.execute("UPDATE players SET entry = ? WHERE id = ?", (entry, player_id))
    push.entered("oiltofly", name, at, entry)


@never_in_the_way
def player_left(player_id, at):
    """The player closed the game screen."""
    with marking:
        marked.pop(player_id, None)
    db.run("UPDATE entries SET ended = ?, inside = 0 WHERE id = (SELECT entry FROM players WHERE id = ?) AND inside = 1",
           (stamp(at), player_id))


def begin(con, game, kind, at, name=None):
    entry = uuid.uuid4().hex
    con.execute("INSERT INTO entries (id, game, kind, started, ended, inside, name) VALUES (?,?,?,?,?,1,?)",
                (entry, game, kind, stamp(at), stamp(at), push.clean(name) or None))
    return entry


def room_for_visitors(con, at):
    """How many more visitor rows may start today."""
    return VISITORS_A_DAY - con.one("SELECT COUNT(*) AS n FROM entries WHERE kind = 'visitor' AND started >= ?",
                                    (stamp(at - timedelta(days=1)),))["n"]


def tab_here(con, tab, playing, at):
    """An open tab of OilToFly says it is here (server.py /here). Returns what its visitors row should remember."""
    row = con.one("SELECT entry, seen FROM visitors WHERE id = ?", (tab,))
    entry = row["entry"] if row else None
    if entry == PLAYED:
        return PLAYED
    if playing:
        if entry:
            con.execute("DELETE FROM entries WHERE id = ? AND kind = 'visitor'", (entry,))
        return PLAYED
    if entry and at - datetime.fromisoformat(row["seen"]) <= GAP:
        con.execute("UPDATE entries SET ended = ? WHERE id = ?", (stamp(at), entry))
        return entry
    return begin(con, "oiltofly", "visitor", at) if room_for_visitors(con, at) > 0 else None


def proven(games, proof):
    """Whether these rows, all of one game, come from that game's server."""
    games = set(games)
    if len(games) != 1 or not PROOF.fullmatch(proof) or not (url := PROVES_AT.get(games.pop())):
        return False
    try:
        with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode({'proof': proof})}", timeout=10) as answer:
            return answer.status == 204
    except OSError:  # no answer, or any status from 400 up
        return False


def take(sent, at):
    """Rows another game sent. The same entry comes again and again while it lasts, and may arrive twice or late.
    A player's entry that is new here is told to the owner's phone, once."""
    new = []
    with db.transaction(write=True) as con:
        room = room_for_visitors(con, at) if any(e.kind == "visitor" and not e.drop for e in sent) else 0
        for e in sent:
            if e.drop:
                con.execute("DELETE FROM entries WHERE id = ? AND game = ? AND kind = 'visitor'", (e.id, e.game))
                continue
            end, inside = min(at, moment(e.end)), int(e.inside)
            name = push.clean(e.name) or None if e.kind == "player" else None
            # The first name stays; someone who only chose one after going in gets it then.
            if con.one("""UPDATE entries SET inside = CASE WHEN ? >= ended THEN ? ELSE inside END,
                    ended = CASE WHEN ? > ended THEN ? ELSE ended END, name = COALESCE(name, ?)
                    WHERE id = ? AND game = ? RETURNING id""",
                       (stamp(end), inside, stamp(end), stamp(end), name, e.id, e.game)):
                continue
            if e.kind == "visitor":
                room -= 1
                if room < 0:
                    continue
            start = min(end, moment(e.start))
            added = con.one("""INSERT INTO entries (id, game, kind, started, ended, inside, name) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT (id) DO NOTHING RETURNING id""",
                            (e.id, e.game, e.kind, stamp(start), stamp(end), inside, name))
            if added and e.kind == "player" and at - start <= NEWS:
                new.append((e.game, e.name, start, e.id))
    for entry in new:
        tell(*entry)


@never_in_the_way
def tell(game, name, start, entry):
    push.entered(game, name, start, entry)


def moment(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def page(at, kind, game=None, before=None, limit=100):
    """Entries of one kind, newest first: those that started before `before`. One more than `limit` says there are more."""
    where, params = ["kind = ?"], [kind]
    if game:
        where.append("game = ?")
        params.append(game)
    if before:
        where.append("started < ?")
        params.append(stamp(before))
    rows = db.rows(f"""SELECT game, name, started, ended, inside, people, source FROM entries WHERE {' AND '.join(where)}
        ORDER BY started DESC, id LIMIT ?""", (*params, limit + 1))
    return {"entries": [told(dict(r), kind, at) for r in rows[:limit]], "more": len(rows) > limit}


def told(row, kind, at):
    """What the page gets. name: None for a visitor, a player who chose none, and most entries from before names were kept
    (Dec 24 2026). now: still in. exact: False for old entries put together from logs and saved games."""
    fresh = STILL_HERE[kind] if row["game"] == "oiltofly" else STILL_HERE_SENT
    return {"game": row["game"], "name": row["name"], "start": row["started"], "end": row["ended"], "people": row["people"],
            "now": bool(row["inside"]) and at - datetime.fromisoformat(row["ended"]) <= fresh,
            "exact": row["source"] == "live"}

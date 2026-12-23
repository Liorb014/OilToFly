"""The history of entries to the owner's games: when each one started and how long it lasted.

One row for each entry, for the four games on the owner's activity page (/live/). OilToFly writes its own rows here;
the other games send theirs to POST /entries (server.py). A row never says who it was: no name, no address, no join
code. Two kinds:
  player   someone who was in a room (in OilToFly: had a game open, from its waiting room on)
  visitor  someone who opened the game and never went into a room; if they do go in, their visitor row is deleted
Someone who drops out and is back within GAP is still in the same entry.
"""
import functools
import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import db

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
def player_here(player_id, at):
    """This player's screen just asked about their game. Called with every such request; writes every MARK_EVERY seconds."""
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
        con.execute("UPDATE players SET entry = ? WHERE id = ?", (begin(con, "oiltofly", "player", at), player_id))


@never_in_the_way
def player_left(player_id, at):
    """The player closed the game screen."""
    with marking:
        marked.pop(player_id, None)
    db.run("UPDATE entries SET ended = ?, inside = 0 WHERE id = (SELECT entry FROM players WHERE id = ?) AND inside = 1",
           (stamp(at), player_id))


def begin(con, game, kind, at):
    entry = uuid.uuid4().hex
    con.execute("INSERT INTO entries (id, game, kind, started, ended, inside) VALUES (?,?,?,?,?,1)",
                (entry, game, kind, stamp(at), stamp(at)))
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


class StayHere(urllib.request.HTTPRedirectHandler):
    """The owner's key goes to the address that was set and nowhere else: a redirect counts as no answer."""
    def redirect_request(self, *_):
        return None


def kept_elsewhere():
    """HISTORY_AT: the address of another OilToFly server, with a database of its own, that keeps the history; only
    the entries to OilToFly on this server are kept here. Empty: this one keeps it all."""
    return os.environ.get("HISTORY_AT", "").strip().rstrip("/")


def page_from(address, query, key):
    """The same page of the history from the server that keeps it, or None. `key`: the header that opened it here."""
    ask = urllib.request.Request(f"{address}/entries?{query}", headers={"Authorization": key, "X-History-Asked": "1"})
    try:
        # It may be asleep and take a minute to wake. The page itself gives up after 90 seconds.
        with urllib.request.build_opener(StayHere).open(ask, timeout=80) as answer:
            got = json.load(answer)
        for e in got["entries"]:
            datetime.fromisoformat(e["start"])  # together() goes by it
        return {"entries": list(got["entries"]), "more": bool(got["more"])}
    except urllib.error.HTTPError as e:
        why = f"it answered {e.code}" + (": its STATS_KEY is another one" if e.code == 401 else "")
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as e:
        why = type(e).__name__
    log.warning("No history from %s: %s", address, why)
    return None


def together(theirs, own, limit):
    """One page out of two, newest first. Both start at the same place and are up to `limit` long, so what the first
    `limit` of them all leave out comes on the next page."""
    rows = sorted(theirs["entries"] + own["entries"], key=lambda e: e["start"], reverse=True)
    return {"entries": rows[:limit], "more": theirs["more"] or own["more"] or len(rows) > limit}


def take(sent, at):
    """Rows another game sent. The same entry comes again and again while it lasts, and may arrive twice or late."""
    with db.transaction(write=True) as con:
        room = room_for_visitors(con, at) if any(e.kind == "visitor" and not e.drop for e in sent) else 0
        for e in sent:
            if e.drop:
                con.execute("DELETE FROM entries WHERE id = ? AND game = ? AND kind = 'visitor'", (e.id, e.game))
                continue
            end, inside = min(at, moment(e.end)), int(e.inside)
            if con.one("""UPDATE entries SET inside = CASE WHEN ? >= ended THEN ? ELSE inside END,
                    ended = CASE WHEN ? > ended THEN ? ELSE ended END WHERE id = ? AND game = ? RETURNING id""",
                       (stamp(end), inside, stamp(end), stamp(end), e.id, e.game)):
                continue
            if e.kind == "visitor":
                room -= 1
                if room < 0:
                    continue
            con.execute("""INSERT INTO entries (id, game, kind, started, ended, inside) VALUES (?,?,?,?,?,?)
                ON CONFLICT (id) DO NOTHING""",
                        (e.id, e.game, e.kind, stamp(min(end, moment(e.start))), stamp(end), inside))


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
    rows = db.rows(f"""SELECT game, started, ended, inside, people, source FROM entries WHERE {' AND '.join(where)}
        ORDER BY started DESC, id LIMIT ?""", (*params, limit + 1))
    return {"entries": [told(dict(r), kind, at) for r in rows[:limit]], "more": len(rows) > limit}


def told(row, kind, at):
    """What the page gets. now: still in. exact: False for old entries put together from logs and saved games."""
    fresh = STILL_HERE[kind] if row["game"] == "oiltofly" else STILL_HERE_SENT
    return {"game": row["game"], "start": row["started"], "end": row["ended"], "people": row["people"],
            "now": bool(row["inside"]) and at - datetime.fromisoformat(row["ended"]) <= fresh,
            "exact": row["source"] == "live"}

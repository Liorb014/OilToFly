"""Writes to the server's log who is playing: "[stats] rooms=N players=M names=["Dana","Avi"]".

One line when the server starts, and one whenever a number or a name changes. The owner's other games write the same
line, so the log alone says who is in, whatever database this server uses. Only the owner can read the log (Render's
Logs). The names are for the log alone: the activity page (server.py /stats) gets the same numbers without them, and
neither gets a game's name, a join code or an address. They are people, not bots, whose game screen asked about a
running game a moment ago, and the running games they are in.

A background thread in each server process looks every EVERY seconds, and leaves the database alone while nobody
plays, so a hosted database can still fall asleep. The numbers come from the database, not from this process's own
requests, so they are whole with several processes too; each process that serves a player then writes them.
"""
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import db

log = logging.getLogger("uvicorn.error")  # the server's own log: Render's Logs, docker compose logs, kubectl logs

EVERY = float(os.getenv("STATS_LOG_SECONDS", "10"))  # 0 turns the lines off

NAMES = 50  # names in one line, at most; with fewer names than players, the others are left out

asked = threading.Event()  # set by every request about a running game (server.py stamp)
written = None  # (rooms, names) in the last line this process wrote


def playing(rows, since):
    """How many running games someone's screen asked about since that time, and the names of those people, sorted.
    A game left behind stays 'active' forever, so status alone would overcount.
    rows runs the one statement: db.rows, or .all of a connection."""
    found = rows("""SELECT p.game_id, u.username FROM participants p
        JOIN games g ON g.id = p.game_id JOIN players u ON u.id = p.player_id
        WHERE g.status = 'active' AND p.kicked = 0 AND (u.bot IS NULL OR u.bot = '') AND p.seen >= ?""",
                 (since.isoformat(),))
    return len({row["game_id"] for row in found}), sorted(row["username"] for row in found)


def line(rooms, names):
    """The names are a JSON list, last in the line: quotes in a name are escaped, and so is everything invisible (line
    breaks, right-to-left marks), so no name can break the line or look like another part of it."""
    text = f"[stats] rooms={rooms} players={len(names)}"
    if names:
        shown = json.dumps(names[:NAMES], ensure_ascii=False, separators=(",", ":"))
        text += " names=" + "".join(c if c.isprintable() else json.dumps(c)[1:-1] for c in shown)
    return text


def look(window):
    """Writes the line if a number or a name changed.
    window: seconds since a screen last asked that still count as playing."""
    global written
    if written == (0, []) and not asked.is_set():
        return  # nobody was playing and nobody asked since: still 0, no need to wake the database
    asked.clear()  # before counting, so whoever asks meanwhile is counted next time
    now = playing(db.rows, datetime.now(timezone.utc) - timedelta(seconds=window))
    if now != written:
        # Straight to the output, without the time and process number the server's log puts first: the same line
        # as the other games. In one write, so lines of several processes don't mix.
        print(line(*now) + "\n", end="", flush=True)
        written = now


def loop(window):
    while True:
        try:
            look(window)
        except Exception:  # a failed look must never stop the thread or the server
            log.exception("Counting the players failed; trying again in %.0f seconds", EVERY)
        time.sleep(EVERY)


def start(window):
    if EVERY > 0:
        threading.Thread(target=loop, args=(window,), name="activity", daemon=True).start()

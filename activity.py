"""Writes to the server's log how many people are playing: "[stats] rooms=N players=M".

One line when the server starts, and one whenever either number changes. The owner's other games write the same line,
so the log alone says who is in, whatever database this server uses. Numbers only: never a name, a game's name, a join
code or an address. They are the numbers of the activity page (server.py /stats): people, not bots, whose game screen
asked about a running game a moment ago, and the running games they are in.

A background thread in each server process looks every EVERY seconds, and leaves the database alone while nobody
plays, so a hosted database can still fall asleep. The numbers come from the database, not from this process's own
requests, so they are whole with several processes too; each process that serves a player then writes them.
"""
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import db

log = logging.getLogger("uvicorn.error")  # the server's own log: Render's Logs, docker compose logs, kubectl logs

EVERY = float(os.getenv("STATS_LOG_SECONDS", "10"))  # 0 turns the lines off

asked = threading.Event()  # set by every request about a running game (server.py stamp)
written = None  # (rooms, players) in the last line this process wrote


def playing(con, since):
    """People whose game screen asked about a running game since that time, and how many games they are in.
    A game left behind stays 'active' forever, so status alone would overcount. con may be db itself (one statement)."""
    row = con.one("""SELECT COUNT(*) AS players, COUNT(DISTINCT p.game_id) AS rooms FROM participants p
        JOIN games g ON g.id = p.game_id JOIN players u ON u.id = p.player_id
        WHERE g.status = 'active' AND p.kicked = 0 AND (u.bot IS NULL OR u.bot = '') AND p.seen >= ?""",
                  (since.isoformat(),))
    return row["rooms"], row["players"]


def look(window):
    """Writes the line if a number changed. window: seconds since a screen last asked that still count as playing."""
    global written
    if written == (0, 0) and not asked.is_set():
        return  # nobody was playing and nobody asked since: still 0, no need to wake the database
    asked.clear()  # before counting, so whoever asks meanwhile is counted next time
    now = playing(db, datetime.now(timezone.utc) - timedelta(seconds=window))
    if now != written:
        # Straight to the output, without the time and process number the server's log puts first: the same line
        # as the other games. In one write, so lines of several processes don't mix.
        print("[stats] rooms={} players={}\n".format(*now), end="", flush=True)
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

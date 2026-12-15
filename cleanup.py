"""Keeps the database under its size limit by deleting the oldest games (Neon's free plan stops at 1 GB).

A background thread in each server process looks every CLEANUP_EVERY_MINUTES. When the database is CLEANUP_AT_MB or
bigger, it deletes the oldest CLEANUP_SHARE of the games nobody plays any more (finished, or untouched for
CLEANUP_IDLE_DAYS), with their moves, seats and chat, and always keeps the newest KEEP_GAMES games.

PostgreSQL doesn't give the space of deleted rows back to the disk: it reuses it for new rows (after VACUUM, which
this runs). So the database stays the same size after a cleanup and only grows again once that space is used up.
That's why a cleanup notes the size it saw ("size_at_cleanup") and the next one waits until the database has grown
CLEANUP_STEP_MB past it; otherwise every look would delete another share of the games.

Run `python cleanup.py` to see the size and what a cleanup would delete now, without deleting anything.
"""
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import db

log = logging.getLogger("uvicorn.error")  # the server's own log: Render's Logs, docker compose logs, kubectl logs

MB = 1024 * 1024
AT = float(os.getenv("CLEANUP_AT_MB", "800")) * MB
STEP = float(os.getenv("CLEANUP_STEP_MB", "25")) * MB
SHARE = float(os.getenv("CLEANUP_SHARE", "0.25"))
IDLE = timedelta(days=float(os.getenv("CLEANUP_IDLE_DAYS", "2")))
KEEP = int(os.getenv("KEEP_GAMES", "200"))
EVERY = float(os.getenv("CLEANUP_EVERY_MINUTES", "60")) * 60  # 0 turns the background thread off
LOCK = 724002  # PostgreSQL advisory lock: one cleanup at a time across every server process
CHUNK = 500  # games per DELETE, to keep each statement's list short


def size(con):
    """The database's size in bytes, as the host counts it."""
    if db.IS_POSTGRES:
        return con.one("SELECT pg_database_size(current_database()) AS n")["n"]
    return con.one("PRAGMA page_count")[0] * con.one("PRAGMA page_size")[0]


def remembered(con):
    row = con.one("SELECT value FROM housekeeping WHERE name = 'size_at_cleanup'")
    return int(row["value"]) if row else 0


def stamp(value):
    if not value:
        return None
    at = datetime.fromisoformat(value)
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def last_active(con):
    """Every game with the last time anyone did anything in it: made it, moved, or had it open."""
    rows = con.all("""SELECT g.id, g.status, g.created_at,
        (SELECT MAX(created_at) FROM moves m WHERE m.game_id = g.id) AS last_move,
        (SELECT MAX(seen) FROM participants p WHERE p.game_id = g.id) AS last_seen FROM games g""")
    return [(row["id"], row["status"], max(t for t in (stamp(row["created_at"]), stamp(row["last_move"]),
                                                        stamp(row["last_seen"])) if t)) for row in rows]


def pick(games, at):
    """The games to delete: the oldest SHARE of all games, only from those nobody plays any more,
    never one of the newest KEEP. games is a list of (id, status, last active)."""
    newest_first = sorted(games, key=lambda g: g[2], reverse=True)
    done = [g for g in newest_first[KEEP:] if g[1] == "finished" or at - g[2] >= IDLE]
    want = max(1, math.ceil(len(games) * SHARE))
    return [g[0] for g in sorted(done, key=lambda g: g[2])[:want]]


def delete(con, ids):
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        marks = ",".join("?" * len(part))
        for sql in (f"DELETE FROM moves WHERE game_id IN ({marks})",
                    f"DELETE FROM messages WHERE game_id IN ({marks})",
                    f"DELETE FROM participants WHERE game_id IN ({marks})",
                    f"UPDATE games SET rematch_id = NULL WHERE rematch_id IN ({marks})",
                    f"DELETE FROM games WHERE id IN ({marks})"):
            con.execute(sql, part)


def run_once(at=None):
    """Deletes old games if the database is big enough to need it. Returns how many it deleted (0: none needed)."""
    at = at or datetime.now(timezone.utc)
    with db.transaction(write=True) as con:
        if db.IS_POSTGRES and not con.one("SELECT pg_try_advisory_xact_lock(?) AS ok", (LOCK,))["ok"]:
            return 0  # another process is on it
        now_size = size(con)
        if now_size < AT or now_size < remembered(con) + STEP:
            return 0
        ids = pick(last_active(con), at)
        delete(con, ids)
        # Noted in the same transaction, so a process that looks next sees it together with the deletions.
        con.execute("DELETE FROM housekeeping WHERE name = 'size_at_cleanup'")
        con.execute("INSERT INTO housekeeping (name, value) VALUES ('size_at_cleanup', ?)", (str(now_size),))
    if ids and db.IS_POSTGRES:  # makes the freed space usable for new rows; VACUUM can't run inside a transaction
        db.run("VACUUM (ANALYZE) moves, messages, participants, games")
    log.warning("Cleanup: the database was %.0f MB (cleanup starts at %.0f MB), deleted the %d oldest games%s",
                now_size / MB, AT / MB, len(ids), "" if ids else " (none was old enough: all are new or still played)")
    return len(ids)


def loop():
    time.sleep(min(60, EVERY))  # let the server start first
    while True:
        try:
            run_once()
        except Exception:  # a failed look must never stop the thread or the server
            log.exception("Cleanup failed; trying again in %.0f minutes", EVERY / 60)
        time.sleep(EVERY)


def start():
    if EVERY > 0:
        threading.Thread(target=loop, name="cleanup", daemon=True).start()


if __name__ == "__main__":
    with db.transaction() as con:
        now_size, last = size(con), remembered(con)
        games = last_active(con)
    ids = pick(games, datetime.now(timezone.utc))
    print(f"Database: {now_size / MB:.1f} MB. A cleanup starts at {max(AT, last + STEP) / MB:.0f} MB.")
    print(f"Games: {len(games)}. A cleanup now would delete {len(ids)}: {ids[:20]}{' ...' if len(ids) > 20 else ''}")

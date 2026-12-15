"""cleanup.py: which games it deletes when the database nears its size limit, and that it doesn't run again too soon."""
import os
import tempfile
from datetime import datetime, timedelta, timezone

os.environ.setdefault("OILTOFLY_DB", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ["CLEANUP_EVERY_MINUTES"] = "0"

import pytest

import cleanup
import db

NOW = datetime(2027, 3, 1, 12, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fresh_database(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "cleanup.db"))
    db.init()
    monkeypatch.setattr(cleanup, "AT", 0)  # every test database counts as "big"
    monkeypatch.setattr(cleanup, "STEP", 0)
    monkeypatch.setattr(cleanup, "KEEP", 2)
    monkeypatch.setattr(cleanup, "SHARE", 0.5)


def game(status, days_ago, played_days_ago=None, seen_days_ago=None):
    """A game made days_ago, with one move and a chat line played_days_ago and a seat last seen seen_days_ago."""
    at = lambda days: (NOW - timedelta(days=days)).isoformat()
    with db.transaction(write=True) as con:
        host = con.one("INSERT INTO players (username, token_hash, created_at) VALUES (?,?,?) RETURNING id",
                       (f"p{os.urandom(4).hex()}", os.urandom(8).hex(), at(days_ago)))["id"]
        gid = con.one("""INSERT INTO games (name, host_id, status, max_players, map, length, created_at)
                         VALUES ('g', ?, ?, 2, 'world', 'quick', ?) RETURNING id""", (host, status, at(days_ago)))["id"]
        con.execute("INSERT INTO participants (game_id, player_id, seat, seen) VALUES (?,?,0,?)",
                    (gid, host, None if seen_days_ago is None else at(seen_days_ago)))
        if played_days_ago is not None:
            con.execute("INSERT INTO moves VALUES (?,1,?,'m',0,0,?)", (gid, host, at(played_days_ago)))
            con.execute("INSERT INTO messages (game_id, from_id, kind, text, created_at) VALUES (?,?,'chat','hi',?)",
                        (gid, host, at(played_days_ago)))
    return gid


def left():
    with db.transaction() as con:
        return {table: sorted(r[0] for r in con.all(f"SELECT DISTINCT {col} FROM {table}"))
                for table, col in (("games", "id"), ("moves", "game_id"), ("participants", "game_id"),
                                   ("messages", "game_id"))}


def test_deletes_the_oldest_finished_games_with_their_moves_seats_and_chat():
    old = [game("finished", 30 - i, played_days_ago=29 - i) for i in range(4)]
    new = [game("finished", 1, played_days_ago=1) for _ in range(2)]
    assert cleanup.run_once(NOW) == 3  # half of 6 games
    assert left() == {"games": [old[3]] + new, "moves": [old[3]] + new, "participants": [old[3]] + new,
                      "messages": [old[3]] + new}


def test_keeps_games_people_are_still_playing_however_old():
    playing = game("active", 40, played_days_ago=0.1)  # made long ago, moved an hour ago
    open_now = game("active", 40, seen_days_ago=0.01)  # someone has it open right now
    waiting = game("waiting", 0.5)  # a new lobby room
    abandoned = game("active", 20, played_days_ago=19)
    gone_lobby = game("waiting", 10)
    finished = game("finished", 15, played_days_ago=14)
    for _ in range(2):
        game("finished", 0.2, played_days_ago=0.001)  # the newest, always kept
    assert cleanup.run_once(NOW) == 3
    assert set(left()["games"]) & {abandoned, gone_lobby, finished} == set()
    assert {playing, open_now, waiting} <= set(left()["games"])


def test_a_rematch_link_to_a_deleted_game_is_cleared():
    old = game("finished", 30, played_days_ago=30)
    again = game("finished", 1, played_days_ago=1)
    db.run("UPDATE games SET rematch_id = ? WHERE id = ?", (old, again))
    game("finished", 0.5)
    assert cleanup.run_once(NOW) == 1
    assert db.one("SELECT rematch_id FROM games WHERE id = ?", (again,))["rematch_id"] is None


def test_waits_until_the_database_grew_again_before_the_next_cleanup(monkeypatch):
    monkeypatch.setattr(cleanup, "SHARE", 0.1)
    for i in range(6):
        game("finished", 30 - i, played_days_ago=30 - i)
    assert cleanup.run_once(NOW) == 1
    monkeypatch.setattr(cleanup, "STEP", 50 * cleanup.MB)
    assert cleanup.run_once(NOW) == 0  # same size as the first cleanup saw: the freed space is still there to use
    monkeypatch.setattr(cleanup, "STEP", -1)  # as if it grew past the step since
    assert cleanup.run_once(NOW) == 1


def test_does_nothing_below_the_threshold(monkeypatch):
    for i in range(5):
        game("finished", 30 - i, played_days_ago=30 - i)
    monkeypatch.setattr(cleanup, "AT", 10_000 * cleanup.MB)
    assert cleanup.run_once(NOW) == 0
    assert len(left()["games"]) == 5

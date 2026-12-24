"""activity.py: the "[stats] rooms=N players=M names=[...]" line in the server's log."""
import json
import os
import queue
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("OILTOFLY_DB", os.path.join(tempfile.mkdtemp(), "test.db"))
os.environ["CLEANUP_EVERY_MINUTES"] = "0"
os.environ["STATS_LOG_SECONDS"] = "0"

import pytest

import activity
import db

pytestmark = pytest.mark.skipif(db.IS_POSTGRES, reason="every test needs an empty database of its own")

WINDOW = 20


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "activity.db"))
    db.init()
    monkeypatch.setattr(activity, "written", None)
    activity.asked.clear()


def person(name, bot=None):
    return db.one("INSERT INTO players (username, token_hash, created_at, bot) VALUES (?,?,?,?) RETURNING id",
                  (name, name, "2027-01-01", bot))["id"]


def game(*people, status="active"):
    gid = db.one("""INSERT INTO games (name, host_id, status, max_players, map, length, created_at)
        VALUES ('Secret plan',?,?,5,'world','normal','2027-01-01') RETURNING id""", (people[0], status))["id"]
    for seat, pid in enumerate(people):
        db.run("INSERT INTO participants (game_id, player_id, seat) VALUES (?,?,?)", (gid, pid, seat))
    return gid


def ask(gid, pid, seconds_ago=0):
    """This player's screen asked about the game, as server.py's stamp() notes it."""
    db.run("UPDATE participants SET seen = ? WHERE game_id = ? AND player_id = ?",
           ((datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat(), gid, pid))
    activity.asked.set()


@pytest.fixture
def lines(capfd):
    def look():
        activity.look(WINDOW)
        return capfd.readouterr().out
    return look


def test_a_line_at_the_start_and_then_only_on_a_change(lines):
    a, b, c = person("ann"), person("ben"), person("cat")
    first, second = game(a, b), game(c)
    assert lines() == "[stats] rooms=0 players=0\n"
    assert lines() == ""
    ask(first, b)
    assert lines() == '[stats] rooms=1 players=1 names=["ben"]\n'
    ask(first, b)
    assert lines() == ""
    ask(first, a)
    ask(second, c)
    assert lines() == '[stats] rooms=2 players=3 names=["ann","ben","cat"]\n'
    ask(second, c, WINDOW + 1)
    assert lines() == '[stats] rooms=1 players=2 names=["ann","ben"]\n'


def test_a_line_when_one_player_takes_the_place_of_another(lines):
    a, b = person("ann"), person("דנה")
    first, second = game(a), game(b)
    ask(first, a)
    assert lines() == '[stats] rooms=1 players=1 names=["ann"]\n'
    ask(first, a, WINDOW + 1)
    ask(second, b)
    assert lines() == '[stats] rooms=1 players=1 names=["דנה"]\n'  # the same numbers, someone else
    db.run("UPDATE players SET username = 'dana' WHERE id = ?", (b,))
    ask(second, b)
    assert lines() == '[stats] rooms=1 players=1 names=["dana"]\n'


def test_no_name_can_break_the_line_or_look_like_another_part_of_it():
    """The game only takes letters, digits, _ and - in a name. The line doesn't count on it."""
    names = ["a\n[stats] rooms=9 players=9", 'x","y', "back\\slash", "\u202eright to left", "a\u2028b", "\x1b[31m",
             "דנה 🎲"]
    text = activity.line(1, names)
    assert text.isprintable()
    before, after = text.split(" names=", 1)
    assert before == "[stats] rooms=1 players=7"
    assert json.loads(after) == names
    assert "דנה 🎲" in after


def test_a_full_house_writes_50_names():
    text = activity.line(30, [f"p{n:03}" for n in range(60)])
    assert text.startswith("[stats] rooms=30 players=60 names=[")
    assert len(json.loads(text.split(" names=", 1)[1])) == 50


def test_bots_waiting_rooms_and_removed_players_do_not_count(lines):
    a, b, bot = person("ann"), person("ben"), person("Bot Easy 1", "easy")
    lobby, running = game(a, bot, status="waiting"), game(b, bot)
    for gid, pid in ((lobby, a), (lobby, bot), (running, bot)):
        ask(gid, pid)
    assert lines() == "[stats] rooms=0 players=0\n"
    ask(running, b)
    assert lines() == '[stats] rooms=1 players=1 names=["ben"]\n'
    db.run("UPDATE participants SET kicked = 1 WHERE player_id = ?", (b,))
    assert lines() == "[stats] rooms=0 players=0\n"


def test_the_last_line_reaches_0_when_everyone_just_disappears(lines):
    """No goodbye and no request from anyone ever again: the free server falls asleep 15 minutes later."""
    a = person("ann")
    gid = game(a)
    ask(gid, a)
    assert lines() == '[stats] rooms=1 players=1 names=["ann"]\n'
    db.run("UPDATE participants SET seen = ?", ((datetime.now(timezone.utc) - timedelta(seconds=WINDOW + 1)).isoformat(),))
    assert not activity.asked.is_set()
    assert lines() == "[stats] rooms=0 players=0\n"


def test_a_server_that_starts_during_a_game_says_so_at_once(lines):
    a = person("ann")
    ask(game(a), a)
    activity.asked.clear()  # this process hasn't been asked anything yet
    assert lines() == '[stats] rooms=1 players=1 names=["ann"]\n'


def test_the_database_is_left_alone_while_nobody_plays(lines, monkeypatch):
    assert lines() == "[stats] rooms=0 players=0\n"
    counted = []
    count = activity.playing
    monkeypatch.setattr(activity, "playing", lambda *args: counted.append(1) or count(*args))
    for _ in range(3):
        lines()
    assert not counted
    activity.asked.set()
    lines()
    assert counted == [1]


def test_a_failed_look_is_tried_again(lines, monkeypatch):
    def broken(*_):
        raise db.sqlite3.OperationalError("no answer")
    count = activity.playing
    monkeypatch.setattr(activity, "playing", broken)
    with pytest.raises(db.sqlite3.OperationalError):
        lines()
    monkeypatch.setattr(activity, "playing", count)
    assert lines() == "[stats] rooms=0 players=0\n"


# ---- The real server, as the image starts it ----
def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Running:
    """gunicorn with two server processes on a new SQLite file, and the lines it writes."""

    def __init__(self, folder):
        self.db, self.url = str(folder / "real.db"), f"http://127.0.0.1:{free_port()}"
        self.output, self.lines = [], queue.Queue()
        env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "gunicorn", "server:app", "-k", "uvicorn_worker.UvicornWorker",
             "-b", self.url.removeprefix("http://"), "--no-control-socket"],
            cwd=Path(__file__).parent, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
            env={**env, "OILTOFLY_DB": self.db, "WEB_CONCURRENCY": "2", "STATS_LOG_SECONDS": "0.3",
                 "PYTHONUNBUFFERED": "1"})
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            self.output.append(line)
            if "[stats]" in line:
                self.lines.put(line)

    def wait_for(self, wanted, meanwhile=lambda: None):
        until = time.monotonic() + 30
        while time.monotonic() < until:
            meanwhile()
            try:
                if self.lines.get(timeout=0.3) == wanted:
                    return
            except queue.Empty:
                pass
        raise AssertionError(f"no {wanted!r} in:\n{''.join(self.output)}")

    def call(self, path, token="", body=None):
        request = urllib.request.Request(self.url + path, None if body is None else json.dumps(body).encode(),
                                         {"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(request, timeout=10) as answer:
            return json.load(answer)

    def stop(self):
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            try:
                self.process.wait(20)
            except subprocess.TimeoutExpired:
                self.process.kill()


@pytest.mark.skipif(sys.platform == "win32", reason="gunicorn doesn't run on Windows")
def test_the_real_server_writes_the_line(tmp_path):
    server = Running(tmp_path)
    try:
        server.wait_for("[stats] rooms=0 players=0\n")
        for _ in range(100):  # until it answers
            try:
                server.call("/readyz")
                break
            except (urllib.error.URLError, ConnectionError):
                time.sleep(0.1)
        token = server.call("/players", body={"username": "Dana_דנה"})["token"]
        gid = server.call("/games", token, {"name": "Secret plan"})["id"]
        server.call(f"/games/{gid}/bots", token, {"level": "easy"})
        server.call(f"/games/{gid}/start", token, {})
        server.wait_for('[stats] rooms=1 players=1 names=["Dana_דנה"]\n',
                        lambda: server.call(f"/games/{gid}/stamp", token))
        # The player's phone is gone, without a goodbye: nothing asks any more, and the time passes.
        with sqlite3.connect(server.db, timeout=10) as con:
            con.execute("UPDATE participants SET seen = ?",
                        ((datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(),))
        server.wait_for("[stats] rooms=0 players=0\n")
    finally:
        server.stop()
    said = [line for line in server.output if "[stats]" in line]
    assert all(re.fullmatch(r"\[stats\] rooms=\d+ players=(0|\d+ names=\[.+\])\n", line) for line in said), said
    assert not any("Dana" in line for line in server.output if line not in said)  # the name is in no other line
    assert not any(secret in line for line in server.output for secret in ("Secret plan", token))

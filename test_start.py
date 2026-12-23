"""db.init() when several server processes start at the same moment on one new SQLite file, as gunicorn's do."""
import multiprocessing
import sqlite3
import threading
import time

import pytest

import db

pytestmark = pytest.mark.skipif(db.IS_POSTGRES, reason="about the SQLite file")

PROCESSES, ROUNDS = 4, 150


def start_together(folder, gate, failures):
    """One server process: starts on a new file in every round, at the same moment as the others."""
    for number in range(ROUNDS):
        db.SQLITE_PATH = f"{folder}/{number}.db"
        gate.wait()
        try:
            db.init()
        except Exception as error:
            failures.put(f"round {number}: {error!r}")


def test_processes_that_start_together_on_a_new_file_all_start(tmp_path):
    """The image runs two processes. One of them sometimes found the new file locked and stopped the whole server:
    "sqlite3.OperationalError: database is locked", in about 7 of 100 starts with two processes."""
    context = multiprocessing.get_context("spawn")
    gate, failures = context.Barrier(PROCESSES, timeout=60), context.Queue()
    processes = [context.Process(target=start_together, args=(str(tmp_path), gate, failures), daemon=True)
                 for _ in range(PROCESSES)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(120)
    failed = []
    while not failures.empty():
        failed.append(failures.get())
    assert not failed, f"{len(failed)} starts failed, such as {failed[0]}"
    assert [process.exitcode for process in processes] == [0] * PROCESSES
    for number in range(ROUNDS):
        raw = sqlite3.connect(tmp_path / f"{number}.db")
        tables = {name for name, in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"players", "games", "entries"} <= tables
        assert raw.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        raw.close()


@pytest.fixture
def locked_file(monkeypatch, tmp_path):
    """A new file that another connection holds."""
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "locked.db"))
    holder = sqlite3.connect(db.SQLITE_PATH, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    yield holder
    holder.close()


def test_a_start_waits_for_a_locked_file(locked_file):
    release = threading.Timer(1.5, locked_file.execute, ["COMMIT"])  # longer than one try waits
    release.start()
    db.init()
    release.join()
    assert db.one("SELECT COUNT(*) AS n FROM players")["n"] == 0


def test_a_start_gives_up_on_a_file_that_stays_locked(locked_file, monkeypatch):
    monkeypatch.setattr(db, "SQLITE_START_WAIT", 0.5)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        db.init()


def test_a_start_fails_at_once_on_any_other_error(monkeypatch, tmp_path):
    begun = time.monotonic()
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "no such folder" / "new.db"))
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        db.init()
    (tmp_path / "text.db").write_text("this is not a database " * 100)
    monkeypatch.setattr(db, "SQLITE_PATH", str(tmp_path / "text.db"))
    with pytest.raises(sqlite3.DatabaseError, match="not a database"):
        db.init()
    assert time.monotonic() - begun < 1

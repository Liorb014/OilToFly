"""Database access: PostgreSQL when DATABASE_URL is set, otherwise a local SQLite file."""
import atexit
import os
import random
import select
import sqlite3
import time
from contextlib import contextmanager

DATABASE_URL = os.getenv("DATABASE_URL", "")
SQLITE_PATH = os.getenv("OILTOFLY_DB", "oiltofly_v4.db")
IS_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))

if IS_POSTGRES:
    import psycopg
    from psycopg import IsolationLevel
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    IntegrityError = psycopg.IntegrityError
else:
    IntegrityError = sqlite3.IntegrityError

TABLES = [
    """CREATE TABLE IF NOT EXISTS players (
  id {id}, username TEXT NOT NULL, country TEXT, token_hash TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS games (
  id {id}, name TEXT NOT NULL, host_id INTEGER NOT NULL REFERENCES players(id),
  status TEXT NOT NULL DEFAULT 'waiting', max_players INTEGER NOT NULL CHECK (max_players BETWEEN 2 AND 5),
  map TEXT NOT NULL, length TEXT NOT NULL, state TEXT, version INTEGER NOT NULL DEFAULT 0,
  winner_id INTEGER REFERENCES players(id), created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS participants (
  game_id INTEGER NOT NULL REFERENCES games(id), player_id INTEGER NOT NULL REFERENCES players(id),
  seat INTEGER NOT NULL, score INTEGER NOT NULL DEFAULT 0, planes INTEGER NOT NULL DEFAULT 0,
  routes TEXT NOT NULL DEFAULT '[]', cards TEXT NOT NULL DEFAULT '[]', tickets TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (game_id, player_id), UNIQUE (game_id, seat))""",
    """CREATE TABLE IF NOT EXISTS moves (
  game_id INTEGER NOT NULL REFERENCES games(id), move_number INTEGER NOT NULL,
  player_id INTEGER NOT NULL REFERENCES players(id), description TEXT NOT NULL,
  score_after INTEGER NOT NULL, planes_after INTEGER NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY (game_id, move_number))""",
    """CREATE TABLE IF NOT EXISTS messages (
  id {id}, game_id INTEGER REFERENCES games(id), from_id INTEGER NOT NULL REFERENCES players(id),
  to_id INTEGER REFERENCES players(id), kind TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL,
  seen INTEGER NOT NULL DEFAULT 0)""",
    # Small notes the server keeps for itself, such as the size the last cleanup saw (cleanup.py).
    """CREATE TABLE IF NOT EXISTS housekeeping (name TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    # Open tabs of the game, for the owner's activity page: a random id each tab makes, and when it last said
    # it is open (server.py /here). Rows older than a few minutes are deleted as new ones come in.
    """CREATE TABLE IF NOT EXISTS visitors (id TEXT PRIMARY KEY, seen TEXT NOT NULL)""",
    # Every entry to the owner's games, for the history on that page (entries.py).
    # inside: 1 while they are still in; people: more than 1 only in old rows about a whole group;
    # source: 'live', or for older entries where they were put together from: 'log', 'games'.
    """CREATE TABLE IF NOT EXISTS entries (
  id TEXT PRIMARY KEY, game TEXT NOT NULL, kind TEXT NOT NULL, started TEXT NOT NULL, ended TEXT NOT NULL,
  inside INTEGER NOT NULL DEFAULT 0, people INTEGER NOT NULL DEFAULT 1, source TEXT NOT NULL DEFAULT 'live')""",
    # The owner's browsers that get a notification for each entry (push.py): the address of the browser's push service,
    # its public key and secret for sealing messages, and which STATS_KEY turned it on (a digest).
    """CREATE TABLE IF NOT EXISTS phones (address TEXT PRIMARY KEY, p256dh TEXT NOT NULL, auth TEXT NOT NULL,
  owner TEXT NOT NULL, added TEXT NOT NULL)""",
]

# Columns added after the first version; existing databases get them on start.
COLUMNS = [
    ("players", "bot", "TEXT"),  # easy / medium / hard for computer players, empty for people
    ("players", "premium", "INTEGER NOT NULL DEFAULT 0"),
    ("players", "color", "TEXT"),
    ("players", "avatar", "TEXT"),  # "image/jpeg,<base64>"
    ("players", "avatar_at", "TEXT"),
    ("participants", "seen", "TEXT"),  # last time this player's screen asked about the game
    ("participants", "kicked", "INTEGER NOT NULL DEFAULT 0"),
    ("games", "private", "INTEGER NOT NULL DEFAULT 0"),
    ("games", "code", "TEXT"),
    ("games", "rematch_id", "INTEGER"),
    ("players", "entry", "TEXT"),  # the player's latest row in entries
    ("entries", "name", "TEXT"),  # the name a player went in with; empty for visitors and most older rows
    ("phones", "app", "INTEGER NOT NULL DEFAULT 0"),  # 1: the Game Leads app; while there is one, browsers get nothing
    ("visitors", "entry", "TEXT"),  # this tab's row in entries, or 'played' once it has been in a game
]

# Made after COLUMNS, as an index may use an added column.
INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS players_name ON players (lower(username))",
    "CREATE INDEX IF NOT EXISTS games_status ON games (status, id)",
    "CREATE INDEX IF NOT EXISTS games_code ON games (code)",
    "CREATE INDEX IF NOT EXISTS participants_player ON participants (player_id)",
    "CREATE INDEX IF NOT EXISTS messages_game ON messages (game_id, id)",
    "CREATE INDEX IF NOT EXISTS messages_to ON messages (to_id, from_id, id)",
    "CREATE INDEX IF NOT EXISTS entries_started ON entries (started)",
]

_pool = None


def pool():
    global _pool
    if _pool is None:
        # connect_timeout: after a database restart a new connection can hang with no answer, and psycopg would wait
        # 130 s. The pool reconnects with 3 threads, so 3 such hangs left the game without connections for 2 minutes.
        _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=int(os.getenv("DB_POOL_SIZE", "10")),
                               kwargs={"row_factory": dict_row, "connect_timeout": 5}, check=still_open,
                               timeout=10, open=True)
        atexit.register(_pool.close)
    return _pool


def still_open(raw):
    """The pool's check before it lends a connection, without a trip to the database. An idle connection has nothing
    to read, so anything waiting on its socket means the database hung up (it restarted, say). Closing it makes the
    pool open a new one, so the request waits a moment instead of failing."""
    fd = raw.fileno()
    if hasattr(select, "poll"):  # Linux: select() can't watch descriptors above 1023
        waiting = select.poll()
        waiting.register(fd, select.POLLIN)
        closed = bool(waiting.poll(0))
    else:
        closed = bool(select.select([fd], [], [], 0)[0])
    if closed:
        raw.close()
        raise psycopg.OperationalError("the database closed this connection")


class Connection:
    """Gives both databases the same small interface. SQL is written with ? placeholders."""

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return self.raw.execute(sql.replace("?", "%s") if IS_POSTGRES else sql, params)

    def one(self, sql, params=()):
        return self.execute(sql, params).fetchone()

    def all(self, sql, params=()):
        return self.execute(sql, params).fetchall()


@contextmanager
def _postgres(autocommit, isolation=None, read_only=None):
    with pool().connection() as raw:  # commits on success, rolls back on error
        # psycopg puts these in the BEGIN it sends before the first query, so a read begins in one trip:
        # "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY". With autocommit there is no BEGIN or COMMIT at all.
        # Connections go back to the pool as they are, so set what this use needs (only changes cost anything).
        if raw.autocommit != autocommit:
            raw.autocommit = autocommit
        if raw.isolation_level != isolation:
            raw.isolation_level = isolation
        if raw.read_only != read_only:
            raw.read_only = read_only
        yield Connection(raw)


def _sqlite():
    raw = sqlite3.connect(SQLITE_PATH, timeout=10, isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
    return raw


@contextmanager
def transaction(write=False):
    if IS_POSTGRES:
        if write:
            with _postgres(False) as con:
                yield con
        else:  # every query in one read sees the same moment
            with _postgres(False, IsolationLevel.REPEATABLE_READ, True) as con:
                yield con
        return
    raw = _sqlite()
    try:
        # IMMEDIATE locks before reading, so two requests can't take the same seat or turn.
        raw.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield Connection(raw)
        raw.execute("COMMIT")
    except BaseException:
        if raw.in_transaction:
            raw.execute("ROLLBACK")
        raise
    finally:
        raw.close()


# One statement on its own: the database runs it as a transaction by itself, so it needs no BEGIN or COMMIT
# (one trip instead of three). Only for a single statement: two in a row would not see the same moment.
@contextmanager
def _alone():
    if IS_POSTGRES:
        with _postgres(True) as con:
            yield con
        return
    raw = _sqlite()
    try:
        yield Connection(raw)
    finally:
        raw.close()


def one(sql, params=()):
    """The first row of one statement on its own, or None."""
    with _alone() as con:
        return con.one(sql, params)


def rows(sql, params=()):
    """Every row of one statement on its own."""
    with _alone() as con:
        return con.all(sql, params)


def run(sql, params=()):
    """One change on its own, saved at once."""
    with _alone() as con:
        con.execute(sql, params)


SQLITE_START_WAIT = 10  # seconds a starting process keeps trying while others hold the SQLite file


def _use_wal():
    """Switches the SQLite file to write-ahead logging, so reads don't wait for a write.

    Server processes that start together switch the same new file at the same moment. When two of them hold it, each
    waiting for the other to let go, SQLite tells one "database is locked" at once, whatever its timeout, as waiting
    would never end. So let go of the file, wait a moment and try again. Any other error still stops the start."""
    give_up = time.monotonic() + SQLITE_START_WAIT
    while True:
        raw = sqlite3.connect(SQLITE_PATH, timeout=1)
        try:
            raw.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as error:
            # The low byte is the kind of error; the rest says more about it (SQLITE_BUSY_RECOVERY, for example).
            if error.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or time.monotonic() >= give_up:
                raise
        finally:
            raw.close()
        time.sleep(random.uniform(0.01, 0.05))  # not the same wait for all, or they would meet again


def init():
    """Makes the tables, columns and indexes that are missing, and only those.

    PostgreSQL locks a table for ADD COLUMN IF NOT EXISTS (no reads or writes) and CREATE INDEX IF NOT EXISTS
    (no writes) even when the column or index is already there, until the transaction ends. A copy starting
    during a rolling update would then hold up, or deadlock with, the players the old copies are serving.
    CREATE TABLE IF NOT EXISTS takes no lock on a table that exists."""
    if not IS_POSTGRES:
        _use_wal()
    id_type = "SERIAL PRIMARY KEY" if IS_POSTGRES else "INTEGER PRIMARY KEY"
    with transaction(write=True) as con:
        if IS_POSTGRES:  # several server copies may start at the same moment
            con.execute("SELECT pg_advisory_xact_lock(724001)")
        for statement in TABLES:
            con.execute(statement.format(id=id_type))
        if IS_POSTGRES:
            columns = {(row["table_name"], row["column_name"]) for row in con.all(
                "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()")}
            indexes = {row["indexname"] for row in con.all(
                "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")}
        else:
            columns = {(table, row["name"]) for table in {t for t, _, _ in COLUMNS}
                       for row in con.all(f"PRAGMA table_info({table})")}
            indexes = {row["name"] for row in con.all("SELECT name FROM sqlite_master WHERE type = 'index'")}
        for table, column, kind in COLUMNS:
            if (table, column) not in columns:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
        for statement in INDEXES:
            if statement.split(" ON ")[0].split()[-1] not in indexes:  # the index's name
                con.execute(statement)

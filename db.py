"""Database access: PostgreSQL when DATABASE_URL is set, otherwise a local SQLite file."""
import atexit
import os
import sqlite3
from contextlib import contextmanager

DATABASE_URL = os.getenv("DATABASE_URL", "")
SQLITE_PATH = os.getenv("OILTOFLY_DB", "oiltofly_v4.db")
IS_POSTGRES = DATABASE_URL.startswith(("postgres://", "postgresql://"))

if IS_POSTGRES:
    import psycopg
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
]

# Made after COLUMNS, as an index may use an added column.
INDEXES = [
    "CREATE UNIQUE INDEX IF NOT EXISTS players_name ON players (lower(username))",
    "CREATE INDEX IF NOT EXISTS games_status ON games (status, id)",
    "CREATE INDEX IF NOT EXISTS games_code ON games (code)",
    "CREATE INDEX IF NOT EXISTS participants_player ON participants (player_id)",
    "CREATE INDEX IF NOT EXISTS messages_game ON messages (game_id, id)",
    "CREATE INDEX IF NOT EXISTS messages_to ON messages (to_id, from_id, id)",
]

_pool = None


def pool():
    global _pool
    if _pool is None:
        _pool = ConnectionPool(DATABASE_URL, min_size=1, max_size=int(os.getenv("DB_POOL_SIZE", "10")),
                               kwargs={"row_factory": dict_row}, check=ConnectionPool.check_connection,
                               timeout=10, open=True)
        atexit.register(_pool.close)
    return _pool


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
def transaction(write=False):
    if IS_POSTGRES:
        with pool().connection() as raw:  # commits on success, rolls back on error
            if not write:  # every query in one read sees the same moment
                raw.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield Connection(raw)
        return
    raw = sqlite3.connect(SQLITE_PATH, timeout=10, isolation_level=None)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON")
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


def init():
    """Makes the tables, columns and indexes that are missing, and only those.

    PostgreSQL locks a table for ADD COLUMN IF NOT EXISTS (no reads or writes) and CREATE INDEX IF NOT EXISTS
    (no writes) even when the column or index is already there, until the transaction ends. A copy starting
    during a rolling update would then hold up, or deadlock with, the players the old copies are serving.
    CREATE TABLE IF NOT EXISTS takes no lock on a table that exists."""
    if not IS_POSTGRES:
        raw = sqlite3.connect(SQLITE_PATH)
        raw.execute("PRAGMA journal_mode = WAL")
        raw.close()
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

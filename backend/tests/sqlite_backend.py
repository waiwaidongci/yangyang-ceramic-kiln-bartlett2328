"""Adapter exposing the small psycopg-shaped API the models use over sqlite3."""
import datetime
import json
import sqlite3
import tempfile
import uuid
from pathlib import Path

from psycopg.types.json import Jsonb


class Row(dict):
    """Dictionary row that also supports attribute-style column access."""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error


def _translate(sql):
    # psycopg placeholders and row-lock syntax not understood by sqlite.
    return sql.replace("%s", "?").replace(" FOR UPDATE", "")


class Connection:
    def __init__(self, raw):
        self._raw = raw
        self._raw.row_factory = sqlite3.Row
        # Per-connection savepoint nesting depth; sqlite3.Connection itself
        # cannot carry custom attributes, so the wrapper owns the counter.
        self._savepoint_depth = 0

    def execute(self, sql, params=()):
        # Expand psycopg array predicates ("col = ANY(%s)") into sqlite IN.
        while "ANY(%s)" in sql:
            index = sql.index("ANY(%s)")
            head = sql.rfind("=", 0, index)
            placeholders = None
            for position, param in enumerate(params):
                if isinstance(param, (list, tuple)):
                    placeholders = position
                    break
            if placeholders is None:
                raise ValueError("ANY predicate requires an array parameter")
            array = params[placeholders]
            sql = sql[:head] + " IN (" + ",".join("?" for _ in array) + ")" + sql[index + len("ANY(%s)"):]
            params = tuple(params[:placeholders]) + tuple(array) + tuple(params[placeholders + 1:])

        translated_params = []
        for param in params:
            if isinstance(param, Jsonb):
                translated_params.append(json.dumps(param.obj, ensure_ascii=False))
            elif isinstance(param, uuid.UUID):
                translated_params.append(str(param))
            else:
                translated_params.append(param)
        cursor = self._raw.execute(_translate(sql), tuple(translated_params))
        return Cursor(cursor)

    def commit(self):
        self._raw.commit()

    def rollback(self):
        self._raw.rollback()

    def transaction(self):
        """psycopg-style transaction block, backed by nested savepoints."""
        return _Transaction(self)

    def close(self):
        self._raw.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        # Mirror psycopg's connection context: close the connection without
        # committing on its own. Explicit transaction() blocks own commit/rollback.
        self._raw.close()
        return False


class _Transaction:
    def __init__(self, connection):
        self._connection = connection
        self._depth = 0
        self._name = None

    def __enter__(self):
        raw = self._connection._raw
        self._depth = self._connection._savepoint_depth
        self._name = f"sp_{self._depth}"
        if self._depth == 0:
            # BEGIN IMMEDIATE makes the outermost block take the write lock up
            # front, so concurrent transactions queue at entry instead of
            # deadlocking on a later read-to-write upgrade (sqlite allows only
            # one writer). This mirrors the PostgreSQL FOR UPDATE serialization.
            raw.execute("BEGIN IMMEDIATE")
        raw.execute(f"SAVEPOINT {self._name}")
        self._connection._savepoint_depth = self._depth + 1
        return self

    def __exit__(self, exc_type, exc, tb):
        raw = self._connection._raw
        if exc_type is None:
            raw.execute(f"RELEASE SAVEPOINT {self._name}")
        else:
            raw.execute(f"ROLLBACK TO SAVEPOINT {self._name}")
        self._connection._savepoint_depth = self._depth
        if self._depth == 0:
            # Outermost block ends the immediate-write transaction.
            raw.execute("COMMIT" if exc_type is None else "ROLLBACK")
        return False


class Cursor:
    # Columns that psycopg returns as native UUIDs; the adapter restores them
    # so service-layer comparisons match real PostgreSQL behavior.
    UUID_COLUMNS = frozenset({
        "id", "dataset_id", "created_by", "withdrawn_by",
        "left_batch_id", "right_batch_id", "actor_id", "reviewer_id", "run_id",
        "schedule_id", "slot_id", "submission_id",
    })
    # Columns stored as JSON text in the sqlite harness; psycopg would return
    # jsonb columns as parsed Python objects.
    JSON_COLUMNS = frozenset({"snapshot", "report", "parameters", "rows", "details",
                              "fired_planned", "fired_substituted", "held"})

    def __init__(self, cursor):
        self._cursor = cursor

    def _convert(self, column_name, value):
        if value is not None and column_name in self.UUID_COLUMNS:
            try:
                return uuid.UUID(str(value))
            except (ValueError, TypeError):
                return value
        if value is not None and column_name in self.JSON_COLUMNS and isinstance(value, str):
            try:
                return json.loads(value)
            except (ValueError, TypeError):
                return value
        return value

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        keys = row.keys()
        return Row({key: self._convert(key, row[key]) for key in keys})

    def fetchall(self):
        rows = self._cursor.fetchall()
        return [Row({key: self._convert(key, row[key]) for key in row.keys()}) for row in rows]


class FakePool:
    """Drop-in for psycopg_pool.ConnectionPool backed by a shared sqlite file.

    Each checkout opens its own connection so concurrent test threads get real
    database transactions.  WAL mode plus ``busy_timeout`` make two writers
    block-and-serialize rather than deadlocking, mirroring the effect of the
    PostgreSQL ``FOR UPDATE`` row locks used by the production models.
    """

    def __init__(self):
        directory = tempfile.mkdtemp(prefix="naming-sqlite-")
        self.path = str(Path(directory) / "test.db")
        bootstrap = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        bootstrap.execute("PRAGMA busy_timeout = 30000")
        bootstrap.execute("PRAGMA journal_mode = WAL")
        bootstrap.execute("PRAGMA foreign_keys = ON")
        bootstrap.create_function("now", 0, self._now)
        bootstrap.close()
        self._directory = directory

    @staticmethod
    def _now():
        return datetime.datetime.utcnow().isoformat()

    def connection(self):
        # isolation_level=None puts sqlite in autocommit so transaction
        # boundaries are driven entirely by our explicit savepoint blocks,
        # matching psycopg's conn.transaction() semantics in the harness.
        raw = sqlite3.connect(self.path, timeout=30, check_same_thread=False,
                              isolation_level=None)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA busy_timeout = 30000")
        raw.execute("PRAGMA foreign_keys = ON")
        raw.create_function("now", 0, self._now)
        return Connection(raw)

    def open(self, wait=False):
        return None

    def close(self):
        # The temp directory is cleaned up by the OS; tests create fresh pools.
        return None

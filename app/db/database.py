import sqlite3
from pathlib import Path


SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def open_connection(path: str | Path) -> sqlite3.Connection:
    """Open a configured connection. The caller owns its lifetime."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(path)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL").fetchone()
    except BaseException:
        connection.close()
        raise
    return connection


def connect(path: str | Path) -> sqlite3.Connection:
    """Initialize the schema at startup or when opening a standalone database."""
    connection = open_connection(path)
    try:
        schema = SCHEMA_PATH.read_text(encoding="utf-8")
        connection.executescript("BEGIN;\n" + schema + "\nCOMMIT;")
    except BaseException:
        connection.close()
        raise
    return connection

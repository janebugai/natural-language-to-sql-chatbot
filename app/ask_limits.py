"""Shared fixed-window request budgets for the local web service."""
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

WINDOW_SECONDS = 60
PER_CLIENT_LIMIT = 10
TOTAL_LIMIT = 60


def reserve_request(database: Path, client: str) -> int | None:
    """Reserve capacity atomically across workers, or return retry seconds."""
    with closing(sqlite3.connect(database, timeout=1)) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS ask_requests (
                window INTEGER NOT NULL,
                client TEXT NOT NULL
            )
        """)
        connection.execute("BEGIN IMMEDIATE")
        now = time.time()
        window = int(now // WINDOW_SECONDS)
        connection.execute("DELETE FROM ask_requests WHERE window != ?", (window,))
        total, client_count = connection.execute(
            "SELECT COUNT(*), COUNT(CASE WHEN client = ? THEN 1 END) FROM ask_requests",
            (client,),
        ).fetchone()
        if total >= TOTAL_LIMIT or client_count >= PER_CLIENT_LIMIT:
            return math.ceil((window + 1) * WINDOW_SECONDS - now)

        connection.execute(
            "INSERT INTO ask_requests (window, client) VALUES (?, ?)", (window, client)
        )
        return None

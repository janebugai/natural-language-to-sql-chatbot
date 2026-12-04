"""
Database helpers: schema introspection and safe, read-only SQL execution.

Runs against DuckDB (demo.duckdb at the repo root), which is built by the
dbt project in dbt/ â€” see the README for how to (re)build it. Connections
are opened read-only, so nothing in this process can ever write to it, on
top of the SQL-level checks below.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import duckdb

from app.query_worker import MAX_ROWS, UnsafeQueryError, validate_sql

DB_PATH = Path(__file__).parent.parent / "demo.duckdb"

# dbt's raw seed tables (raw_categories, raw_orders, ...) live in the same
# database as the marts the app actually queries. They're an implementation
# detail of the build, not part of the schema the app or the LLM should
# ever see.
_HIDDEN_TABLE_PATTERN = "raw_%"

QUERY_TIMEOUT_SECONDS = 5
_QUERY_WORKER = Path(__file__).with_name("query_worker.py")


def get_connection() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(DB_PATH), read_only=True)


def get_schema_description() -> str:
    """
    Returns a plain-text description of every table and its columns,
    suitable for dropping straight into an LLM prompt. This is the
    "full schema" fallback path; when RAG_ENABLED is set, most requests
    use retrieved context instead of this.
    """
    conn = get_connection()
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "select table_name from duckdb_tables() "
                "where schema_name = 'main' and not internal "
                f"and table_name not like '{_HIDDEN_TABLE_PATTERN}' "
                "order by table_name"
            ).fetchall()
        ]

        lines = []
        for table in tables:
            cols = conn.execute(
                "select column_name, data_type from duckdb_columns() "
                "where schema_name = 'main' and table_name = ? order by column_index",
                [table],
            ).fetchall()
            col_descs = [f"{name} {dtype}" for name, dtype in cols]

            fks = conn.execute(
                "select constraint_column_names, referenced_table, referenced_column_names "
                "from duckdb_constraints() where schema_name = 'main' and table_name = ? "
                "and constraint_type = 'FOREIGN KEY'",
                [table],
            ).fetchall()
            fk_descs = [
                f"{fk_cols[0]} -> {ref_table}.{ref_cols[0]}"
                for fk_cols, ref_table, ref_cols in fks
            ]

            lines.append(f"TABLE {table} ({', '.join(col_descs)})")
            if fk_descs:
                lines.append(f"  foreign keys: {', '.join(fk_descs)}")
        return "\n".join(lines)
    finally:
        conn.close()


def run_query(sql: str) -> list[dict]:
    """Run untrusted model SQL in a separately timed, credential-free process."""
    # Windows needs SystemRoot to initialize some system libraries.
    worker_env = {"SystemRoot": os.environ["SystemRoot"]} if "SystemRoot" in os.environ else {}
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(_QUERY_WORKER), str(DB_PATH)],
            input=sql,
            capture_output=True,
            encoding="utf-8",
            timeout=QUERY_TIMEOUT_SECONDS,
            env=worker_env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"Query took longer than {QUERY_TIMEOUT_SECONDS}s and was cancelled.") from exc

    if result.returncode != 0:
        raise RuntimeError("The query worker exited unexpectedly.")

    response = json.loads(result.stdout)
    if "unsafe" in response:
        raise UnsafeQueryError(response["unsafe"])
    if "error" in response:
        raise RuntimeError(response["error"])
    return response["rows"]

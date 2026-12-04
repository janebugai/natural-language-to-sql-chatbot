"""Safety validation and query execution (app/db.py)."""
from __future__ import annotations

import pytest

from app.db import UnsafeQueryError, get_schema_description, run_query, validate_sql


@pytest.mark.parametrize("bad_sql", [
    "DROP TABLE orders",
    "DELETE FROM orders",
    "UPDATE orders SET status = 'x'",
    "INSERT INTO orders VALUES (1)",
    "CREATE TABLE hack (x int)",
    "ALTER TABLE orders ADD COLUMN x int",
    "TRUNCATE orders",
    "ATTACH 'other.db' AS other",
    "COPY orders TO 'out.csv'",
    "INSTALL httpfs",
    "LOAD httpfs",
    "SELECT 1; DROP TABLE orders",  # stacked statement
])
def test_unsafe_statements_are_rejected(bad_sql):
    with pytest.raises(UnsafeQueryError):
        validate_sql(bad_sql)


@pytest.mark.parametrize("good_sql", [
    "SELECT * FROM orders",
    "  select * from orders  ",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT * FROM orders;",  # trailing semicolon alone is fine, just stripped
])
def test_safe_selects_pass_validation(good_sql):
    validate_sql(good_sql)  # must not raise


def test_run_query_caps_rows():
    from app import db
    rows = run_query(f"SELECT * FROM order_items LIMIT {db.MAX_ROWS * 10}")
    assert len(rows) <= db.MAX_ROWS


def test_run_query_rejects_unsafe_sql():
    with pytest.raises(UnsafeQueryError):
        run_query("DROP TABLE orders")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM raw_orders",
    "SELECT * FROM stg_orders",
    "SELECT * FROM information_schema.tables",
    "SELECT * FROM range(10)",
])
def test_query_worker_rejects_sources_outside_reporting_policy(sql):
    with pytest.raises(UnsafeQueryError):
        run_query(sql)


def test_run_query_supports_reporting_ctes_and_aggregates():
    rows = run_query("""
        WITH totals AS (
            SELECT o.customer_id, ROUND(SUM(i.net_amount), 2) AS revenue
            FROM orders AS o JOIN order_items AS i ON o.order_id = i.order_id
            WHERE o.status = 'completed'
            GROUP BY o.customer_id
        )
        SELECT revenue FROM totals ORDER BY revenue DESC LIMIT 1
    """)
    assert len(rows) == 1
    assert rows[0]["revenue"] > 0


def test_run_query_enforces_process_timeout(monkeypatch):
    from app import db
    monkeypatch.setattr(db, "QUERY_TIMEOUT_SECONDS", 0)
    with pytest.raises(TimeoutError):
        run_query("SELECT * FROM orders")


def test_schema_description_hides_dbt_raw_seed_tables():
    schema = get_schema_description()
    assert "raw_" not in schema


def test_schema_description_lists_all_8_real_tables():
    schema = get_schema_description()
    assert schema.count("TABLE ") == 8

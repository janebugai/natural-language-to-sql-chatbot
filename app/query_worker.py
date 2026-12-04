"""Validate and execute one reporting query in a dedicated process."""
import json
import sys
from datetime import date, datetime, time
from decimal import Decimal

import duckdb
from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

MAX_ROWS = 200
REPORTING_TABLES = frozenset({
    "categories", "customers", "order_items", "orders",
    "products", "returns", "reviews", "shipments",
})
REPORTING_FUNCTIONS = frozenset({
    "ABS", "AVG", "CAST", "CEIL", "COALESCE", "CONCAT", "COUNT",
    "CURRENT_DATE", "CURRENT_TIMESTAMP", "DATE_ADD", "DATE_DIFF", "DATE_PART",
    "DATE_SUB", "DATE_TRUNC", "EXTRACT", "FLOOR", "GREATEST", "IF",
    "LEAST", "LENGTH", "LOWER", "MAX", "MEDIAN", "MIN", "NULLIF",
    "POWER", "ROUND", "ROW_NUMBER", "RANK", "DENSE_RANK", "LAG", "LEAD",
    "STRFTIME", "SUBSTRING", "SUM", "TRIM", "TRY_CAST", "UPPER",
    # SQLGlot normalizes several DuckDB function names to portable names.
    "DATEDIFF", "TIMESTAMP_TRUNC", "TIME_TO_STR", "TS_OR_DS_ADD",
    "TS_OR_DS_DIFF", "TS_OR_DS_TO_DATE", "STR_TO_TIME",
})


class UnsafeQueryError(Exception):
    """The query is outside the reporting policy."""


def validate_sql(sql: str) -> str:
    """Allow a single select over reporting tables, CTEs and derived queries."""
    try:
        statements = parse(sql, read="duckdb")
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.SetOperation)):
            raise UnsafeQueryError("Only one reporting SELECT is allowed.")
        query = statements[0]
        if query.find(exp.Into) or any(
            clause.args.get("recursive") for clause in query.find_all(exp.With)
        ):
            raise UnsafeQueryError("SELECT INTO and recursive CTEs are unavailable.")
        for scope in traverse_scope(query):
            for _, source in scope.selected_sources.values():
                if isinstance(source, Scope) and isinstance(source.expression, (exp.Select, exp.SetOperation)):
                    continue
                if (
                    not isinstance(source, exp.Table)
                    or not isinstance(source.this, exp.Identifier)
                    or source.catalog
                    or source.db.lower() not in ("", "main")
                    or source.name.lower() not in REPORTING_TABLES
                ):
                    raise UnsafeQueryError("Only approved reporting tables are allowed.")
        for function in query.find_all(exp.Func):
            name = function.name.upper() if isinstance(function, exp.Anonymous) else function.sql_name()
            if name not in REPORTING_FUNCTIONS:
                raise UnsafeQueryError("Only approved reporting functions are allowed.")
        # Execute the checked syntax tree rather than the original input text.
        return query.sql(dialect="duckdb", comments=False, unsupported_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError) as exc:
        raise UnsafeQueryError("SQL could not be validated as a reporting query.") from exc


def execute(sql: str, database_path: str) -> list[dict]:
    safe_sql = validate_sql(sql)
    config = {
        "enable_external_access": "false",
        "autoload_known_extensions": "false",
        "autoinstall_known_extensions": "false",
        "allow_community_extensions": "false",
        "allow_persistent_secrets": "false",
        "memory_limit": "128MB",
        "threads": "1",
        "temp_directory": "",
    }
    with duckdb.connect(database_path, read_only=True, config=config) as conn:
        conn.execute("SET lock_configuration = true")
        statements = conn.extract_statements(safe_sql)
        if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
            raise UnsafeQueryError("DuckDB must recognize exactly one SELECT.")
        cursor = conn.execute(statements[0])
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchmany(MAX_ROWS)]


def serialize_value(value: object) -> str | float:
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def main() -> None:
    try:
        response = {"rows": execute(sys.stdin.buffer.read().decode("utf-8"), sys.argv[1])}
    except UnsafeQueryError as exc:
        response = {"unsafe": str(exc)}
    except duckdb.Error as exc:
        response = {"error": str(exc)}
    print(json.dumps(response, default=serialize_value))


if __name__ == "__main__":
    main()

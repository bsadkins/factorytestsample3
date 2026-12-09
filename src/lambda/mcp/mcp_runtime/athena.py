"""Bounded Athena queries restricted to the processed-case table."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from functools import cached_property
from typing import Any

from sqlglot import ErrorLevel, exp, parse
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

CATALOG = "AwsDataCatalog"
TABLE = "case_summary"
MAX_ROWS = 200
MAX_SQL_BYTES = 4096
MAX_COLUMNS = 32
MAX_CELL_CHARS = 2048
MAX_RESULT_CHARS = 65536

# Syntax is deliberately closed; new expressions/functions require review. No
# table functions, external Lambda functions, UDFs, UNNEST, scripts or hints.
_NODES = frozenset("""
    Select From Table TableAlias Identifier Column Star Alias Literal Null Boolean
    Where And Or Not Paren EQ NEQ GT GTE LT LTE Between In Is Like ILike
    Group Having Order Ordered Limit Offset Distinct With CTE Subquery Join
    Add Sub Mul Div Mod Neg Case If Cast TryCast DataType DataTypeParam
    Filter Window WindowSpec Tuple Interval Var
""".split())
_FUNCTIONS = frozenset("""
    ABS APPROX_DISTINCT AVG COALESCE COUNT DATE DATE_ADD DATE_DIFF DATE_FORMAT DATE_PARSE
    DATE_TRUNC DAY DAY_OF_MONTH DAY_OF_WEEK EXTRACT FLOOR FROM_ISO8601_TIMESTAMP
    GREATEST LEAST LENGTH LOWER MAX MIN MONTH NULLIF ROUND SUBSTRING SUM TRIM TRY UPPER YEAR
""".split())
_NAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")
_METADATA = re.compile(
    r"(DESCRIBE|SHOW\s+COLUMNS\s+(?:FROM|IN))\s+"
    r"([a-zA-Z_][a-zA-Z0-9_.]*)\s*;?\s*\Z", re.IGNORECASE,
)


class InvalidArguments(ValueError):
    """The caller supplied an invalid or unsupported tool argument."""


class QueryUnavailable(RuntimeError):
    """Athena did not return a usable result within the configured bounds."""


def read_only_sql(sql: str, database: str, rows: int) -> str:
    """Parse one bounded SELECT/CTE or canonicalise safe table metadata SQL."""
    if len(sql.encode("utf-8")) > MAX_SQL_BYTES:
        raise InvalidArguments("SQL exceeds the 4096-byte limit.")
    if not _NAME.fullmatch(database) or not 1 <= rows <= MAX_ROWS:
        raise InvalidArguments("Invalid database configuration or row limit.")
    sql = sql.strip()
    allow = {TABLE, f"{database}.{TABLE}", f"{CATALOG}.{database}.{TABLE}"}
    allow = {name.lower() for name in allow}
    metadata = _METADATA.fullmatch(sql)
    if metadata and metadata[2].lower() in allow:
        if metadata[1].upper() == "DESCRIBE":
            return f"DESCRIBE {database}.{TABLE}"
        return f"SHOW COLUMNS FROM {database}.{TABLE}"
    if re.fullmatch(r"SHOW\s+TABLES\s*;?", sql, re.IGNORECASE):
        return f"SHOW TABLES IN {database} '{TABLE}'"
    try:
        statements = parse(sql, read="trino", error_level=ErrorLevel.RAISE)
        if len(statements) != 1 or not isinstance(statements[0], exp.Select):
            raise InvalidArguments("Use one SELECT, WITH, SHOW TABLES, SHOW COLUMNS or DESCRIBE.")
        statement = statements[0]
        nodes = list(statement.walk())
        if len(nodes) > 256:
            raise InvalidArguments("SQL exceeds the expression limit.")
        for node in nodes:
            if isinstance(node, (exp.With, exp.CTE)):
                if node.args.get("recursive") or node.args.get("materialized") is not None:
                    raise InvalidArguments("Recursive or materialised CTEs are not supported.")
            if isinstance(node, exp.Identifier) and not _NAME.fullmatch(node.name):
                raise InvalidArguments("Unsupported SQL identifier.")
            if type(node).__name__ in _NODES:
                continue
            if isinstance(node, exp.Func):
                name = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
                if name.upper() in _FUNCTIONS:
                    continue
            raise InvalidArguments("SQL uses an unsupported expression or function.")
        visited: set[int] = set()
        tables: list[exp.Table] = []
        for scope in traverse_scope(statement):
            for source_node, source in scope.selected_sources.values():
                if isinstance(source_node, exp.Table):
                    visited.add(id(source_node))
                    if isinstance(source, exp.Table):
                        tables.append(source_node)
                    elif source_node.db or source_node.catalog:
                        raise InvalidArguments("CTE references must not be qualified.")
        if any(id(node) not in visited for node in statement.find_all(exp.Table)):
            raise InvalidArguments("SQL contains an unsupported table reference.")
        if not 1 <= len(tables) <= 4:
            raise InvalidArguments("SQL must read the case table and can reference it at most four times.")
        for table in tables:
            qualified = ".".join(part.lower() for part in (table.catalog, table.db, table.name) if part)
            if qualified not in allow:
                raise InvalidArguments("Only the configured case table can be read.")
            table.set("catalog", exp.to_identifier(CATALOG))
            table.set("db", exp.to_identifier(database))
            table.set("this", exp.to_identifier(TABLE))
        offset = statement.args.get("offset")
        if offset is not None:
            _bounded_literal(offset.expression, 10000)
        limit = statement.args.get("limit")
        if limit is not None:
            rows = min(rows, _bounded_literal(limit.expression, 10**9))
        statement = statement.limit(rows)
        return str(statement.sql(dialect="trino", comments=False, unsupported_level=ErrorLevel.RAISE))
    except (SqlglotError, RecursionError, ValueError, TypeError) as exc:
        if isinstance(exc, InvalidArguments):
            raise
        raise InvalidArguments("SQL is not a supported Athena read-only query.") from None


def _bounded_literal(value: exp.Expression, maximum: int) -> int:
    if not isinstance(value, exp.Literal) or not value.is_int or not 0 <= int(value.this) <= maximum:
        raise InvalidArguments("LIMIT and OFFSET must be bounded non-negative integers.")
    return int(value.this)


class Athena:
    """Run queries in a fixed workgroup, without accepting caller result locations."""

    def __init__(self, database: str, workgroup: str, client_factory: Callable[[], Any]) -> None:
        self.database = database
        self.workgroup = workgroup
        self.client_factory = client_factory

    @cached_property
    def client(self) -> Any:
        """Resolve AWS credentials only when a validated query will run."""
        return self.client_factory()

    def query(self, sql: str, rows: int, deadline: float, params: list[str] | None = None) -> dict[str, Any]:
        """Execute a fixed query and stop polling/cancel it before the API deadline."""
        if time.monotonic() >= deadline:
            raise QueryUnavailable("No time remains to run the query.")
        request: dict[str, Any] = {
            "QueryString": sql,
            "QueryExecutionContext": {"Catalog": CATALOG, "Database": self.database},
            "WorkGroup": self.workgroup,
        }
        if params:
            request["ExecutionParameters"] = params
        query_id = self.client.start_query_execution(**request)["QueryExecutionId"]
        finished = False
        try:
            while time.monotonic() < deadline:
                state = self.client.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]["Status"]["State"]
                if state == "SUCCEEDED":
                    finished = True
                    if time.monotonic() < deadline:
                        return self._results(query_id, rows)
                    raise QueryUnavailable("Athena exceeded the query time limit.")
                if state in {"FAILED", "CANCELLED"}:
                    finished = True
                    raise QueryUnavailable("Athena did not complete the query.")
                time.sleep(min(0.25, max(0, deadline - time.monotonic())))
            raise QueryUnavailable("Athena exceeded the query time limit.")
        finally:
            if not finished:
                try:
                    self.client.stop_query_execution(QueryExecutionId=query_id)
                except Exception:
                    # The original failure is safer and more useful than a cancellation error.
                    pass

    def _results(self, query_id: str, rows: int) -> dict[str, Any]:
        result = self.client.get_query_results(QueryExecutionId=query_id, MaxResults=rows + 1)
        result_set = result["ResultSet"]
        all_columns = result_set["ResultSetMetadata"]["ColumnInfo"]
        columns = [col["Name"][:128] for col in all_columns[:MAX_COLUMNS]]
        result_rows = result_set.get("Rows", [])
        # Athena SELECT normally returns a header row; metadata commands may not.
        if result_rows and [cell.get("VarCharValue") for cell in result_rows[0]["Data"]] == [
            col["Name"] for col in all_columns
        ]:
            result_rows = result_rows[1:]
        records: list[list[str | None]] = []
        truncated = len(all_columns) > MAX_COLUMNS or bool(result.get("NextToken")) or len(result_rows) > rows
        remaining = MAX_RESULT_CHARS
        for row in result_rows[:rows]:
            values: list[str | None] = []
            for index in range(len(columns)):
                data = row["Data"]
                cell = data[index].get("VarCharValue") if index < len(data) else None
                if cell is not None:
                    truncated |= len(cell) > MAX_CELL_CHARS
                    cell = cell[:MAX_CELL_CHARS]
                    remaining -= len(cell)
                values.append(cell)
            if remaining < 0:
                truncated = True
                break
            records.append(values)
        return {"columns": columns, "rows": records, "truncated": truncated}

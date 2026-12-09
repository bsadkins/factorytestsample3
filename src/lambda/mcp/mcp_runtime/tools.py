"""Validated tool schemas and case-analytics operations."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import date
from typing import Any

from common.taxonomy import LIFECYCLE, RCA, UNCLASSIFIED

from .athena import MAX_ROWS, MAX_SQL_BYTES, Athena, InvalidArguments, read_only_sql

_DATE_FORMAT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_SERVICE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,99}\Z")
_ACCOUNT = re.compile(r"[0-9]{12}\Z")
_CASE_DATE = "CAST(TRY(from_iso8601_timestamp(timecreated)) AT TIME ZONE 'UTC' AS DATE)"

_DATE_SCHEMA = {"type": "string", "format": "date", "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"}
_FILTERS: dict[str, Any] = {
    "from_date": {**_DATE_SCHEMA, "description": "Inclusive first UTC calendar date."},
    "to_date": {**_DATE_SCHEMA, "description": "Inclusive last UTC calendar date."},
    "service_code": {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$"},
    "account_number": {"type": "string", "pattern": r"^[0-9]{12}$"},
    "rca_category": {"type": "string", "enum": [*RCA, UNCLASSIFIED]},
    "lifecycle_category": {"type": "string", "enum": [*LIFECYCLE, UNCLASSIFIED]},
}
_QUESTION = {"type": "string", "minLength": 1, "maxLength": 1000}
_CONTEXT = {"type": "string", "minLength": 1, "maxLength": 10000}
_ROW_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_ROWS, "default": 100}


def _schema(properties: dict[str, Any], required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
    }


def _tool(name: str, description: str, schema: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "description": description, "inputSchema": schema}


_FILTER_SCHEMA = _schema(_FILTERS)
TOOLS = [
    _tool("query_athena", "Run bounded read-only SQL on case_summary.", _schema({
        "sql": {"type": "string", "minLength": 1, "maxLength": MAX_SQL_BYTES}, "max_rows": _ROW_LIMIT,
    }, ("sql",))),
    _tool("analyze_with_bedrock", "Ask a question about supplied text without reading case storage.", _schema({
        "question": _QUESTION, "context": _CONTEXT,
    }, ("question", "context"))),
    _tool("get_case_summary", "Count cases by RCA category with optional case filters.", _FILTER_SCHEMA),
    _tool("analyze_case_summaries", "Analyse up to 50 recent case summaries in a required UTC date range.", _schema({
        **_FILTERS, "question": _QUESTION,
        "max_cases": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25},
    }, ("from_date", "to_date"))),
    _tool("get_temporal_patterns", "Count cases by weekday, seven-day bin within the month, and month.", _FILTER_SCHEMA),
    _tool("get_rca_analysis", "Count cases by RCA category and service.", _FILTER_SCHEMA),
    _tool("get_lifecycle_analysis", "Count cases by lifecycle category and service.", _FILTER_SCHEMA),
    _tool("get_service_trends", "Count cases by service, UTC month, and RCA category.", _FILTER_SCHEMA),
]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_COLUMNS = {
    "service_code": "servicecode", "account_number": "account_number",
    "rca_category": "rca_category", "lifecycle_category": "lifecycle_category",
}
_FILTER_PATTERNS = {
    "service_code": _SERVICE, "account_number": _ACCOUNT,
}


def _validate(name: str, arguments: dict[str, Any]) -> None:
    schema = _SCHEMAS[name]
    props = schema["properties"]
    if arguments.keys() - props.keys() or any(key not in arguments for key in schema["required"]):
        raise InvalidArguments("Unexpected or missing tool argument.")
    for key, value in arguments.items():
        prop = props[key]
        if prop["type"] == "integer":
            if type(value) is not int or not prop["minimum"] <= value <= prop["maximum"]:
                raise InvalidArguments(f"{key} is outside the valid integer range.")
        elif not isinstance(value, str) or not value.strip() or len(value) > prop.get("maxLength", 100):
                raise InvalidArguments(f"{key} is not a valid non-empty string.")
        elif "enum" in prop and value not in prop["enum"]:
            raise InvalidArguments(f"{key} is not an allowed category.")


def _date(value: str) -> date:
    if _DATE_FORMAT.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise InvalidArguments("Date filters must be valid YYYY-MM-DD values.")


def _filters(arguments: dict[str, Any]) -> tuple[str, list[str]]:
    clauses: list[str] = []
    parameters: list[str] = []
    start = _date(arguments["from_date"]) if "from_date" in arguments else None
    stop = _date(arguments["to_date"]) if "to_date" in arguments else None
    if start is not None and stop is not None and stop < start:
        raise InvalidArguments("to_date must be on or after from_date.")
    for item, comparison in ((start, ">="), (stop, "<=")):
        if item is not None:
            clauses.append(f"case_date {comparison} CAST(? AS DATE)")
            parameters.append(_literal(item.isoformat()))
    for field, column in _COLUMNS.items():
        if field in arguments:
            value = arguments[field]
            if field in _FILTER_PATTERNS and not _FILTER_PATTERNS[field].fullmatch(value):
                raise InvalidArguments(f"{field} has an invalid format.")
            clauses.append(f"{column} = ?")
            parameters.append(_literal(value))
    return ("WHERE " + " AND ".join(clauses) if clauses else "", parameters)


def _literal(value: str) -> str:
    # Athena ExecutionParameters are SQL expressions. Never interpolate values into SQL.
    return "'" + value.replace("'", "''") + "'"


_AGGREGATIONS = {
    "get_case_summary": ("rca_category", "1"),
    "get_rca_analysis": ("rca_category, servicecode AS service_code", "1, 2"),
    "get_lifecycle_analysis": ("lifecycle_category, servicecode AS service_code", "1, 2"),
    "get_service_trends": (
        "servicecode AS service_code, CAST(date_trunc('month', case_date) AS VARCHAR) AS month, rca_category",
        "1, 2, 3",
    ),
}
_TEMPORAL_SQL = """
SELECT grain, period, count(*) AS case_count
FROM (
    SELECT 'day_of_week' AS grain, CAST(day_of_week(case_date) AS VARCHAR) AS period
    FROM filtered WHERE case_date IS NOT NULL
    UNION ALL
    SELECT 'week_of_month', CAST(CAST(ceil(day_of_month(case_date) / 7.0) AS INTEGER) AS VARCHAR)
    FROM filtered WHERE case_date IS NOT NULL
    UNION ALL
    SELECT 'month', CAST(date_trunc('month', case_date) AS VARCHAR)
    FROM filtered WHERE case_date IS NOT NULL
)
GROUP BY 1, 2
ORDER BY 1, 2 DESC
"""


def _case_cte(athena: Athena, where: str) -> str:
    return (
        f"WITH cases AS (SELECT {_CASE_DATE} AS case_date, account_number, servicecode, "
        "rca_category, lifecycle_category, case_summary "
        f"FROM {athena.database}.case_summary), "
        f"filtered AS (SELECT * FROM cases {where}) "
    )


def call_tool(
    name: str, arguments: dict[str, Any], athena: Athena,
    analyze: Callable[[str, str, float], str], deadline: float,
) -> dict[str, Any]:
    """Validate input and dispatch only a listed tool."""
    if name not in _SCHEMAS:
        raise InvalidArguments("Unknown tool.")
    _validate(name, arguments)
    if name == "query_athena":
        limit = arguments.get("max_rows", 100)
        return athena.query(read_only_sql(arguments["sql"], athena.database, limit), limit, deadline)
    if name == "analyze_with_bedrock":
        return {"analysis": analyze(arguments["question"], arguments["context"], deadline)}
    where, params = _filters(arguments)
    cte = _case_cte(athena, where)
    if name == "get_temporal_patterns":
        result = athena.query(cte + _TEMPORAL_SQL + f"LIMIT {MAX_ROWS}", MAX_ROWS, deadline, params)
        return {**result, "weekday": "ISO 1=Monday, 7=Sunday", "week_of_month": "days 1–7, 8–14, etc."}
    if name == "analyze_case_summaries":
        rows = arguments.get("max_cases", 25)
        if (_date(arguments["to_date"]) - _date(arguments["from_date"])).days > 365:
            raise InvalidArguments("Bedrock date range cannot exceed 366 calendar days.")
        sql = (
            f"{cte}SELECT case_summary FROM filtered "
            f"WHERE case_summary IS NOT NULL ORDER BY case_date DESC LIMIT {rows}"
        )
        result = athena.query(sql, rows, min(deadline - 9, time.monotonic() + 9), params)
        summaries = [row[0] for row in result["rows"] if row and row[0]]
        if not summaries:
            return {"analysis": None, "cases_used": 0}
        question = arguments.get("question", "Identify the dominant patterns and practical mitigations.")
        selected: list[str] = []
        for summary in summaries:
            candidate = [*selected, summary]
            if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > 32_000:
                break
            selected = candidate
        analysis = analyze(question, json.dumps(selected, ensure_ascii=False), deadline)
        return {"analysis": analysis, "cases_used": len(selected), "sample_limit": rows}
    columns, group = _AGGREGATIONS[name]
    if name == "get_service_trends":
        sql = f"SELECT {columns}, count(*) AS case_count FROM filtered WHERE case_date IS NOT NULL"
        order = "2 DESC, 4 DESC, 1, 3"
    else:
        sql = f"SELECT {columns}, count(*) AS case_count FROM filtered"
        order = f"case_count DESC, {group}"
    return athena.query(f"{cte}{sql} GROUP BY {group} ORDER BY {order} LIMIT {MAX_ROWS}", MAX_ROWS, deadline, params)

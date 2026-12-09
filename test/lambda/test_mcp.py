"""Offline MCP acceptance tests with synthetic cases and no cloud calls."""

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp import handler as endpoint
from mcp.mcp_runtime.athena import Athena, InvalidArguments, QueryUnavailable, read_only_sql
from mcp.mcp_runtime.tools import call_tool

DATABASE = "case_insights_dev"
WORKGROUP = "CaseInsights-dev"


def _context():
    return SimpleNamespace(
        function_name="mcp-test", memory_limit_in_mb=512, invoked_function_arn="arn:synthetic",
        aws_request_id="synthetic-mcp-request", get_remaining_time_in_millis=lambda: 27000,
    )


def _rpc(method, params=None, **extra):
    return json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}, **extra})


def _handler(method, params=None, **extra):
    result = endpoint.handler({"body": _rpc(method, params), **extra}, _context())
    return result, json.loads(result["body"])


def test_initialize_discover_and_notifications_flush_emf(capsys):
    result, payload = _handler("initialize", {"protocolVersion": "2025-03-26"})
    assert result["statusCode"] == 200
    assert payload["result"]["protocolVersion"] == "2025-03-26"
    assert not any(key.lower().startswith("access-control") for key in result["headers"])
    _, payload = _handler("tools/list")
    assert {tool["name"] for tool in payload["result"]["tools"]} == {
        "query_athena", "analyze_with_bedrock", "get_case_summary", "analyze_case_summaries",
        "get_temporal_patterns", "get_rca_analysis", "get_lifecycle_analysis", "get_service_trends",
    }
    assert all(tool["inputSchema"]["additionalProperties"] is False for tool in payload["result"]["tools"])
    notification = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert endpoint.handler({"body": notification}, _context())["statusCode"] == 202
    assert '"McpRequests":' in capsys.readouterr().out


def test_opt_in_cors_only_returns_configured_origin(monkeypatch):
    monkeypatch.setenv("MCP_CORS_ALLOWED_ORIGINS", '["https://approved.example"]')
    result, _ = _handler("ping", headers={"oRiGiN": "https://approved.example"})
    assert result["headers"]["Access-Control-Allow-Origin"] == "https://approved.example"
    assert result["headers"]["Vary"] == "Origin"
    result, _ = _handler("ping", headers={"Origin": "https://other.example"})
    assert "Access-Control-Allow-Origin" not in result["headers"]


@pytest.mark.parametrize("body", [
    '{"id":1,"id":2,"jsonrpc":"2.0","method":"ping"}',
    'not JSON',
    '{"id":NaN,"jsonrpc":"2.0","method":"ping"}',
    '[]',
    '{"id":null,"jsonrpc":"2.0","method":"ping"}',
])
def test_malformed_rpc(body):
    assert endpoint.handler({"body": body}, _context())["statusCode"] == 400


def test_byte_cap_applies_to_utf8_and_base64():
    exact = _rpc("ping")
    exact += " " * (endpoint.MAX_BODY - len(exact))
    assert endpoint.handler({"body": exact}, _context())["statusCode"] == 200
    for event in [
        {"body": exact + " "},
        {"body": "é" * 17000},
        {"body": base64.b64encode((exact + " ").encode()).decode(), "isBase64Encoded": True},
    ]:
        assert endpoint.handler(event, _context())["statusCode"] == 413
    assert endpoint.handler({"body": "!", "isBase64Encoded": True}, _context())["statusCode"] == 400


@pytest.mark.parametrize("sql", [
    "DELETE FROM case_summary",
    "DROP TABLE case_summary",
    "INSERT INTO case_summary SELECT * FROM case_summary",
    "CREATE TABLE other AS SELECT * FROM case_summary",
    "UNLOAD (SELECT * FROM case_summary) TO 's3://outside/' WITH (format='JSON')",
    "SELECT * FROM case_summary; SHOW TABLES",
    "SELECT * FROM other.case_summary",
    "SELECT * FROM other_catalog.case_insights_dev.case_summary",
    "SELECT * FROM information_schema.columns",
    "SHOW CREATE TABLE case_summary",
    "DESCRIBE other.case_summary",
    "SELECT * FROM case_summary a JOIN other.case_summary b ON a.caseid = b.caseid",
    "SELECT * FROM case_summary WHERE EXISTS(SELECT 1 FROM other.case_summary)",
    "WITH c AS (SELECT * FROM sensitive_table) SELECT * FROM c",
    "WITH RECURSIVE c AS (SELECT * FROM case_summary) SELECT * FROM c",
    "WITH c AS (SELECT * FROM case_summary) SELECT * FROM other.c",
    "SELECT * FROM case_summary TABLESAMPLE BERNOULLI (5)",
    "SELECT * FROM case_summary OFFSET 20000",
    "SELECT query('SELECT 1') FROM case_summary",
    "SELECT arbitrary_external_function(case_summary) FROM case_summary",
    "SELECT * FROM UNNEST(ARRAY[1])",
    "SELECT \"$path\" FROM case_summary",
    "SELECT 1",
])
def test_read_only_sql_rejects_unsafe_or_out_of_scope(sql):
    with pytest.raises(InvalidArguments):
        read_only_sql(sql, DATABASE, 20)


@pytest.mark.parametrize(("sql", "fragment"), [
    ("SELECT RCA_Category, count(*) FROM case_summary GROUP BY 1 ORDER BY 2 DESC", "COUNT(*)"),
    ("WITH c AS (SELECT * FROM case_summary) SELECT * FROM c LIMIT 5", "FROM c LIMIT 5"),
    ("SELECT * FROM case_insights_dev.case_summary LIMIT 2", "LIMIT 2"),
    ("SHOW TABLES", "SHOW TABLES IN case_insights_dev 'case_summary'"),
    ("SHOW COLUMNS FROM case_summary", "SHOW COLUMNS FROM case_insights_dev.case_summary"),
    ("DESCRIBE AwsDataCatalog.case_insights_dev.case_summary", "DESCRIBE case_insights_dev.case_summary"),
])
def test_read_only_sql_accepts_only_bounded_case_queries(sql, fragment):
    actual = read_only_sql(sql, DATABASE, 20)
    assert fragment in actual
    if "SELECT" in sql:
        assert "AwsDataCatalog.case_insights_dev.case_summary" in actual
        assert "LIMIT" in actual


@pytest.mark.parametrize(("name", "fragment"), [
    ("get_case_summary", "GROUP BY 1"),
    ("get_rca_analysis", "rca_category, servicecode AS service_code"),
    ("get_lifecycle_analysis", "lifecycle_category, servicecode AS service_code"),
    ("get_service_trends", "date_trunc('month', case_date)"),
    ("get_temporal_patterns", "'week_of_month'"),
])
def test_every_aggregate_uses_a_fixed_query_and_parameters(name, fragment):
    athena = Mock(database=DATABASE)
    athena.query.return_value = {"columns": ["synthetic"], "rows": [["3"]], "truncated": False}
    output = call_tool(name, {
        "from_date": "2026-01-01", "to_date": "2026-01-31",
        "account_number": "111111111111", "service_code": "synthetic",
        "rca_category": "Lack Monitoring", "lifecycle_category": "Backup/DR",
    }, athena, Mock(), time.monotonic() + 20)
    sql, _, _, params = athena.query.call_args.args
    assert fragment in sql and f"FROM {DATABASE}.case_summary" in sql
    for value in ("2026-01", "111111111111", "synthetic", "Lack Monitoring", "Backup/DR"):
        assert value not in sql
    assert params == ["'2026-01-01'", "'2026-01-31'", "'synthetic'", "'111111111111'", "'Lack Monitoring'", "'Backup/DR'"]
    assert output["rows"] == [["3"]]
    if name == "get_temporal_patterns":
        assert "WITH cases" in sql and "day_of_week(case_date)" in sql and "date_trunc('month', case_date)" in sql
        assert output["weekday"] == "ISO 1=Monday, 7=Sunday"


@pytest.mark.parametrize(("name", "args"), [
    ("get_case_summary", {"service_code": "example' OR 'x'='x"}),
    ("get_case_summary", {"account_number": "123"}),
    ("get_case_summary", {"from_date": "2026-02-30"}),
    ("get_case_summary", {"from_date": "2026-02-01", "to_date": "2026-01-01"}),
    ("get_case_summary", {"rca_category": "Invented Category"}),
    ("get_case_summary", {"lifecycle_category": 1}),
    ("get_case_summary", {"unknown": True}),
    ("query_athena", {"sql": "SELECT * FROM case_summary", "max_rows": True}),
    ("analyze_case_summaries", {"to_date": "2026-01-01"}),
    ("analyze_case_summaries", {"from_date": "2020-01-01", "to_date": "2026-01-01"}),
    ("analyze_with_bedrock", {"question": " ", "context": "example"}),
    ("not_an_installed_tool", {}),
])
def test_per_tool_argument_rejections_before_sdk(name, args):
    athena = Mock(database=DATABASE)
    analyze = Mock()
    with pytest.raises(InvalidArguments):
        call_tool(name, args, athena, analyze, time.monotonic() + 20)
    athena.query.assert_not_called()
    analyze.assert_not_called()


def test_tool_call_runs_valid_sql_and_bounded_bedrock(monkeypatch):
    athena = Mock(database=DATABASE)
    athena.query.return_value = {"rows": [["A synthetic case summary."], [None]]}
    analyze = Mock(return_value="Synthetic recommendation.")
    monkeypatch.setattr(endpoint, "_athena", lambda: athena)
    monkeypatch.setattr(endpoint, "_analyze", analyze)
    _, payload = _handler("tools/call", {"name": "query_athena", "arguments": {"sql": "SELECT * FROM case_summary"}})
    assert json.loads(payload["result"]["content"][0]["text"])["rows"][0] == ["A synthetic case summary."]
    assert athena.query.call_args.args[0].endswith("LIMIT 100")
    _, payload = _handler("tools/call", {
        "name": "analyze_with_bedrock", "arguments": {"question": "What patterns?", "context": "Synthetic cases."},
    })
    assert json.loads(payload["result"]["content"][0]["text"])["analysis"] == "Synthetic recommendation."
    analyze.assert_called_once()
    analyze.reset_mock()
    _, payload = _handler("tools/call", {
        "name": "analyze_case_summaries", "arguments": {"from_date": "2026-01-01", "to_date": "2026-01-05"},
    })
    assert json.loads(payload["result"]["content"][0]["text"])["cases_used"] == 1
    assert json.loads(analyze.call_args.args[1]) == ["A synthetic case summary."]


def test_athena_limits_results_and_pins_query_context():
    client = Mock()
    client.start_query_execution.return_value = {"QueryExecutionId": "test-query"}
    client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    client.get_query_results.return_value = {
        "NextToken": "next",
        "ResultSet": {
            "ResultSetMetadata": {"ColumnInfo": [{"Name": "test"}]},
            "Rows": [{"Data": [{"VarCharValue": "test"}]}, {"Data": [{"VarCharValue": "x" * 2200}]}, {"Data": [{}]}],
        },
    }
    athena = Athena(DATABASE, WORKGROUP, lambda: client)
    actual = athena.query("SELECT caseid FROM case_summary", 2, time.monotonic() + 3, ["'synthetic'"])
    assert actual == {"columns": ["test"], "rows": [["x" * 2048], [None]], "truncated": True}
    client.start_query_execution.assert_called_once_with(
        QueryString="SELECT caseid FROM case_summary", WorkGroup=WORKGROUP,
        QueryExecutionContext={"Catalog": "AwsDataCatalog", "Database": DATABASE},
        ExecutionParameters=["'synthetic'"],
    )
    client.stop_query_execution.assert_not_called()


def test_athena_cancels_when_queued_past_deadline():
    client = Mock()
    client.start_query_execution.return_value = {"QueryExecutionId": "test-query"}
    client.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "QUEUED"}}}
    athena = Athena(DATABASE, WORKGROUP, lambda: client)
    with pytest.raises(QueryUnavailable):
        athena.query("SELECT caseid FROM case_summary", 2, time.monotonic() + 0.01)
    client.stop_query_execution.assert_called_once_with(QueryExecutionId="test-query")


def test_aws_errors_do_not_echo_content(monkeypatch, capsys):
    athena = Mock(database=DATABASE)
    athena.query.side_effect = RuntimeError("synthetic private content")
    monkeypatch.setattr(endpoint, "_athena", lambda: athena)
    result, payload = _handler("tools/call", {"name": "get_case_summary"})
    assert payload["result"]["isError"] is True
    assert "synthetic private content" not in result["body"] + capsys.readouterr().out

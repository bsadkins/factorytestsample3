# MCP server

Enable `enableAnalytics` and `enableMcp`, and set `mcpAllowedPrincipals`
to exact IAM principal ARNs. Deploy as described in
[installation](installation.md). The optional REST API serves `POST /v1/mcp`.
AWS WAF filters requests before API Gateway, which requires IAM SigV4
authentication and an organisation-scoped resource policy. The Lambda routes
JSON-RPC tools to a fixed Athena workgroup or the configured Bedrock profile.

The server handles one JSON-RPC request per POST. It supports `initialize`,
`ping`, `tools/list` and `tools/call`; it is not a session server or an SSE
endpoint. API Gateway stage throttling, WAF rate limiting, a 32 KiB body
limit, result/time limits and reserved concurrency of 20 bound individual
requests and bursts. CORS is off by default; browser CORS does not grant
access. See [security](security.md#api-boundary).

## Client setup

Kiro and Claude Desktop can run a local stdio MCP client. The repository
wrapper reads newline-delimited JSON-RPC on stdin, forwards signed HTTPS
requests using the local credential provider chain and writes protocol
responses to stdout. This keeps signing out of the model or desktop
configuration. Use an SSO or role-based profile, not embedded keys.

1. Get the HTTPS URL ending in `/v1/mcp` from the
   [MCP stack outputs](installation.md#connect-kiro).
2. From the repository root, copy `.kiro/settings/mcp.json.example` to
   `.kiro/settings/mcp.json`. Replace the endpoint and Region. Make sure the
   configured Python executable can import the installed dependencies.
3. Sign in to the intended AWS profile and use `aws sts get-caller-identity`
   to check the local identity. For a role session, list the underlying
   IAM role ARN in the deployment config, not the STS session ARN.
4. Restart the MCP client and list the tools. Verify the caller has
   [`execute-api:Invoke`](permissions.md#query-and-export-access) on `POST /v1/mcp`.

For Claude Desktop, add the server to `mcpServers` in its local MCP config.
Use absolute paths because the application may start in a different directory
and may not inherit an interactive shell's `PATH`:

```json
{
  "mcpServers": {
    "case-insights": {
      "command": "/<absolute-repo-path>/.venv/bin/python",
      "args": ["/<absolute-repo-path>/scripts/mcp_aws_client.py"],
      "env": {
        "MCP_SERVER_URL": "https://<api-id>.execute-api.<region>.amazonaws.com/v1/mcp",
        "AWS_REGION": "<region>",
        "AWS_PROFILE": "<approved-profile>"
      }
    }
  }
}
```

## Tool reference

Filters are optional unless stated: `from_date`, `to_date` (inclusive UTC
dates in `YYYY-MM-DD`), `service_code`, `account_number` (12-digit string),
`rca_category`, and `lifecycle_category`. Field names are case-sensitive;
do not supply unknown arguments. Filters restrict output, not permissions.
Athena queries may truncate large results.

| Tool | Arguments and result | Example prompt |
| --- | --- | --- |
| `query_athena` | Required `sql` (up to 4,096 bytes); optional `max_rows` (1–200, default 100). Returns columns, rows and a truncation indicator. | “Show the ten services with the most cases.” |
| `analyze_with_bedrock` | Required `question` (1–1,000 characters) and `context` (1–10,000 characters). Analyses supplied text without querying the cases. | “What mitigations address this synthetic failure description?” |
| `get_case_summary` | Filters. Returns RCA counts. | “What is the most common RCA this quarter?” |
| `analyze_case_summaries` | Filters; both dates required, up to 366 inclusive days. Optional `question` and `max_cases` (1–50, default 25). Analyses a bounded recent sample, not the entire window. | “Summarise last month's cases and suggest mitigations.” |
| `get_temporal_patterns` | Filters. Returns ISO weekdays (Monday = 1), seven-day bins within the month and monthly counts. | “Are cases clustering on Mondays?” |
| `get_rca_analysis` | Filters. Counts cases by RCA and service. | “Which services contribute to Throttling cases?” |
| `get_lifecycle_analysis` | Filters. Counts cases by lifecycle category and service. | “Where would Load Testing help most?” |
| `get_service_trends` | Filters. Counts cases by service, UTC month and RCA. | “Compare service and root cause trends this year.” |

`query_athena` permits one supported `SELECT` or `WITH … SELECT`, scoped to
the deployment's `case_summary` table, plus `SHOW TABLES`, `SHOW COLUMNS`
and `DESCRIBE` for that catalogue scope. DDL, DML, arbitrary functions and
arbitrary catalogues are not supported. Use the
[Athena console](athena.md) for more complex authorised queries.

## Test the endpoint

After deployment, install `awscurl` separately in an approved tool environment
and set the Region, profile and URL:

```bash
export AWS_PROFILE='<approved-profile>'
REGION='<deployment-region>'
MCP_SERVER_URL='https://<api-id>.execute-api.<region>.amazonaws.com/v1/mcp'
awscurl --service execute-api --region "$REGION" -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "$MCP_SERVER_URL"
awscurl --service execute-api --region "$REGION" -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_temporal_patterns","arguments":{}}}' \
  "$MCP_SERVER_URL"
awscurl --service execute-api --region "$REGION" -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"query_athena","arguments":{"sql":"CREATE TABLE rejected_test (x string)"}}}' \
  "$MCP_SERVER_URL"
curl -sS -o /dev/null -w '%{http_code}\n' -X POST \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":4,"method":"ping"}' "$MCP_SERVER_URL"
```

Expected: eight tool names, aggregate rows when data exists, a JSON-RPC
invalid-arguments error for the synthetic DDL, and HTTP `403` for the
unsigned request. A tool error can be returned with HTTP `200`; inspect the
JSON-RPC `error` or `isError` as well. Test Kiro's connection separately;
direct HTTPS calls do not prove the local wrapper or desktop setup works.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| HTTP `403` | Check route, AWS session expiry, signing Region, clock skew, IAM resource/action, principal allowlist, organisation membership and WAF. Do not weaken policies to debug. |
| HTTP `429`, WAF rate blocks or timeouts | Slow request frequency, use narrower partitions and filters, and confirm Lambda and Bedrock quota. |
| Empty tool results | Validate the Athena workgroup/catalogue and crawler, and check UTC date filters against `timeCreated`. |
| Client shows no tools | Check the executable and absolute script path, credentials available to the client process, MCP JSON syntax and wrapper stderr. |
| Analysis unavailable | Check model access and quota, query time/scan limits, and number of case summaries. Retry with fewer cases rather than increasing limits first. |

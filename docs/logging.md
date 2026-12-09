# Logging

App-defined log groups have the prefix `/case-insights/<uniqueId>/`:
`lambda/<handler-directory>` for Lambda, `workflow` for Step Functions,
and `mcp-access` for optional API Gateway access logs. `logRetentionDays`
defaults to 90. Glue uses service-named `/aws-glue/crawlers…` groups;
review their effective retention separately. S3 server access logs live
in the dedicated access logging bucket, not CloudWatch.

Powertools Lambda entries include the log `level`, `message`, `timestamp`,
`service` and invocation context such as `function_request_id`, with
`xray_trace_id` where available. A known failure can add `error_type`,
`stage` or a sanitised `reason`. EMF records contain `_aws` and the
metric names and values, not raw case contents.

| Stage | What to inspect |
| --- | --- |
| Discovery and account reader | Lookup invocations, `DiscoveryCompleted`, S3 manifest writes, reader failures and queue depth. |
| Retrieval and annotation | `member_account_skipped` with the service error code, such as access or subscription failure; `sqs_item_failed` for retried messages. |
| Model and workflow | Step Functions stages and status transitions, Bedrock latency/token/throttle and invalid-output metrics, sanitised task failures. |
| Publication and failure handler | `CasesProcessed` or `CasesFailed`, workflow failure type and DLQ depth. Do not open raw conversation text to diagnose an IAM error. |
| Cleanup | `cleanup_partition_failed`, with exception type, and counts on the dashboard. |
| MCP | `requestId`, `timestamp`, `status`, `method`, `latencyMs` and `responseBytes` in access logs. Application failures do not log prompts or SQL. |

The normal logs do not include events, prompts, model responses, raw
case conversations or query SQL. Step Functions delivery logs omit
execution data. Access to AWS consoles, histories, S3 and service logging
settings still requires governance. Never enable verbose payload capture
or Bedrock invocation content logging as a first response.

## Logs Insights recipes

Select the named deployment's Lambda log groups and a short UTC interval:

```text
fields @timestamp, service, message, stage, error_type, reason, function_request_id
| filter message in ["stage_failed", "sqs_item_failed", "member_account_skipped", "cleanup_partition_failed"]
| sort @timestamp desc
| limit 100
```

To find the most common member skip reasons, select the collection groups:

```text
filter message = "member_account_skipped"
| stats count(*) as skips by reason, service
| sort skips desc
```

For denied requests or 5xx, select the MCP access log group:

```text
fields @timestamp, requestId, status, method, latencyMs
| filter status in ["401", "403"] or status like /^5/
| sort @timestamp desc
| limit 100
```

Correlate the access request or Lambda request ID to the matching time and
trace. Copy only sanitised service results to an incident ticket.

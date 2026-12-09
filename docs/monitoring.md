# Monitoring

Open the Case Insights dashboard in the deployment Region. Metrics for
different deployments use separate namespaces: `CaseInsights/<uniqueId>`.
Built-in Lambda, Step Functions, SQS and API Gateway metrics remain in
their AWS namespaces. The dashboards group them by deployment and stage.

| Widget area | Signals | How to interpret |
| --- | --- | --- |
| Account discovery | `AccountsDiscovered`, `AccountsSkipped`, `DiscoveryCompleted` | Skips include the management account, inactive members and members that cannot be collected. Compare with expected coverage, not total organisation accounts. |
| Cases and cleanup | `CasesRetrieved`, `CasesProcessed`, `CasesFailed`, `CleanupDeletedCases`, `CleanupErrors` | Rates can diverge while an asynchronous backlog drains. Use a matched time range and inspect queues before treating the difference as data loss. |
| Inference | `BedrockLatency` (ms), `BedrockInputTokens`, `BedrockOutputTokens`, `BedrockThrottles` | Check latency, token utilisation, throttling and quotas after a backfill or model change. `ModelInvalidOutput` provides a quality signal even if not charted. |
| Workflow | Step Functions `ExecutionsStarted`, `ExecutionsSucceeded`, `ExecutionsFailed`, and success rate | Inspect retries and terminal status. Case failure is separate from a failure to deliver the failure reference. |
| SQS | `ApproximateNumberOfMessagesVisible` on DLQs | Nonzero depth needs triage. Also inspect in-flight messages and oldest age. The workflow status-delivery DLQ holds event delivery failures, not case references. |
| MCP (optional) | API Gateway `Count`/`5XXError`, `McpAuthFailures`, `McpErrors`; Lambda EMF also includes request/validation counters | Gateway failures, denied requests and JSON-RPC errors are distinct. Some tool errors return HTTP `200`. |

The heartbeat is **discovery completion**: it confirms the manifest was
written. It does not certify that any member was reachable, any queue
drained or any case was published. Check those signals independently.
Do not treat a missing sparse counter as missing processing.

## Terminal workflow events

EventBridge rule `CaseInsights-WorkflowTerminal-<uniqueId>` matches
`ABORTED` and `TIMED_OUT` status changes for this deployment's state
machine in this account only, and invokes `HandleFailure` with the full
status event. The handler validates the execution against the configured
state machine and, if the event omits the execution input, calls
`DescribeExecution` (scoped to this workflow's executions) to recover the
case reference before queuing it to the workflow failure queue. Events
that cannot be delivered after retries, and asynchronous invocations of
`HandleFailure` that fail, land in `CaseInsights-WorkflowStatusDeliveryDlq-<uniqueId>`.
That queue contains EventBridge event envelopes and Lambda failure
metadata, not validated case references; see
[dead-letter recovery](runbook.md#dead-letter-redrive).

## Alarms

Alarms publish to the deployment's SNS topic. Follow the exact alarm
dimension and graph in CloudWatch; a DLQ alarm identifies the queue and
a Lambda alarm identifies the function.

| Alarm | Trigger and meaning |
| --- | --- |
| `LambdaErrors1`–`LambdaErrors11` | At least one invocation error in five minutes for the named function. SQS partial batch failures may not count as invocation errors; inspect the associated DLQ. |
| `ExecutionFailed` | At least one terminal failed execution in five minutes; inspect the failure handler and target queue. |
| `ExecutionTimedOut` | At least one execution timeout in five minutes. A terminal-event rule routes timeouts to `HandleFailure`; see below. |
| `ExecutionAborted` | At least one aborted execution in five minutes. The same terminal-event rule routes aborts to `HandleFailure`. |
| `DeadLetterQueue1`–`DeadLetterQueue8` | At least one visible message (five-minute maximum), including async schedule/reader/cleanup destinations, the workflow failure queue and the workflow status-delivery queue. |
| `CleanupErrors` | At least one failed check or deletion of eligible raw data in five minutes. |
| `DiscoveryMissing` | All 25 one-hour periods have no successful discovery, including missing datapoints; check schedule, role and manifest before case progress. |
| MCP authentication failures | Any `401`/`403` access log entry in five minutes. WAF and IAM denials can have the same status; inspect main signals before concluding that credentials were invalid. |
| MCP API Gateway errors | At least one 5xx in five minutes. |
| MCP Lambda errors | At least one invocation error in five minutes. |
| MCP tool errors | At least three tool errors in five minutes. A JSON-RPC error can be returned with HTTP `200`. |

## X-Ray

Lambda, Step Functions and the MCP REST stage enable active tracing. Use
X-Ray service maps and trace IDs to follow a slow path. Trace sampling
means some requests have no trace. Access to traces is privileged; do not
enable payload or exception capture for Support cases to debug an incident.
See [logging](logging.md).

## SNS notification setup

Prod requires an alarm email. Confirm the SNS email after deployment, and
verify the subscription status:

```bash
aws sns list-subscriptions-by-topic --topic-arn '<alarm-topic-arn>' \
  --query 'Subscriptions[].{Protocol:Protocol,Arn:SubscriptionArn}' --output table
```

`PendingConfirmation` is not a working subscription. Test notification
delivery with a controlled dev alarm and approved address.

For production, start with a single failed DLQ message or workflow
execution as actionable. Baseline auth failures for your callers, track
oldest queue age before expiry, and watch Bedrock throttles relative to
quota. Add an escalation for sustained throughput loss or missing data if
the built-in discovery heartbeat is not sufficient. See the
[alarm response runbook](runbook.md#alarm-response).

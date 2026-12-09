# Operator runbook

Respond using a short-lived operations role, with read/diagnostic access
by default and approved, narrowly scoped privileges for changes. Confirm
the environment, Region, alarm resource and oldest queued message.
Capture timestamps and sanitised identifiers, not raw cases or AWS
credentials.

## Alarm response

| Signal | Diagnose | Remediate |
| --- | --- | --- |
| Lambda errors | Open the named function's log group and trace for the alarm interval. Check timeout, dependency, role, KMS and quota changes. For SQS also inspect partial failures. | Roll back the bad change or fix the underlying access, quota or input issue. Verify healthy invocations before redrive. |
| Step Functions failure or timeout | Find the first failed stage and the `HandleFailure` result. Check for `FailureDeliveryFailed` or a workflow timeout as distinct from a case on the workflow DLQ. | Fix the stage, then use workflow or DLQ recovery as appropriate. Do not start both recovery paths for the same case. |
| Step Functions aborted | Check who or what stopped the execution. The terminal-event rule queues the case reference to the workflow failure queue when delivery succeeds. | If the abort was intentional, leave the reference or remove it after review. Otherwise recover through the workflow DLQ path once the cause is fixed. |
| DLQ depth | Identify native stage DLQ, async destination or workflow failure queue. Check receipt age and related Lambda/Step Functions failures. | Follow [redrive](#dead-letter-redrive) only after the source issue is fixed. Check that old messages did not expire. |
| Cleanup errors | Inspect `cleanup_partition_failed`. Check raw bucket delete permissions, versioning, ledger state, and lifecycle configuration. | Fix access or code and let the next cleanup run; avoid bulk deleting the raw bucket. If manually invoked, use the cleanup Lambda for the environment. |
| Discovery heartbeat missing | Check EventBridge schedule state and UTC clock, invocation and failure destination, Organisations access and account manifest write. | Restore permissions or schedule, then [invoke lookup](usage.md). Check downstream separately. |
| MCP auth failures | Compare `401`/`403` and WAF logs/metrics. Verify signing Region, credentials, principal ARN, organisation and exact route. | Fix the client or approved principal policy. Never widen access just to clear the alarm. Investigate repeated unauthorised calls. |
| MCP gateway 5xx or Lambda errors | Compare API access logs and Lambda/X-Ray; confirm route deployment, throttles, Lambda errors and timeout. | Roll back a broken deployment, resolve capacity or dependency issues, and repeat an approved signed `tools/list`. |
| MCP tool errors | Verify Athena workgroup, crawler, KMS permissions, case filters, scan limit and Bedrock access. These errors need not be HTTP 5xx. | Repair the backing service or reduce query scope/model sample. Run one bounded test, then watch the metrics. |

If there is a risk of more damage, disable the affected discovery schedule
through an approved infrastructure change or temporary console control,
track the change and avoid starting new work. Changing the schedule alone
does not stop already queued messages or active Standard executions. If
necessary, pause the affected event source mapping separately, with explicit
approval and a recovery plan. SQS continues to expire messages while paused.

## Dead-letter redrive

Fix the fault first. Confirm destination, backlog, KMS access, retention
and concurrency. Start with a dev recovery and a small rate. Do not log the
message body or delete live objects to force a retry.

1. **Native SQS stage DLQs** (`ActiveAccountsDlq`, `AnnotationDlq`,
   `SummaryDlq`) can use SQS managed redrive back to the original work queue.
   The script previews by default; pass `--execute` only after review.
2. **Workflow failure queue** (`WorkflowDlq`) is not a native SQS DLQ.
   The operator validates the case reference and increments its `attempt`
   before sending it to the summary queue. That enables a fresh deterministic
   execution name without removing the processed guard. SQS native move
   does not perform this transformation. If raw artefacts have expired,
   rerun discovery for eligible cases rather than repeatedly redriving stale
   messages. For a failed historical generation, use a new approved
   reprocessing selection if the source case is still retrievable.
3. **Async invocation and Scheduler failure destinations** (`AccountLookupDlq`,
   `AccountReaderDlq`, `CleanupDlq`) do not contain identical case references.
   Inspect the destination type, fix the cause and re-run the intended lookup
   or cleanup. Do not send these envelopes to a case-processing queue.
4. **Workflow status-delivery queue** (`WorkflowStatusDeliveryDlq`) holds
   EventBridge terminal-event deliveries that failed after retries and
   asynchronous `HandleFailure` invocation failures. These are event
   envelopes, not validated case references, and the redrive script does
   not accept them. Fix the delivery cause, find the affected execution in
   Step Functions, and use approved Standard execution redrive or a new
   discovery/reprocessing selection. Check whether `HandleFailure` already
   queued the case before acting.
5. **Failure delivery itself failed:** there may be no workflow DLQ message.
   After repair, use eligible
   [Standard execution redrive](https://docs.aws.amazon.com/step-functions/latest/dg/redrive-executions.html)
   or the controlled discovery/reprocessing path; check progress before
   trying both.

Use the core outputs `WorkflowFailureQueueUrl`, `SummaryQueueUrl` and
`RawBucket` for workflow recovery. Use the exact stage DLQ ARN from SQS for
native recovery. These commands preview by default:

```bash
DLQ_ARN='<native-stage-dlq-arn>'
bash scripts/redrive-dlq.sh --source-arn "$DLQ_ARN" --rate 10

FAILURE_QUEUE_URL='<workflow-failure-queue-url>'
SUMMARY_QUEUE_URL='<summary-queue-url>'
RAW_BUCKET='<raw-bucket>'
bash scripts/redrive-dlq.sh --workflow --failure-queue-url "$FAILURE_QUEUE_URL" \
  --summary-queue-url "$SUMMARY_QUEUE_URL" --raw-bucket "$RAW_BUCKET" --max-messages 10
```

Repeat only the appropriate command with `--execute` after approval. The
workflow preview shows approximate depth. Execution checks raw files, sends
the new attempt before deleting the old message, and stops on a malformed
or unrecoverable message without deleting it. `--max-messages` accepts
1–1,000. With no `--profile`, the workflow script uses the normal credential
chain and the Region from the queue URL.

Do not repeatedly redrive `AmbiguousInvocation`. For a durable model claim
without a readable response, redrive does not call the model again for the
same generation and prompt variant. Escalate with the execution time and
failure type. Inspect the authorised AWS request/usage records and approved
recovery choices; do not delete the ledger claim to force a retry.

Managed redrive requires SQS move-task permissions, receive/delete/attributes
on the source, send on the destination and the KMS permissions for both.
The workflow script needs scoped SQS receive/delete/send and key access;
never grant arbitrary queue privileges. Verify depth falls, destination
consumes successfully, and no new failures appear.

## Reprocess historical cases

Use only after an approved prompt/model change or a scoped data correction.
This scans existing processed records by their UTC `timeCreated` dates,
including both endpoints; it does not discover unprocessed historical
cases. Deployed roles and Support still need to reach those cases.

```bash
source .venv/bin/activate
PROCESSED_BUCKET='<processed-bucket>'
ANNOTATION_QUEUE_URL='<annotation-queue-url>'
FROM='<YYYY-MM-DD>'
TO='<YYYY-MM-DD>'
python scripts/reprocess-cases.py --from "$FROM" --to "$TO" \
  --bucket "$PROCESSED_BUCKET" --max-cases 25
```

Review the selected count and estimate additional model spend and queue
backlog. Use the same AWS Region/profile and range to execute only when
approved:

```bash
python scripts/reprocess-cases.py --from "$FROM" --to "$TO" \
  --bucket "$PROCESSED_BUCKET" --max-cases 25 \
  --annotation-queue-url "$ANNOTATION_QUEUE_URL" --execute
```

`--max-cases` defaults to 100, allowed range 1–10,000; preview and execute
are separate scans, not a reserved snapshot or resumable cursor.
`--profile` and `--region` override the local AWS chain. The script reads
processed records; execution additionally sends to the annotation queue.
It does not delete or overwrite published S3 data. The queued replacement
is tied to the observed quoted S3 ETag and uses a new processing generation.
The pipeline publishes only if the old record still matches and all
stages finish. Verify `Model_Id` and `Prompt_Version`, and retain previous
versions per policy. A partially failed operator execution may already
have enqueued messages; inspect before running it again.

## New OUs and accounts

To add an OU, verify it belongs to the configured organisation, add it to
`memberRoleTargets`, review `cdk diff`, then deploy. Avoid changing a root
target to OUs without reviewing the effect on accounts that move out of
scope. A new account in a targeted OU receives the role via auto-deployment;
wait for `CURRENT`, check qualifying Support, then wait for discovery or
invoke it. Do not install unmanaged duplicate member roles.

## Bedrock quota, rotation and model changes

1. Compare `BedrockThrottles`, latency, state retries and token rates with
   the profile and Region quota. Check traffic from MCP and other workloads.
2. Reduce collection bursts and, if appropriate, lower
   `bedrockMaxConcurrency` through CDK. Keep the allowed floor so each of
   the three stage functions has capacity. Request a quota increase through
   AWS Service Quotas if measurements justify it.
3. To change models, choose one of the two approved
   [profile IDs](configuration.md), check first-use access and cost, run
   the [prompt regressions](prompts.md#regression-tests), inspect IAM changes
   in `cdk diff`, then deploy. Plan for in-flight runs and verify the new
   `Model_Id` on a newly processed case. Do not requeue history by default.
4. KMS automatic key rotation maintains old decryptability. If replacing
   a key instead of rotating it, make a separate data migration and recovery
   plan. Never schedule deletion until retained data can be decrypted with
   the intended key or is approved for deletion.

## Recover from a failed deployment

Use CloudFormation stack events to identify the first failing resource.
Check bootstrap roles, account and Region, CDK asset publication, quotas,
StackSet trusted access, and resource name collisions. Fix the cause first.
Let rollback finish. For `UPDATE_ROLLBACK_FAILED`, use CloudFormation
continue-update-rollback after approval; reconcile any intentionally
skipped resource before another diff/deploy. For retained-resource
collisions, decide whether to import, recover or choose a different
`uniqueId`. Do not delete retained resources as an automatic fix.

After recovery, review the diff again and run the
[live acceptance checklist](installation.md#live-acceptance-checklist).

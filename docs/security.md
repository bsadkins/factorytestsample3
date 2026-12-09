# Security and shared responsibility

Treat account names, case metadata, full communications, generated model
output, Athena results and CSV exports as **confidential**. Support case
content can include personal data, secrets or internal architecture.
Metadata such as access logs and case identifiers also requires access
controls. Do not put production records in logs, issues or test fixtures.

## Threat model

| Threat | Defence and remaining responsibility |
| --- | --- |
| Unauthorised account access | Narrow member role trust and explicit organisation condition. Review targets and role membership before deployment. |
| Replay or partial publication | SQS idempotency, deterministic execution names, per-case state, and conditional S3 writes. External calls are not part of a single transaction. |
| Unauthorised data or model access | Private S3, TLS and access policies, KMS, bounded roles, approved model profile and an IAM-authenticated MCP route. Recheck credentials and data permissions if access changes. |
| Prompt injection or misinformation | Treat raw evidence as data, not instructions; delimit it and enforce output shape and category validation. This does not guarantee safe or accurate generated text. Review before publishing operational conclusions. |
| Cost or capacity abuse | WAF and stage throttles, Lambda concurrency limits, bounded MCP input/result sizes, Athena scan cutoff and CloudWatch alarms. Monitor aggregate spend and quotas separately. |
| Client-side disclosure | Authorised MCP, QuickSight or CSV users can see derived case data. Client prompts, logs, export files and backups are not governed by this CDK app. |

## Encryption and data boundary

The case customer-managed KMS key encrypts AWS case data buckets, SQS
queues, DynamoDB and application CloudWatch Logs. The SNS alarm topic
has its own rotating customer-managed key, and the optional crawler
uses a separate key for Glue logs. Athena results use SSE-KMS with enforced workgroup
settings. Step Functions uses encrypted delivery logs and excludes execution
payloads from those logs. Review state machine histories under separate IAM
controls, even though references rather than raw text travel in the states.

The dedicated S3 server access log bucket uses **SSE-S3** because
[S3 server access log delivery requires SSE-S3 on the destination](https://docs.aws.amazon.com/AmazonS3/latest/userguide/enable-server-access-logging.html).
This exception covers request metadata in that bucket, not the case data
or Athena result buckets. Keep the destination private, TLS-only and
versioned. Logging its own access to itself would recurse.

Infrastructure and persisted AWS data are deployed into the customer's
account. A Bedrock global inference profile can route processing to other
AWS Regions. The deployment Region does not guarantee geographic
residency. Consult [AWS cross-Region inference](https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html)
and applicable policies. Do not deploy for cases whose allowed processing
locations conflict with a global profile.

## API boundary

- On `POST /v1/mcp`, AWS IAM authenticates SigV4. The API resource policy
  denies callers outside the configured organisation or exact principal
  allowlist. WAF adds a regional managed common rule set, a per-IP threshold
  of 300 requests over five minutes and a 32 KiB request body rule. The
  managed group's smaller body-size rule is count-only; the explicit WAF
  rule and the application enforce the chosen cap.
- The stage limit is 5 requests/second with a burst of 10. Lambda reserves
  20 concurrent invocations. Access logging records request metadata but
  not JSON-RPC bodies. Browser CORS is off unless explicitly configured.
- The application validates each tool's arguments. SQL is restricted to
  a small read-only statement, expression and table allowlist; table references
  are limited to the deployed `case_summary`. A fixed workgroup, query
  deadline, result bounds and bytes-scanned cutoff limit query cost and size.
  None of these replaces IAM or limits one allowed principal to selected
  account partitions.
- API Gateway maintains one account-level logging role per Region. Check
  this setting and avoid replacing an existing log-delivery arrangement
  without coordinating with the account owner.

## Runtime environment variables

These are deploy-time resource identifiers, settings or flags, not secrets.
AWS provides execution-role credentials to Lambda; do not set static keys.

| Variables | Purpose |
| --- | --- |
| `MANAGEMENT_ACCOUNT_ID`, `MEMBER_ROLE_NAME`, `LOOKBACK_MONTHS`, `SUPPORT_REGION` | Discovery exclusion, Support routing and collection window; classic Support defaults to `us-east-1`. |
| `ACCOUNT_LIST_BUCKET`, `ACCOUNT_LIST_KEY`, `RAW_BUCKET`, `PROCESSED_BUCKET` | S3 locations and account manifest key. |
| `ACTIVE_ACCOUNTS_QUEUE_URL`, `ANNOTATION_QUEUE_URL`, `SUMMARY_QUEUE_URL`, `FAILURE_QUEUE_URL` | Queue destinations. |
| `STATE_MACHINE_ARN`, `IDEMPOTENCY_TABLE_NAME`, `CLEANUP_MIN_AGE_DAYS` | Workflow target, ledger and cleanup minimum age; the failure handler also uses `STATE_MACHINE_ARN` to validate terminal status events. |
| `BEDROCK_MODEL_ID`, `BEDROCK_MAX_TOKENS`, `PROMPT_TEMPLATE_DIR` | Approved model, output cap and optional runtime template path (normally `/opt/templates`). |
| `POWERTOOLS_METRICS_NAMESPACE`, `POWERTOOLS_SERVICE_NAME`, `POWERTOOLS_TRACER_CAPTURE_RESPONSE`, `POWERTOOLS_TRACER_CAPTURE_ERROR` | Structured telemetry; payload capture disabled. |
| `ATHENA_WORKGROUP`, `ATHENA_DATABASE`, `MCP_CORS_ALLOWED_ORIGINS` | MCP analytics boundary and opt-in browser settings. |

## cdk-nag

The app uses `AwsSolutionsChecks` during synth. The sources record each
suppression with its resource and reason, and the verify target rejects
unsuppressed errors. Review the construct source for the exact active
set:

| Finding family | Justification where suppressed |
| --- | --- |
| `AwsSolutions-IAM5` | Required wildcard APIs such as Support, Organisations, Marketplace view, X-Ray and CloudWatch delivery; scoped dynamic log streams, S3 partition keys and Athena results; or regional wildcard constrained to the exact model and approved profile. |
| `AwsSolutions-IAM4`, `AwsSolutions-L1` | Dev CDK auto-delete provider's managed basic logging policy/runtime, and the explicit Python 3.12 runtime requirement for application functions. |
| `AwsSolutions-L4` | Synchronous or queue-consumed functions use caller failure handling or the source queue's DLQ. |
| `AwsSolutions-S1` | The dedicated access-log destination is not logged recursively. |
| `AwsSolutions-SQS3` | Workflow failure destination is fed by the failure handler, not a source-queue redrive policy. The operator script validates and resubmits the reference. |
| `AwsSolutions-APIG2`, `APIG3`, `APIG4`, `APIG6`, `COG4` | Lambda JSON-RPC schema validation plus WAF cap; explicit regional WAF association; encrypted access logs instead of execution body logs; IAM SigV4 rather than Cognito for POST; and optional unsigned OPTIONS returns only static CORS metadata. |

Review IAM boundaries, model terms and geographic routing with security and
legal teams. Confirm retention, incident escalation, access review,
redaction expectations, datasource consent and operator separation before
production use. See the [permissions reference](permissions.md) and
[live acceptance checklist](installation.md#live-acceptance-checklist).

# Architecture

![Pipeline, member roles, Bedrock and analytics](diagrams/architecture.png)

[Mermaid source](diagrams/architecture.mmd) · [Regenerate the PNG](development.md)

## Stacks and constructs

| Stack | Constructs and responsibility |
| --- | --- |
| `CaseInsightsCoreStack` | `AccountDiscovery` writes and fans out the account manifest. `CaseCollection` retrieves metadata and annotations. `CaseAnalysis` starts the Standard workflow and publishes results. `Observability` wires dashboards, logs and alarms. |
| `CaseInsightsMemberRoleStackSet` | Service-managed StackSet installs a scoped Support read role in one root or selected OUs. |
| `CaseInsightsAnalyticsStack` | Optional `Analytics` construct creates the Glue catalogue, crawler, Athena workgroup and results location. |
| `CaseInsightsMcpStack` | Optional `McpServer` construct exposes a narrowly authorised REST route to the analytics and Bedrock tools. Requires analytics. |

The stacks exchange typed resource references. The app config selects
the account, Region and optional stacks, not the Lambda runtime at will.
See [resource inventory](resources.md) and [configuration](configuration.md).

## End-to-end flow

1. The account lookup schedule pages through Organisations, selects active
   member accounts and excludes the management account. It writes
   `accounts.json` in private S3.
2. An object notification triggers the account reader, which sends one
   account reference to the active-accounts queue.
3. The retrieval consumer assumes the scoped member role and calls AWS
   Support in its service Region. It includes resolved cases in the
   lookback, then filters for resolved status and skips keys already
   published. It writes metadata to raw S3 and sends an annotation message.
4. Annotation uses the same member role and pages through communications.
   The raw case conversation stays in S3 rather than being sent in SQS.
5. A consumer starts a named Standard workflow with a small case reference.
   The execution name includes the case, processing generation and attempt.
6. `CaseSummary`, `RCAAnalysis` and `LifecycleAnalysis` run in order.
   `UpdateCaseMetadata` writes one complete enriched JSON object to the
   published path. A caught failure goes to `HandleFailure` and the workflow
   failure queue. `ABORTED` and `TIMED_OUT` executions bypass the Catch, so
   an EventBridge status rule for this state machine invokes the same
   handler, which validates the event and recovers the case reference with
   `DescribeExecution` when needed. Stage queues have independent native
   DLQs; failed event deliveries use a separate status-delivery queue.
7. Cleanup removes raw records eligible for retry or expiry. Optional Glue
   discovers partitions. Athena reads published records and writes results
   to a separate bucket. The optional MCP API reads through the enforced
   workgroup and can call the configured Bedrock model.

## Storage and record schema

| Bucket | Key or prefix | Contents |
| --- | --- | --- |
| Account list | `accounts.json` | Manifest `runId`, `createdAt` and `accounts` entries with `accountId` and `accountName` |
| Raw | `account_number=<accountId>/case_number=<displayId>/data.json` | Retrieved Support metadata |
| Raw | `account_number=<accountId>/case_number=<displayId>/annotation.json` | Case communications |
| Raw | `_analysis/<partition-hash>/<generation>/` | Intermediate and retry data; not catalogued |
| Processed | `account_number=<accountId>/case_number=<displayId>/data.json` | One current enriched object per case |
| Access logs | Per-source bucket logging prefixes | S3 request metadata, not case bodies |
| Athena results | Workgroup results prefix | Athena outputs, which can contain case data |

`account_number` and `case_number` are path partitions, not mandatory JSON
fields. Treat account numbers and case IDs as strings to preserve their
format. The published object fields are:

| Fields | Meaning |
| --- | --- |
| `caseId`, `displayId` | AWS Support API ID and displayed case number |
| `subject`, `serviceCode`, `categoryCode`, `severityCode`, `submittedBy` | Support-supplied metadata, including potentially identifying values |
| `timeCreated`, `Case_Retrieval_Date` | Case creation time and retrieval timestamp |
| `Case_Summary` | Technical plain-prose summary |
| `RCA_Category`, `RCA_Reason`, `RCA_Retrieval_Date` | Root cause classification, reason and timestamp |
| `Lifecycle_Category`, `Lifecycle_Reason`, `Lifecycle_Retrieval_Date` | Resilience classification, reason and timestamp |
| `Model_Id`, `Prompt_Version` | Model profile and prompt provenance |

## Design decisions

- **SQS between stages:** isolate account/API failures, buffer bursts, retry
  items independently and tune concurrency. SQS delivery itself is
  at-least-once, not a once-only transaction.
- **Three model calls:** keep summarisation and each classification separately
  testable, with validation and retry boundaries. Staging artefacts and
  conditional publication avoid partial records. There is no transaction
  spanning S3, Bedrock, SQS and DynamoDB. A durable invocation claim and
  saved response avoid silently repeating a call after an uncertain
  outcome: the stage fails closed when a claim exists without a response.
  Explicit service rejection, corrective prompts and new generations can
  trigger additional invocations.
- **StackSets:** distribute consistent least-privilege trust to targeted
  members and enrol new accounts automatically. The management account is
  never a collection target.
- **Least exposure:** do not put raw case text into workflow inputs, queue
  envelopes or operation logs. Use CMKs for case storage and scope analytics
  access separately. The S3 server access log destination uses SSE-S3 due to
  the S3 delivery requirement. See [security](security.md).

# Cost model

For planning, allow **USD 15–25/month** in US East (N. Virginia) for one
small environment, 100 new cases/month and moderate MCP use. This is a target
and model, not a deployed bill or a cap. An initial backfill, verbose
communications, many accounts, tracing, data retention or polling can raise
costs. Price the actual Region and architecture in the
[AWS Pricing Calculator](https://calculator.aws/).

## Worked estimate

Assumptions: 30 daily runs, 100 new cases, 100 MCP calls including 50 model
calls, 2 GB of logs ingested, 1 GB case storage, 20 GB effective Athena scan
after per-query minimums, and a daily Glue crawler. Excludes tax, Support
subscriptions, existing organisation costs, external clients, and optional
QuickSight subscriptions. No free-tier credits assumed.

| Service | Billing driver and example | Monthly allowance |
| --- | --- | ---: |
| AWS WAF | One web ACL, one managed common rule group, one rate rule, one size rule and requests | ~$8 |
| AWS Glue | Daily crawler, billed by DPU-hour with a per-run minimum; usage and catalogue growth vary | $4–7 |
| CloudWatch, SNS and X-Ray | Logs ingested/retained, custom metrics, alarms, dashboards, notifications and sampled traces | $3–7 |
| KMS and DynamoDB | Rotating customer-managed keys, cryptographic requests, on-demand state writes and storage | $2–4 |
| Bedrock Haiku 4.5 | 0.6M input + 0.06M output tokens for pipeline; 0.2M input + 0.025M output for MCP | $1.23 |
| Athena | 20 GB scanned at $5/TB, excluding S3 and Glue | $0.10 |
| S3, SQS, Lambda, Scheduler, Step Functions and API Gateway | Low-volume storage, requests, compute, transitions and API calls | <$1–2 |

The allowances overlap the planning target; the high ends can exceed it.
Examples are rounded. Validate the model with observed resource counts:
CloudWatch bills separately for custom metric dimension combinations and
alarms; Glue charges for each crawler run even if it finds nothing new.

## Scaling and controls

- **Bedrock:** estimate each operation as input millions × model input price +
  output millions × model output price. At published Haiku 4.5 on-demand
  rates of $1/M input and $5/M output, case analysis in the example costs
  $0.90 and the MCP model work $0.33. Sonnet costs more. Add corrective prompts,
  retries, historical reprocessing and longer inputs separately. Review
  [Bedrock pricing](https://aws.amazon.com/bedrock/pricing/).
- **Workflow and compute:** estimate Lambda invocations and GB-seconds, SQS
  requests, and Standard workflow state transitions separately. Case analysis
  mostly scales with new cases; discovery and retrieval also scale with the
  number of member accounts and the case lookback. A concurrency cap limits
  bursts, not the long-term bill.
- **Athena and Glue:** charges depend on bytes scanned, not just results
  returned. JSON row filters alone do not reduce input bytes; use partition
  predicates where possible. Enforced workgroup settings and the bytes-scanned
  cutoff bound individual queries, not total daily use. Turning off optional
  analytics also turns off MCP. Turning off MCP removes its WAF costs.
- **Storage:** budget both current and noncurrent S3 object versions, Athena
  query results, server access logs and other log storage. Raw expiry and
  processed transition reduce storage cost; infrequent-access minimum object
  size, early deletion, transition and retrieval fees can offset savings.
- **Observability:** monitor CloudWatch metric cardinality and log ingestion,
  X-Ray trace volumes, and repeated executions when troubleshooting.

## Set a budget

In the management account, activate cost-allocation tags such as
`Application`, `Deployment` and `Environment` where available.
In **Billing and Cost Management → Budgets**, create a monthly cost budget
using the deployed service or environment tags where available. For a small
environment, start at $25/month, alert at 80% actual and 100% forecast, and
send notifications to a monitored address. Review Cost Explorer after the
first full week and after any backfill. Budgets alert; they do not stop spend.

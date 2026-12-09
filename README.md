# Case Insights: analyse resolved AWS Support cases

## Overview

Case Insights collects resolved AWS Support cases from reachable member
accounts in one AWS Organisation. It uses Amazon Bedrock to summarise each
case, classify its root cause and identify a resilience practice that could
help prevent a recurrence. The pipeline runs in the management account.
Optional Athena and MCP interfaces support trend analysis, and a CSV export
supports offline analysis.

## Architecture

![Case Insights pipeline and optional analytics interfaces](docs/diagrams/architecture.png)

1. EventBridge Scheduler starts account lookup. It lists active member
   accounts and writes an S3 manifest, excluding the management account.
2. An S3 event starts the account reader, which queues one message per member.
3. Case retrieval assumes a scoped member role, finds resolved cases within the
   lookback, checks for existing processed records and stores new metadata.
4. Case annotation reads communications through the same scoped member role
   and queues a case reference for analysis.
5. The starter creates a named Step Functions Standard execution per case.
6. Analysis summarises and classifies the case with three Bedrock calls, then
   publishes a complete record. Failed stages can be recovered from DLQs.
7. Scheduled cleanup removes eligible raw data. Optional Glue, Athena and
   MCP use the processed bucket, not the raw conversations.

See [architecture](docs/architecture.md) for the diagram source, schema and
design decisions.

## Cost

Budget **USD 15–25/month** for one small deployment in `us-east-1` with
100 new cases/month and moderate MCP use. This is not a measured bill. Optional
QuickSight, AWS Support, historical backfill and tax are excluded.

| Main driver | Example monthly allowance |
| --- | ---: |
| WAF and Glue crawler | $12–15 |
| CloudWatch, SNS, X-Ray, KMS and DynamoDB | $4–9 |
| Bedrock Haiku 4.5 and Athena | $1.33 |
| Other serverless compute, storage and requests | <$1–2 |

See [assumptions, cost controls and budgets](docs/cost.md). Actual charges
can exceed the planning range.

## Prerequisites

- Node.js 20.19 or newer, Python 3.12 with `venv` and `pip`, AWS CLI v2,
  and a Bash shell. The repository pins the CDK v2 CLI; use `npx cdk`.
  Neither Docker nor Finch is required. CDK builds Lambda assets locally
  using pinned, hashed Linux x86_64 CPython 3.12 wheels.
- A profile for the Organisation **management account** with the
  [deployment permissions](docs/permissions.md). Member accounts need a
  qualifying AWS Support plan, such as Business or Enterprise.
- Trusted access for CloudFormation StackSets and access to the chosen
  Bedrock global inference profile. See the
  [AWS prerequisites](docs/installation.md#aws-prerequisites) for first-use
  Anthropic and data residency considerations.

## Quick-start deployment

Run in Bash. Replace every quoted `<placeholder>` before use. Start with
`dev` in a suitable AWS Organisation before deploying to production. See
[installation](docs/installation.md) for the full configuration and checks.

```bash
# 1. Clone and install.
git clone https://github.com/bsadkins/factorytestsample3.git
cd factorytestsample3
npm ci
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt

# 2. Configure. Copy the example only for a new configuration.
export AWS_PROFILE='<management-account-profile>'
export AWS_DEFAULT_REGION='us-east-1'
REGION="$AWS_DEFAULT_REGION"
export AWS_REGION="$REGION"
ORG_ID=$(aws organizations describe-organization --query 'Organization.Id' --output text)
MANAGEMENT_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
printf 'Organisation: %s; caller account: %s\n' "$ORG_ID" "$MANAGEMENT_ACCOUNT_ID"
cp config/example.json config/prod.json
# Set environment=prod and edit uniqueId, orgId, managementAccountId, region,
# memberRoleTargets, enableAnalytics, enableMcp, alarmEmail, bedrockModelId,
# and mcpAllowedPrincipals when MCP is enabled.
```

Confirm the caller is the management-account principal before proceeding.
Apply your configuration edits, then run:

```bash
# 3. Run all local quality checks.
npm run verify

# 4. Enable StackSets trusted access and bootstrap (once per account/Region).
aws cloudformation activate-organizations-access --region "$REGION"
npx cdk bootstrap "aws://$MANAGEMENT_ACCOUNT_ID/$REGION"

# 5. Review and deploy.
npx cdk diff --all -c env=prod
npx cdk deploy --all -c env=prod --require-approval broadening
# 6. Confirm the SNS subscription using the confirmation email.
```

The service-managed StackSet installs the role in targeted members and
automatically deploys it to new accounts in those targets. It never installs
the role into the management account.

### Validate in AWS

```bash
UNIQUE_ID='<uniqueId>'
aws cloudformation list-stacks --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE \
  --query "StackSummaries[?starts_with(StackName,'CaseInsights')].StackName"
aws cloudformation list-stack-instances --stack-set-name "CaseInsights-MemberRole-$UNIQUE_ID" \
  --call-as SELF --query 'Summaries[].[Account,Status]' --output table
aws lambda invoke --function-name "Lambda-AccountLookup-$UNIQUE_ID" \
  --cli-binary-format raw-in-base64-out --payload '{}' /dev/stdout
# If analytics is enabled, start the crawler after processing finishes.
aws glue start-crawler --name "case-insights-partition-crawler-$UNIQUE_ID"
```

Wait for StackSet instances to show `CURRENT` before invoking lookup. After
the crawler finishes, select workgroup `CaseInsights-<uniqueId>` and the
`AthenaDatabase` stack output (hyphens in `uniqueId` become underscores).
In Athena, run:

```sql
SELECT RCA_Category, count(*) FROM case_summary GROUP BY 1 ORDER BY 2 DESC;
```

Deployment, repeat-deploy, real Support collection, model invocation, Glue /
Athena and Kiro acceptance require a live AWS Organisation. The local checks
do not establish that these flows work in your account. Follow the
[live checklist](docs/installation.md#live-acceptance-checklist).

## Run the guidance

See [daily use](docs/usage.md), [monitoring](docs/monitoring.md),
[logging](docs/logging.md), and the [operator runbook](docs/runbook.md).
Use [Athena](docs/athena.md), [QuickSight](docs/installation.md#optional-quicksight),
the [CSV exporter](docs/csv_export.md), or the [MCP setup](docs/mcp-server-deployment.md).
Connect Kiro by copying `.kiro/settings/mcp.json.example`, setting
`MCP_SERVER_URL` to the deployed `/v1/mcp` endpoint and `AWS_REGION` to the
deployment Region, and setting the absolute Python and script paths.
Use credentials for the approved AWS principal.

| MCP tool | Use |
| --- | --- |
| `query_athena` | Run bounded, read-only SQL |
| `analyze_with_bedrock` | Ask the approved model to analyse supplied input |
| `get_case_summary` | Get a filtered RCA distribution |
| `analyze_case_summaries` | Analyse summaries for a date range with Bedrock |
| `get_temporal_patterns` | Compare day-of-week, week-of-month and monthly trends |
| `get_rca_analysis` | Review root cause distributions |
| `get_lifecycle_analysis` | Review resilience-lifecycle distributions |
| `get_service_trends` | Compare services by date and root cause |

## Next steps and updates

- Review the [security and privacy responsibilities](docs/security.md) before
  collecting any cases or exposing MCP to a client.
- Start with a small target OU. Compare synthetic expectations and observed
  results, then follow the [runbook](docs/runbook.md) to expand.
- Review [prompts and classification](docs/prompts.md) before using the
  results for governance decisions. Model output is not a verified RCA.
- Update with `npm run verify && npx cdk deploy --all -c env=prod --require-approval broadening`
  after reviewing `cdk diff`. Existing results
  do not change with the prompt or model; see the
  [opt-in reprocessing procedure](docs/runbook.md#reprocess-historical-cases).

## Cleanup

`npx cdk destroy --all -c env=prod` removes deployed stacks, subject to
protection, dependencies and StackSet state. Production data buckets and the
case encryption key are retained. See the
[teardown procedure](docs/installation.md#teardown-and-retained-resources)
before deleting versions or scheduling key deletion.

## FAQ, known issues and limitations

- **Missing cases?** Only cases with resolved status and a matching creation
  date are collected. Collection excludes the management account and depends
  on role rollout and qualifying Support. See
  [troubleshooting](docs/troubleshooting.md).
- **No recent Athena results?** Wait for the next crawler run or start one
  after processing; starting it is not the same as finishing it.
- **Are calls exactly once?** The pipeline protects publication and skips
  already processed cases on normal runs. It reuses saved responses and
  fails closed on ambiguous invocations. Corrections, explicit service
  rejections and approved reprocessing may cause additional calls. There
  is no exactly-once transaction spanning AWS services.
- **Does the deployment Region guarantee residency?** No. Global inference
  can process inputs in other Regions; enabling this deployment requires
  approval for that routing. CSV and MCP also put data in client custody.
- **Does the deployment grant model access by itself?** An AWS account may
  still need Anthropic's first-use declaration, Marketplace entitlement,
  sufficient quota, and permissive applicable IAM/SCP controls.

## Documentation

| Deployment and design | Operation and development |
| --- | --- |
| [Architecture](docs/architecture.md) | [Usage](docs/usage.md) |
| [Installation](docs/installation.md) | [Athena](docs/athena.md) |
| [Configuration](docs/configuration.md) | [CSV export](docs/csv_export.md) |
| [Permissions](docs/permissions.md) | [MCP deployment](docs/mcp-server-deployment.md) |
| [Security](docs/security.md) | [Prompts and taxonomy](docs/prompts.md) |
| [Resources](docs/resources.md) | [Monitoring](docs/monitoring.md) |
| [Costs](docs/cost.md) | [Logging](docs/logging.md) |
| [Architecture diagram source](docs/diagrams/architecture.mmd) | [Runbook](docs/runbook.md) |
| [Architecture diagram PNG](docs/diagrams/architecture.png) | [Troubleshooting](docs/troubleshooting.md) |
| [Contributing](CONTRIBUTING.md) | [Development](docs/development.md) |

## Revisions and notices

See the [changelog](CHANGELOG.md), [code of conduct](CODE_OF_CONDUCT.md) and
[MIT-0 licence](LICENSE). This repository is not an AWS Support service and
does not include an AWS Support subscription. Review data handling and model
terms with your security and legal teams before use.

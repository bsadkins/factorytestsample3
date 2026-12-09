# IAM and deployment permissions

Separate the bootstrap administrator, routine deployer, CloudFormation
execution role, runtime roles and data readers. These roles serve different
purposes. Do not give a collector or MCP caller deployment privileges.
Use the management account and short-lived credentials.

## Deployment principals

The one-time administrator needs to activate StackSets trusted access,
set up the CDK bootstrap stack, create required service-linked roles, and
apply the approved CloudFormation execution policy. The bootstrap
CloudFormation deployment creates IAM roles, a staging S3 bucket, an ECR
repository and an SSM version parameter. Do not use a developer identity
with permanent administrator access. An administrator can supply an
approved execution policy to `npx cdk bootstrap` with
`--cloudformation-execution-policies <policy-arn>`.

For a routine deployer using the standard CDK bootstrap qualifier, delegate
only the required bootstrap roles for this account and Region. Adapt the
following policy and the bootstrap role trust to your identity setup.
Use only the lookup roles needed for diff/synth; the project does not use
container assets, so no image-publishing role is needed here.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": [
        "arn:aws:iam::<management-account-id>:role/cdk-hnb659fds-deploy-role-<management-account-id>-<region>",
        "arn:aws:iam::<management-account-id>:role/cdk-hnb659fds-file-publishing-role-<management-account-id>-<region>",
        "arn:aws:iam::<management-account-id>:role/cdk-hnb659fds-lookup-role-<management-account-id>-<region>"
      ]
    },
    {
      "Effect": "Allow",
      "Action": ["cloudformation:DescribeStacks", "cloudformation:DescribeStackEvents"],
      "Resource": [
        "arn:aws:cloudformation:<region>:<management-account-id>:stack/CaseInsights*/*",
        "arn:aws:cloudformation:<region>:<management-account-id>:stack/CDKToolkit/*"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws:ssm:<region>:<management-account-id>:parameter/cdk-bootstrap/hnb659fds/version"
    }
  ]
}
```

This is a delegation policy, not a CloudFormation resource execution
policy or a bootstrap policy. Scope the latter to the resource inventory
from a local synth and the enabled stacks. Its action families are:

| Resource group | Execution permissions to review and scope |
| --- | --- |
| IAM and StackSets | Create/update/delete the synthesised roles and inline policies; pass only the named execution roles to the intended services; deploy and query the service-managed StackSet. Restrict creation to the environment's naming patterns where supported. |
| Core | Manage case S3 buckets and policies, queues and redrive policies, DynamoDB ledger, KMS key/alias and grants, Lambda code/layers/invocation permissions, Scheduler targets and Step Functions state machine. |
| Observability | Manage the application log groups, dashboard, alarms, SNS topic/subscription, resource and delivery policies, and required tracing setup. |
| Analytics (optional) | Manage only the Athena workgroup, Glue catalogue resources and crawler within this deployment, its results bucket and crawler log key. |
| MCP (optional) | Manage the regional REST API and deployment, WAF rules and association, Lambda, access logs, and account-level API Gateway logging role. |

Some create/list operations and shared regional control-plane APIs do not
support ARN scoping. Scope those by action, Region, ownership boundaries or
tags when supported. Use a separate read/operations role for AWS validation
and [recovery](runbook.md). Do not subscribe to Marketplace products using
the CDK deployer unless it is separately authorised to do so.

## Runtime roles

Each function assumes its own Lambda execution role. Common access comprises
writing streams in its named log group and publishing X-Ray traces;
EMF metrics are emitted through logs. KMS grants follow the encrypted
resources used by each role.

| Role | Work and access |
| --- | --- |
| Account lookup | Organisations `ListAccounts`, writes the account manifest; no Support or model permission. |
| Account reader | Reads the event's version of `accounts.json`, sends account messages; no case-content permission. |
| Case retrieval | Consumes account messages, assumes the named member role, checks processed keys, writes raw metadata and queues annotation. Uses the ledger for SQS idempotency. |
| Case annotation | Consumes annotation messages, assumes the named member role, reads and writes the raw case prefix and queues summary. Uses the ledger for SQS idempotency. |
| Start Step Functions | Consumes summary messages, checks case state, uses the ledger and starts the configured state machine. |
| Summary, RCA and lifecycle | Read/write narrow analysis artefacts, use the ledger and invoke the approved Bedrock profile. Only these and MCP have model grants. |
| Update case metadata | Reads raw and analysis outputs and conditionally writes the processed record. Uses the ledger to coordinate case publication. |
| Failure handler | Checks whether a case already made it to the processed bucket, records failure and sends a reference to the workflow failure queue when needed. It can call `states:DescribeExecution`, scoped to this state machine's executions, to recover a case reference from a terminal status event. |
| Cleanup | Lists eligible raw and processed references and deletes only eligible raw objects; no model permission. |
| Scheduler and state machine | Scheduler can invoke only its targets. Step Functions can invoke only the task Lambdas; log and tracing APIs may require wildcard resources. |
| Glue crawler (optional) | Reads processed records, updates catalogue partitions for the fixed table, and writes service-named crawler logs. |
| MCP Lambda (optional) | Uses the configured workgroup and catalogue, reads processed case objects, writes under the Athena results prefix, and invokes the configured Bedrock profile. No raw bucket access. |
| API Gateway access logger (optional) | Regional API Gateway account log delivery role, scoped to Case Insights access log groups. Review the shared regional setting before deploy. |
| Dev bucket auto-delete provider | CDK-managed provider that empties its assigned deployment buckets during deletion. Not a production data lifecycle role. |

S3 `HeadObject` is covered by `s3:GetObject`; a bucket-scoped `s3:ListBucket`
grant is needed for missing objects to return `404` rather than `403`.
Streams, object keys and partition names can be dynamic. Grant narrowly
within the specific log group, bucket or queue; do not scope case readers
to other environments.

### Member-account role

The service-managed StackSet creates `Support-Case-Analysis-Role-<uniqueId>`
in each targeted member. Trust requires the management account's exact
collection role identities (retrieval and annotation) and
`aws:PrincipalOrgID` equal to `orgId`. The role does not trust all accounts
in the organisation. It grants only `support:DescribeCases` and
`support:DescribeCommunications` on `Resource: "*"`, because the AWS Support
actions do not support resource-level authorisation.

### Model and Marketplace grants

The model roles allow `bedrock:InvokeModel` on the configured inference
profile and its exact foundation model ID when routed through that profile,
with explicit denies for unapproved resources or direct use of the
foundation model. Destination Region matching is necessarily broad for a
global profile. `aws-marketplace:Subscribe` requires the approved product ID
and rejects unapproved or missing product IDs. `ViewSubscriptions` has no
product-level condition or resource scope, so the view action is `Resource:
"*"`; it does not grant subscribing to another model. See
[model prerequisites](installation.md#aws-prerequisites).

## Query and export access

| Caller | Minimum capability to grant, in addition to account/key policies |
| --- | --- |
| Athena or QuickSight | `athena:StartQueryExecution`, `GetQueryExecution`, `GetQueryResults`, and optionally `StopQueryExecution` on the workgroup; `GetDataCatalog` on `AwsDataCatalog`; Glue read/list partition and table access for `case_summary` and its parent database/catalogue. Read the processed prefix and list the processed bucket; read/write the workgroup results prefix and grant required KMS decrypt/data key operations. Add only console discovery permissions needed for the UI. If Lake Formation governs the data, grant its permissions separately. |
| CSV exporter | `s3:ListBucket` on the processed bucket, `s3:GetObject` for `account_number=*/case_number=*/data.json`, and `kms:Decrypt` on the data key. Do not grant access to raw case text. |
| MCP client | `execute-api:Invoke` for the exact `McpInvokeArn` stack output, credentials from an allowed IAM principal, and eligibility under the organisation policy. No direct data bucket grants needed. A role exposed through MCP can read the deployed case table; filters are not an account-level authorisation boundary. |

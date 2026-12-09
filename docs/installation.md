# Installation

Deploy to the management account of an AWS Organisation. The repository uses
AWS CDK v2; CDK packages and uploads Lambda assets during deployment. No
manual artefact upload or member-account bootstrap is needed.

## AWS prerequisites

- On the workstation: AWS CLI v2, Bash, Node.js 20.19 or later, and an
  actual Python 3.12 with `venv` and `pip`. Do not use a different Python
  minor version. Docker and Finch are not required. The local bundler
  installs pinned, hashed Linux x86_64 CPython 3.12 binary wheels. It needs
  access to the configured Python package index or a matching local wheel
  cache. Set `CASE_INSIGHTS_PYTHON` to the absolute executable path if needed.
- A short-lived AWS credential profile for the Organisation management
  account. Follow the [deployment permissions](permissions.md). The
  Organisation must have all features enabled for service-managed StackSets.
- Member accounts need AWS Support API access. The project targets Business
  or Enterprise Support; check capacity and eligibility with
  [AWS Support](https://docs.aws.amazon.com/awssupport/latest/APIReference/Welcome.html).
  A member with no qualifying plan or no usable role is skipped.
- Check availability of the configured Bedrock profile in the **source**
  Region, applicable SCPs, model quota and the first-use Anthropic
  requirement. AWS can require a one-time business use-case declaration;
  permissions do not submit that declaration. An authorised administrator
  can use the
  [Bedrock API/CLI procedure](https://docs.aws.amazon.com/bedrock/latest/userguide/model-access.html)
  instead of a console toggle. Do not submit case content in a use-case
  declaration. The profile is global; do not use the application if required
  processing locality is incompatible with
  [global inference](https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html).

For a first-use account, an administrator who has approved the AWS form
payload can submit it through the CLI (normally once per account or
Organisation; opt-in Regions can differ):

```bash
aws bedrock put-use-case-for-model-access \
  --region '<supported-source-region>' \
  --form-data 'fileb://<path-to-approved-use-case-form>'
```

Use AWS's current form fields and wait for the model entitlement to become
available. The application does not submit the form or grant an account
access that AWS has not authorised.

## 1. Clone and install

```bash
git clone https://github.com/bsadkins/factorytestsample3.git
cd factorytestsample3
npm ci
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
```

## 2. Configure

Replace quoted `<placeholders>` first. Run these from the repository root.

```bash
export AWS_PROFILE='<management-account-profile>'
export AWS_DEFAULT_REGION='us-east-1'
REGION="$AWS_DEFAULT_REGION"
export AWS_REGION="$REGION"
ORG_ID=$(aws organizations describe-organization --query 'Organization.Id' --output text)
MANAGEMENT_ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
aws organizations describe-organization --query 'Organization.MasterAccountId' --output text
aws organizations list-roots --query 'Roots[].[Id,Name]' --output table
printf 'orgId=%s managementAccountId=%s region=%s\n' \
  "$ORG_ID" "$MANAGEMENT_ACCOUNT_ID" "$REGION"

# Only copy on initial setup; do not overwrite your existing environment file.
cp config/example.json config/prod.json
```

Confirm the caller account is the management account. Edit `config/prod.json`
with a distinct `uniqueId`, `environment: "prod"`, `orgId`,
`managementAccountId`, `region`, and the OU IDs or root ID in
`memberRoleTargets`. Set `enableAnalytics` and `enableMcp` deliberately; MCP
requires analytics and an approved `mcpAllowedPrincipals` list. Set
`alarmEmail` to a monitored address, and choose the approved `bedrockModelId`.
Use [configuration](configuration.md) for every field, including the model
limits, schedules and retention windows.
Keep your account settings and alarm addresses out of public commits.
If deploying another Region, update `REGION`, `AWS_DEFAULT_REGION` and
`AWS_REGION` to match it before using the AWS CLI commands.

## 3. Verify locally

```bash
npm run verify
```

This runs lint, type checking, unit and CDK tests, synth and cdk-nag. It uses
the real local asset bundler. It does not deploy stacks or call Bedrock.

## 4. Enable trusted access and bootstrap

As the authorised management-account administrator, activate
[trusted access for CloudFormation StackSets](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/stacksets-orgs-activate-trusted-access.html)
once for the Organisation:

```bash
aws cloudformation activate-organizations-access --region "$REGION"
aws cloudformation describe-organizations-access --region "$REGION"
```

Alternatively choose **CloudFormation → StackSets → Activate trusted access**
in the management account. The trusted service principal is
`member.org.stacksets.cloudformation.amazonaws.com`. Prefer the
CloudFormation activation command or console to let CloudFormation
complete its service-side setup. Trusted access is shared infrastructure;
do not disable it as part of this application's teardown. Bootstrap each deployment
account and Region once:

```bash
npx cdk bootstrap "aws://$MANAGEMENT_ACCOUNT_ID/$REGION"
```

Review the privileges of the bootstrap execution role first. An organisation
may require a bounded execution policy or deployment permission boundary;
see [permissions](permissions.md#deployment-principals).

## 5. Review and deploy

```bash
npx cdk diff --all -c env=prod
npx cdk deploy --all -c env=prod --require-approval broadening
```

Read the diff before approving it, particularly IAM, bucket policies, member
targets and retention. Auto-deployment covers new members in the selected
targets. There is no manual role installation per account. Check instance
status independently of the management-account stack status.

For a development environment, start from `config/dev.json`, replace the
placeholders, set a different `uniqueId`, and use `-c env=dev`. Use an
authorised test Organisation or separate target OUs when possible. Verify
role naming and existing role ownership before running multiple environments
against the same members. Dev resources may be deleted with the dev stack.
Do not use prod data for dev acceptance.

```bash
npx cdk diff --all -c env=dev
npx cdk deploy --all -c env=dev --require-approval broadening
```

## 6. Confirm alarm delivery

Confirm the SNS subscription using the email sent to `alarmEmail`, then check
that the subscription is confirmed. See
[monitoring](monitoring.md#sns-notification-setup).

## Live acceptance checklist

None of these steps is satisfied by local tests alone. Use a known, eligible
member and a recent resolved case for an end-to-end check. Keep case data
out of screenshots, terminal logs and support requests.

```bash
UNIQUE_ID='<uniqueId>'
aws cloudformation list-stacks --stack-status-filter CREATE_COMPLETE UPDATE_COMPLETE \
  --query "StackSummaries[?starts_with(StackName,'CaseInsights')].StackName"
aws cloudformation list-stack-instances --stack-set-name "CaseInsights-MemberRole-$UNIQUE_ID" \
  --call-as SELF --query 'Summaries[].[Account,Status]' --output table
aws lambda invoke --function-name "Lambda-AccountLookup-$UNIQUE_ID" \
  --cli-binary-format raw-in-base64-out --payload '{}' /dev/stdout
# After at least one eligible case has finished processing:
aws glue start-crawler --name "case-insights-partition-crawler-$UNIQUE_ID"
aws glue get-crawler --name "case-insights-partition-crawler-$UNIQUE_ID" \
  --query 'Crawler.{State:State,LastCrawl:LastCrawl.Status}'
```

1. Verify stacks are healthy and StackSet instances show `CURRENT` for every
   eligible targeted account, not just that the StackSet exists.
2. After invoking lookup, check the returned invocation metadata for a
   function error. In the dashboard and Step Functions console, wait for a
   successful case execution and inspect that DLQs are empty and alarms
   are not in `ALARM`. Privately validate schema, summary and categories in
   a processed record. Run lookup again and confirm already published cases
   do not drive additional Bedrock calls.
3. With analytics enabled, after the crawler reports `READY` and its last
   crawl `SUCCEEDED`, select workgroup `CaseInsights-<uniqueId>` and the
   database from the `AthenaDatabase` output in Athena. Run
   `SELECT RCA_Category, count(*) FROM case_summary GROUP BY 1;`. Compare
   the values with the [taxonomy](prompts.md), including `Unclassified` only
   as the documented fallback. An empty result is not acceptance when an
   eligible case should have reached the table.
4. With MCP enabled, list all eight Kiro tools, test temporal results,
   reject a non-read statement and confirm an unsigned request receives
   `403`. Use only synthetic input for negative tests. See
   [MCP tests](mcp-server-deployment.md#test-the-endpoint).
5. Run `npx cdk diff --all -c env=dev` after a clean dev deployment with
   unchanged code and config. Verify no changes and repeat the deployment.
   Test role rollout on a new member in an approved target and exercise
   scripted DLQ recovery in dev.

## Connect Kiro

With analytics and MCP enabled, use the `McpEndpoint` output as
`MCP_SERVER_URL` (the endpoint URL ends in `/v1/mcp`):

```bash
UNIQUE_ID='<uniqueId>'
aws cloudformation describe-stacks --stack-name "CaseInsightsMcpStack-$UNIQUE_ID" \
  --query "Stacks[0].Outputs[?OutputKey=='McpEndpoint'].OutputValue | [0]" --output text
cp .kiro/settings/mcp.json.example .kiro/settings/mcp.json
```

Set `MCP_SERVER_URL`, `AWS_REGION` and any required credential profile in the
configuration. Replace the example's absolute Python and script paths.
Kiro's wrapper must use credentials for a principal in
`mcpAllowedPrincipals`, with `execute-api:Invoke` on this route. Follow the
[MCP client setup](mcp-server-deployment.md#client-setup) for startup and tests.

## Optional QuickSight

Enable analytics and validate Athena first. In QuickSight, an administrator
grants the required service role access to Athena and the relevant
S3 locations and KMS key. Use workgroup `CaseInsights-<uniqueId>`, catalogue
`AwsDataCatalog`, the `AthenaDatabase` output and table
`case_summary` to create a dataset. Use approved columns only and choose
direct query or SPICE in line with data governance. SPICE copies the data;
configure access, permitted Region and refresh/deletion rules. Share the
dashboard with authorised readers only. QuickSight resources and fees are
not managed by CDK here.

## Updating

```bash
npm run verify
npx cdk diff --all -c env=prod
npx cdk deploy --all -c env=prod --require-approval broadening
```

Changed template contents roll the CDK layer. They do not alter historical
records. Use the [reprocessing runbook](runbook.md#reprocess-historical-cases)
only with approval and an explicit date range.

## Teardown and retained resources

Teardown stops collection and serving. Back up required records and confirm
data retention with the owner before removing anything. Capture stack outputs
and the key ARNs first. Follow the runbook to pause incoming work and let
in-flight executions drain. Resolve the case and alarm key IDs from
`alias/case-insights-<uniqueId>` and `alias/case-insights-alarms-<uniqueId>`
before destroy in case the aliases are removed.

```bash
npx cdk destroy --all -c env=prod
```

If termination protection blocks deletion, turn it off only on the approved
stack, then rerun destroy:

```bash
aws cloudformation update-termination-protection --no-enable-termination-protection \
  --stack-name '<approved-stack-name>' --region "$REGION"
```

If a StackSet cannot be removed while instances exist, inspect failures in
the StackSet operations log. With approval, remove the instances for the
original target and Region, verify `SUCCEEDED`, then retry destroy:

```bash
aws cloudformation delete-stack-instances --call-as SELF \
  --stack-set-name "CaseInsights-MemberRole-$UNIQUE_ID" \
  --deployment-targets 'OrganizationalUnitIds=<root-or-ou-id>' \
  --regions "$REGION" --no-retain-stacks
aws cloudformation list-stack-set-operations --call-as SELF \
  --stack-set-name "CaseInsights-MemberRole-$UNIQUE_ID"
```

For multiple targets, pass the comma-separated original OU/root IDs. If
required, disable auto-deployment for this StackSet first; do not change
global trusted access. A failed change to a service-managed StackSet may need
management-account intervention.

Prod retains case data and its customer-managed key; deleting the stack does
not delete S3 object versions. For each approved bucket, use **S3 → bucket →
Empty**, which removes current and older versions and delete markers, then
verify emptiness and delete the bucket. `aws s3 rm --recursive` alone does
not empty a versioned bucket. Check lifecycle and retention holds, manual
exports and all other deployments before deleting the key. In KMS, inspect
remaining use and pending recovery needs, then schedule deletion with an
approved waiting period (7–30 days), for example:

```bash
aws kms schedule-key-deletion --key-id '<retained-key-id-or-arn>' \
  --pending-window-in-days 30 --region "$REGION"
```

Scheduling key deletion can immediately affect decrypt operations. Do not
delete a key used by retained data or backups. See [resources](resources.md)
for other retained resources; do not delete shared CDK bootstrap resources.

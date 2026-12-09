# Troubleshooting

Start from the affected deployment's stack outputs, Region and dashboard.
See [runbook](runbook.md) before redriving queues or changing deployed state.

| Symptom | Likely cause | Fix or next check |
| --- | --- | --- |
| CDK context/config error | Wrong `-c env`, literal placeholder, invalid identifier or optional feature combination | Edit the selected JSON and run the [local verification](installation.md#3-verify-locally). |
| Bundling reports Python/wheels error | Missing Python 3.12 or a lock/index issue | Create the documented virtual environment, check the executable and wheel access, or set `CASE_INSIGHTS_PYTHON`. Do not install Docker to fix a local bundler error. |
| Bootstrap or deploy `AccessDenied` | Wrong role/account, old bootstrap or execution-policy gap | Check AWS identity and Region; review [deployment role delegation](permissions.md#deployment-principals) and resource events. |
| StackSet instance not `CURRENT` | Trusted access not active, target ID wrong, name collision, policy/quota or operation failure | Check the service-managed operation and account status, fix the cause and allow rollout to finish before collection. |
| `AccessDenied` during member collection | Role missing, principal/trust mismatch, or permission boundary/SCP restriction | Check the role name, member StackSet and caller ARN; repair trust/permissions narrowly. |
| `SubscriptionRequiredException` | Support plan does not permit the API | Check the member's AWS Support eligibility. The application skips the account; do not add retries as a workaround. |
| Case missing | Management/inactive/untargeted member, open case, creation date outside lookback, collection backlog or failed execution | Confirm source status, dates and account reachability. Check stage metrics, processed prefix and DLQs. |
| Athena empty, stale or failing | Missing/stale partitions, crawler fail, wrong database/workgroup, denied key or scan cutoff | Validate a processed object first, refresh and wait for the crawler, inspect `SHOW PARTITIONS`, then query a specific account partition. |
| Bedrock `AccessDenied`, model not found or invalid profile | Missing first-use access, unsupported source Region, profile/destination IAM or applicable SCP restrictions | Check approved model ID, Marketplace entitlement and global profile routing. Follow [AWS prerequisites](installation.md#aws-prerequisites). |
| Invalid model output or frequent `Unclassified` | Evidence too long, prompt contract or model drift | Inspect aggregate quality metrics; reproduce with synthetic fixtures, run [regressions](prompts.md#regression-tests) and review any reprocessing. |
| Bedrock throttle or slow queues | Quota pressure, competing model use or a large first backfill | Compare concurrency, token and latency metrics; reduce bursts or request quota. See [runbook](runbook.md#bedrock-quota-rotation-and-model-changes). |
| MCP `403`, `429`, empty tool list or JSON-RPC failures | Credentials, route, WAF, local wrapper, timeout or workgroup | Follow [MCP troubleshooting](mcp-server-deployment.md#troubleshooting). |
| CSV cannot write or data looks incomplete | Output directory/overwrite policy, permissions, account filter or sensitive fields omitted by default | Check the exporter options and file permissions; never point it at the raw bucket. See [CSV export](csv_export.md). |
| Destroy is blocked or resources still exist | Termination protection, StackSet instances, production retention or shared logging controls | Follow [teardown and retained resources](installation.md#teardown-and-retained-resources). |

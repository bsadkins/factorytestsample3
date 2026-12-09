# Prompts and taxonomies

The templates under [`src/templates/`](../src/templates/) deploy as a
versioned Lambda layer under `/opt/templates`. They process untrusted case
evidence. Review outputs before relying on them for decisions.

| Template | Runtime contract |
| --- | --- |
| `summary-template.txt` | Substitutes `{case_annotation}`. Requests 4–6 sentences, 600–650 characters, with issue context, technical errors, service, resolution and outcome. Returns prose only. The parser checks length, sentence boundaries heuristically and common headers, Markdown and self-audit markers. |
| `rca-template.txt` | Substitutes the summary and the RCA definitions. Expects a JSON object with exactly `RCA_Category` and `RCA_Reason`. |
| `lifecycle-template.txt` | Substitutes the summary and the lifecycle definitions. Expects a JSON object with exactly `Lifecycle_Category` and `Lifecycle_Reason`. |

The category parser extracts the first balanced JSON object, respecting
quoted braces, and rejects duplicate fields, unexpected keys and out-of-list
labels. An invalid response gets one corrective prompt. If classification
still fails, its category is `Unclassified`, which is a fallback and not a
model choice. An invalid summary after correction is a case failure, not a
shortened, padded or fabricated summary.

[The Python taxonomy](../src/lambda/common/taxonomy.py) is the single
maintained source for prompts and validators. The taxonomy tables below are
generated from that source; do not hand-edit the definitions.

<!-- taxonomy:start -->
## RCA categories

| Category | Definition |
| --- | --- |
| Customer Question | A request for guidance or clarification, not a defect. |
| Limit reached | An explicit resource count, size or service quota was reached. |
| Development Issue | A defect or configuration mistake in customer application code. |
| Customer Release | A customer deployment, change or rollback caused the issue. |
| Lack Monitoring | Missing or ineffective monitoring delayed detection or diagnosis. |
| Customer Dependency | A customer-controlled or third-party dependency failed. |
| Throttling | Requests were limited by an API or runtime rate limit. |
| Feature Request | The customer requested behaviour explicitly not offered by the service. |
| Exceeding Capability | The design or workload exceeded a supported operating capability. |
| Security Issue | Authentication, authorisation, exposure or another security issue was primary. |
| Transient Issues | Temporary symptoms recovered without a confirmed persistent cause. |
| ICE Error | AWS could not allocate requested resources due to insufficient capacity. |
| Service Event | An AWS service event affected multiple resources or customers. |
| AWS Release | An AWS-managed change or release caused the issue. |
| AWS Single Component Failure | An isolated AWS-managed component failed. |
| Upgrade Management | An upgrade, migration or version compatibility issue was primary. |

## Lifecycle categories

| Category | Definition |
| --- | --- |
| Anomaly Detection | Identify unexpected deviations from learned baselines. |
| Alarming | Alert responders with actionable thresholds and escalation. |
| AB Testing | Compare variants safely with controlled experiments. |
| Architecture | Design service boundaries and components to meet reliability goals. |
| Backup/DR | Back up data and test recovery and disaster recovery procedures. |
| CICD | Automate reliable integration, deployment, validation and rollback. |
| Code Review | Review changes before release to catch defects and unsafe assumptions. |
| Dependency Mapping | Identify and understand upstream and downstream dependencies. |
| Event Management | Coordinate operational events, incidents and planned changes. |
| Load Testing | Validate behaviour under expected and peak workloads. |
| Logging | Capture searchable records that help explain behaviour and failures. |
| Monitoring | Observe service health and workload behaviour continuously. |
| Performance Benchmarking | Measure baselines and detect performance regressions. |
| Resilience | Build workload tolerance for disruptions and component failures. |
| Run Books | Provide tested instructions for routine operations and incident recovery. |
| Training | Build the practical skills teams need to operate services effectively. |
| Fault Injection and GameDay | Exercise failure scenarios in a controlled environment. |
| Ops Reviews | Review operating performance and follow up on systemic issues. |
| Tracing | Track requests across service boundaries to diagnose latency or failures. |
| Risk Evaluation | Assess likelihood and impact to prioritise preventive actions. |
<!-- taxonomy:end -->

## Change a prompt safely

1. Edit category names and definitions in `taxonomy.py`, not in the
   templates. Check category names against existing tests and clients.
   Preserve placeholders when editing a template. Keep case data separate
   from instructions and do not add privileged tool calls to the prompt.
2. Regenerate both tables with
   `python3.12 src/lambda/common/taxonomy.py --markdown`, replacing only
   the content between the taxonomy markers.
3. Run local verification and [regression tests](#regression-tests) before
   approving the change. Check changes to fallback rates and category
   distributions with synthetic evidence.
4. Deploy the changed layer with CDK. `Prompt_Version` identifies the analysis
   configuration: template contents, definitions, model and token cap, the
   system instruction and correction text. Existing published results keep
   their recorded version and are not reprocessed automatically.
5. For selected historical cases, use the
   [opt-in reprocessing procedure](runbook.md#reprocess-historical-cases).
   Record expected cost and classification changes. Compare results across
   prompt versions before making governance conclusions.

## Regression tests

Run local checks first. To call the real model with synthetic fixtures,
use an authorised profile and Region, sufficient quota and first-use
entitlement. This is billable and does not run in default CI:

```bash
source .venv/bin/activate
export AWS_PROFILE='<approved-model-test-profile>'
export AWS_DEFAULT_REGION='<supported-source-region>'
RUN_BEDROCK_REGRESSION=1 python -m pytest test/prompts
```

The live tests default to Haiku. To check Sonnet, export `BEDROCK_MODEL_ID`
with its exact [approved profile ID](configuration.md).

The regression tests check the summary bounds and prose format and whether
each classifier returns one valid category. They do not establish accuracy
against the organisation's case history. Never paste live Support tickets
into the fixtures.

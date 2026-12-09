# Development

Use Node.js 20.19 or newer, Python 3.12 with `venv` and `pip`, and the
repository-pinned CDK v2 CLI (`npx cdk`). Neither Docker nor Finch is required.
Use synthetic fixtures only. A real Support case, account list or conversation
is not a test fixture.

```bash
npm ci
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
npm run verify
```

`npm run synth:validate`, `npx cdk diff` and `npx cdk deploy` use the same local
Lambda asset bundler. It resolves pinned, hashed Linux x86_64 CPython 3.12
binary wheels; it does not use wheels built for the local host. The host must
have a working Python 3.12 and access to the configured Python package index
or a matching wheel cache. Set `CASE_INSIGHTS_PYTHON` to an absolute Python
3.12 executable path if it is not discoverable by default.

| Path | Purpose |
| --- | --- |
| `bin/case-insights.ts` | CDK app entry point |
| `lib/stacks/`, `lib/constructs/` | Stacks and reusable infrastructure |
| `config/` | Typed deployment settings and examples |
| `src/lambda/`, `src/lambda/common/` | Python entry points and shared runtime |
| `src/templates/` | Deployed prompt artefacts |
| `scripts/` | AWS MCP client, CSV and operator commands |
| `test/cdk/`, `test/lambda/`, `test/prompts/` | IaC assertions and snapshots, unit tests and prompt regression |

## Quality gates

```bash
npm run lint
npm run typecheck
npm run lint:python
npm run typecheck:python
npm run test:python
npm run test:cdk
npm run synth:validate
```

The PR workflow runs `npm run verify`, including ESLint, TypeScript,
Ruff, mypy, Python unit tests, CDK assertions/snapshots and a CDK synth with
`AwsSolutionsChecks`. See [prompt regressions](prompts.md#regression-tests)
for the separate, billable model test.

When changing IaC, inspect the assertion failures and synthesised resource
properties before updating snapshots. Fix cdk-nag findings at the resource
first. If the service contract requires an exception, narrow it to the
resource and finding, document why it is necessary, and add an assertion or
other verification of the compensating control.

## Adding a stage or MCP tool

- **Lambda:** add a typed handler, narrow IAM grants, integrate structured
  logs, EMF and tracing, and add tests for expected errors and synthetic
  malformed input. For queue consumers also exercise repeated messages and
  mixed success/failure batches. Keep the consumer visibility timeout at
  least six times its handler timeout.
- **MCP tool:** register its schema and handler together, validate arguments
  before dispatch, keep queries bounded and read-only, and test the JSON-RPC
  result and error path. Check IAM and update the tool reference.
- **Prompt:** edit definitions at the single source, test model output and
  document changes to classification or reprocessing criteria.

For local diagram updates, install the Mermaid CLI in a temporary directory
or run it with `npx`. Chrome must be available to Puppeteer.

```bash
npx --yes --package @mermaid-js/mermaid-cli@11.12.0 mmdc \
  -i docs/diagrams/architecture.mmd -o docs/diagrams/architecture.png \
  -b white -w 1600 -s 2
```

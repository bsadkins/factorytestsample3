# Configuration reference

CDK reads `config/dev.json` or `config/prod.json` based on `-c env=dev`
or `-c env=prod`. See the [JSON schema](../config/schema.json) and
[typed validator](../lib/config.ts). Defaults apply to omitted fields,
not explicitly empty values. Changing identifiers can replace resources;
review `cdk diff` before deploying.

| Field | Type and default | Allowed values and effect |
| --- | --- | --- |
| `uniqueId` | String, required | 1–11 lowercase letters, digits or hyphens, starting with a letter and not ending in a hyphen. Deployment namespace. Keep stable through updates. |
| `orgId` | String, required | `o-` plus 10–32 lowercase letters or digits. Member trust and MCP organisation boundary. |
| `managementAccountId` | String, required | 12 digits. Target account and discovery exclusion. |
| `region` | String, `us-east-1` | Commercial AWS Region matching the schema. Must also offer the deployed services and inference profile. |
| `environment` | Enum, required | `dev` or `prod`; must match file name. Controls retention and deletion protection. |
| `enableAnalytics` | Boolean, `false` | Creates Glue, Athena and result storage. |
| `enableMcp` | Boolean, `false` | Creates MCP. Requires analytics and at least one allowed principal. |
| `memberRoleTargets` | String array, required | One AWS Organisations root ID (`r-…`) or one or more distinct OU IDs (`ou-…`), not both. Selects StackSet deployment targets. |
| `bedrockModelId` | Enum, Haiku profile below | Only the two exact profile IDs below. |
| `bedrockMaxTokens` | Integer, `1000` | 256–64,000; sets maximum model output tokens. The selected model may impose a separate lower limit. This is not a case input limit. |
| `bedrockMaxConcurrency` | Integer, `5` | 3–250 for the analysis functions; the app divides the cap between the three functions. MCP has a separate concurrency allocation. |
| `lookbackMonths` | Integer, `12` | 1–12 trailing months of case creation time. Open cases are excluded. |
| `rawRetentionDays` | Integer, `30` | 17–365 days, greater than `cleanupMinAgeDays`. S3 lifecycle for sensitive raw artefacts. |
| `logRetentionDays` | Integer, `90` | CloudWatch-supported discrete values: `1, 3, 5, 7, 14, 30, 60, 90, 120, 150, 180, 365, 400, 545, 731, 1096, 1827, 2192, 2557, 2922, 3288, 3653`. |
| `alarmEmail` | Email string, absent | Required in prod. Creates an SNS email subscription requiring confirmation. |
| `mcpAllowedPrincipals` | String array, `[]` | Distinct exact commercial IAM user or role ARNs; not assumed-role session ARNs or wildcards. Required when MCP is enabled. |
| `mcpCorsAllowedOrigins` | String array, `[]` | Distinct exact HTTPS origins, optionally with a port. Empty disables browser CORS. Not an authentication mechanism. |
| `athenaBytesScannedCutoff` | Integer, `1073741824` | 10 MiB–1 TiB per query; enforced workgroup cutoff in bytes. |
| `cleanupMinAgeDays` | Integer, `16` | 16–364 days. Minimum age for incomplete raw case cleanup. Keep above message redrive windows. |
| `maxReceiveCount` | Integer, `5` | 2–100. Number of receives allowed before native source-queue redrive. |
| `schedules` | Object, `{}` before defaults | Daily scheduling overrides. Omit the object or individual keys to use the times below. |
| `schedules.accountLookup` | String, `cron(0 0 * * ? *)` | Full daily UTC cron expression, here midnight. |
| `schedules.cleanup` | String, `cron(0 6 * * ? *)` | Full daily UTC cron expression, here 06:00. |
| `schedules.crawler` | String, `cron(0 9 * * ? *)` | Full daily UTC cron expression, here 09:00; only used for analytics. |

The two accepted model IDs are:

```text
global.anthropic.claude-haiku-4-5-20251001-v1:0
global.anthropic.claude-sonnet-4-5-20250929-v1:0
```

## Examples

Use the [full example](../config/example.json) to start. These IDs are
illustrative and must be replaced before deployment.

Minimal dev, with analytics and MCP disabled by default
([checked-in example](../config/dev.json)):

```json
{
  "uniqueId": "dev",
  "environment": "dev",
  "orgId": "o-example0000",
  "managementAccountId": "111122223333",
  "memberRoleTargets": ["r-demo"]
}
```

Prod with Athena and alarm email ([checked-in example](../config/prod.json)):

```json
{
  "uniqueId": "prod",
  "environment": "prod",
  "orgId": "o-example0000",
  "managementAccountId": "111122223333",
  "memberRoleTargets": ["r-demo"],
  "enableAnalytics": true,
  "alarmEmail": "case-insights@example.com"
}
```

## Validation

Unknown fields, malformed IDs or schedules, unapproved models, an environment
that does not match the filename, and cross-field constraint violations
fail before CDK emits a deployable template. `npx cdk synth --all -c env=dev`
can check your edited file. Schema validation does not prove the account or
OUs exist, the email is monitored, or AWS permits deployment.

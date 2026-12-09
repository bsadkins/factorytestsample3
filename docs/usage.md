# Daily use

At 00:00 UTC by default, discovery publishes a new manifest. Retrieval,
annotation and analysis then work through their queues. The schedule
does not guarantee all cases finish before a particular time. At 06:00 UTC
cleanup checks eligible raw data. With analytics enabled, at 09:00 UTC
the crawler refreshes partitions. All times are configurable.

For a manual run, target the configured Region and environment:

```bash
UNIQUE_ID='<uniqueId>'
REGION='<deployment-region>'
aws lambda invoke --function-name "Lambda-AccountLookup-$UNIQUE_ID" \
  --region "$REGION" --cli-binary-format raw-in-base64-out --payload '{}' /dev/stdout
```

Do not repeatedly invoke lookup to compensate for missing permissions.
Check stack instance rollout and account skips before retrying. The daily
discovery heartbeat indicates manifest publication, not downstream success.
See [monitoring](monitoring.md) for what each widget can verify.

## Analyse results

| Interface | Use it for | Access and freshness |
| --- | --- | --- |
| [Athena](athena.md) | Verify distributions with SQL or run scheduled reports | Catalogue and workgroup access; new case partitions need the crawler |
| [QuickSight](installation.md#optional-quicksight) | Governed dashboards | Manual dataset and permissions; SPICE introduces a separate refresh |
| [CSV](csv_export.md) | Excel or Power BI without Athena | Reads published objects directly; treat local exports as sensitive |
| [Kiro or Claude Desktop](mcp-server-deployment.md) | Ask bounded, natural-language questions over tools | IAM-authorised local client and enabled MCP; queries depend on Athena freshness |

Start an operations review by comparing the same time period and account
scope across services. Compare case volume, severity, root cause and
resilience categories. Investigate repeated patterns rather than treating
a single result as a verified RCA. Case counts reflect eligible, reachable,
resolved Support cases, not all incidents or outages.

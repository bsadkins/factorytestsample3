# CSV export

The exporter reads the processed bucket directly. It does not require the
optional Analytics or MCP stacks. Run it with Python 3.12 and the repository
dependencies installed, using an approved short-lived credential:

```bash
source .venv/bin/activate
export AWS_PROFILE='<approved-export-profile>'
export AWS_DEFAULT_REGION='<deployment-region>'
python scripts/generate_csv_insights.py --bucket '<processed-bucket>' \
  --output '<approved-local-directory>/case-insights.csv'
```

Use the processed bucket from the deployed core stack, never the raw bucket.
`--bucket` is the S3 bucket name, not an `s3://` URL; `--output` is the local
CSV path. The output directory must already exist. Other options:

| Option | Effect |
| --- | --- |
| `--account <12-digit-account>` | Export only one account partition. |
| `--include-sensitive` | Include subject, submitter, summary and classification reasons; all five are omitted by default. |
| `--overwrite` | Replace an existing CSV. By default, exports do not overwrite. |
| `--region <region>`, `--profile <profile>` | Override default AWS client settings for this invocation. |

The exporter writes to a private temporary file and publishes the completed
CSV only on success. The role needs prefix-scoped S3 listing and reads plus KMS decrypt
permission; see [query and export access](permissions.md#query-and-export-access).

## Scheduling and importing

For an approved recurring export, schedule the same command after the
collection window with the workstation or job scheduler. Use an assumed
role or workload identity instead of static AWS keys, use a private output
directory, and rotate local exports. This repository does not create a CSV
scheduler.

In Power BI, choose **Get data → Text/CSV**. In Excel, choose **Data →
From Text/CSV**. Set account and case IDs to Text before import. Treat
all case fields as untrusted data. Disable unsafe external links and any
spreadsheet formula interpretation on imported values.

Even the default CSV is sensitive. An expanded export can contain case
subjects, submitter details and summaries. Store
and share it only through approved channels. Client storage, backups,
retention and deletion are outside CDK's controls.

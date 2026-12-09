# Athena and Glue analytics

Set `enableAnalytics` to `true` and deploy. Select catalogue
`AwsDataCatalog`, the `AthenaDatabase` output and workgroup
`CaseInsights-<uniqueId>` before querying `case_summary`. The database is
`case_insights_<uniqueId>` with hyphens replaced by underscores. The workgroup
enforces its results location, key and bytes-scanned limit. See
[permissions](permissions.md#query-and-export-access).

Glue reads one JSON object per file via the OpenX JSON SerDe over the
processed S3 bucket. Its query-facing columns are lowercase strings. The
`account_number` and `case_number` string partitions come from the S3 path.
Case metadata columns include `caseid`, `displayid`, `subject`,
`servicecode`, `categorycode`, `severitycode`, `submittedby`, `timecreated`,
and `case_retrieval_date`. Analysis columns include `case_summary`,
`rca_category`, `rca_reason`, `rca_retrieval_date`, `lifecycle_category`,
`lifecycle_reason`, `lifecycle_retrieval_date`, `model_id`, and
`prompt_version`. See [published schema](architecture.md#storage-and-record-schema)
for original JSON casing.

## Refresh partitions

The crawler runs daily at 09:00 UTC by default. After a first run or a
backfill, start it manually and wait until `LastCrawl.Status` is `SUCCEEDED`:

```bash
UNIQUE_ID='<uniqueId>'
CRAWLER="case-insights-partition-crawler-$UNIQUE_ID"
aws glue start-crawler --name "$CRAWLER"
aws glue get-crawler --name "$CRAWLER" --query 'Crawler.{State:State,Last:LastCrawl.Status}'
```

In Athena run `SHOW PARTITIONS case_summary;` to check the catalogue.
Use partition filters when possible; scanning all JSON to apply a time
filter can still hit the cutoff. Do not add raw paths to this table.

## Example queries

RCA distribution, with an optional account partition filter:

```sql
SELECT rca_category, count(*) AS cases
FROM case_summary
WHERE account_number = '111122223333'
GROUP BY 1 ORDER BY 2 DESC;
```

Lifecycle classification by service:

```sql
SELECT servicecode, lifecycle_category, count(*) AS cases
FROM case_summary
GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 50;
```

Temporal patterns in UTC:

```sql
WITH dates AS (
  SELECT try(from_iso8601_timestamp(timecreated)) AT TIME ZONE 'UTC' AS created
  FROM case_summary
)
SELECT day_of_week(created) AS iso_day_of_week,
       date_trunc('month', created) AS month_utc, count(*) AS cases
FROM dates WHERE created IS NOT NULL
GROUP BY 1, 2 ORDER BY 2, 1;
```

Severity trends:

```sql
SELECT substr(timecreated, 1, 7) AS month, severitycode, count(*) AS cases
FROM case_summary
GROUP BY 1, 2 ORDER BY 1 DESC, 3 DESC;
```

Top accounts by recorded case count:

```sql
SELECT account_number, count(*) AS cases
FROM case_summary
GROUP BY 1 ORDER BY 2 DESC LIMIT 10;
```

#!/usr/bin/env python3
"""Export processed records to a local, spreadsheet-safe CSV."""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any

import boto3
import pandas as pd
from case_insights_operator import iter_records

_COLUMNS = [
    "account_number", "case_number", "caseId", "displayId", "subject", "serviceCode", "categoryCode",
    "severityCode", "submittedBy", "timeCreated", "Case_Retrieval_Date", "Case_Summary", "RCA_Category",
    "RCA_Reason", "RCA_Retrieval_Date", "Lifecycle_Category", "Lifecycle_Reason",
    "Lifecycle_Retrieval_Date", "Model_Id", "Prompt_Version",
]
_SENSITIVE = {"subject", "submittedBy", "Case_Summary", "RCA_Reason", "Lifecycle_Reason"}


def spreadsheet_cell(value: Any) -> Any:
    """Prevent case text being interpreted as a spreadsheet formula."""
    if isinstance(value, str):
        if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
    return value


def export_csv(client: Any, args: argparse.Namespace, output: IO[str]) -> int:
    """Write in bounded pandas chunks, retaining exact headers for an empty export."""
    columns = [col for col in _COLUMNS if args.include_sensitive or col not in _SENSITIVE]
    pd.DataFrame(columns=columns).to_csv(output, index=False)
    count = 0
    chunk: list[dict[str, Any]] = []
    for account, case, record, _ in iter_records(client, args.bucket, args.account):
        values = {**record, "account_number": account, "case_number": case}
        chunk.append({name: spreadsheet_cell(values.get(name)) for name in columns})
        count += 1
        if len(chunk) >= 500:
            pd.DataFrame(chunk, columns=columns).to_csv(output, index=False, header=False)
            chunk.clear()
    if chunk:
        pd.DataFrame(chunk, columns=columns).to_csv(output, index=False, header=False)
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bucket", default=os.getenv("PROCESSED_BUCKET"), help="Processed S3 bucket name")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--account", help="Restrict the export to one 12-digit account.")
    parser.add_argument("--region")
    parser.add_argument("--profile")
    parser.add_argument("--include-sensitive", action="store_true", help="Include subject, submitter and narrative.")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    if not args.bucket or (args.account and not re.fullmatch(r"[0-9]{12}", args.account)):
        parser.error("Provide --bucket or PROCESSED_BUCKET, and a valid account if specified.")
    temporary: Path | None = None
    try:
        session = boto3.session.Session(profile_name=args.profile, region_name=args.region)
        if not args.overwrite and args.output.exists():
            raise FileExistsError("The output already exists.")
        with NamedTemporaryFile("w", encoding="utf-8-sig", newline="", dir=args.output.parent, delete=False) as out:
            temporary = Path(out.name)
            count = export_csv(session.client("s3"), args, out.file)
        if args.overwrite:
            temporary.replace(args.output)
        else:
            os.link(temporary, args.output)
        print(f"Exported {count} case records. Treat the resulting CSV as sensitive.")
        return 0
    except Exception as exc:
        print(f"CSV export failed ({type(exc).__name__}); no partial CSV was published.", file=sys.stderr)
        return 1
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())

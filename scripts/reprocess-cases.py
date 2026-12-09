#!/usr/bin/env python3
"""Opt in to historical analysis without deleting or directly overwriting current results."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from typing import Any
from uuid import uuid4

import boto3
from case_insights_operator import iter_records

_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+=@-]{0,255}\Z")
_ETAG = re.compile(r'"[0-9a-fA-F]{32}(?:-[0-9]+)?"\Z')
_ANNOTATION_QUEUE = re.compile(
    r"https://sqs\.[a-z0-9-]+\.amazonaws\.com/[0-9]{12}/CaseInsights-Annotation-[a-z0-9-]+\Z"
)


def reprocess(s3: Any, sqs: Any, args: argparse.Namespace) -> int:
    """Select by the UTC date of timeCreated and enqueue an ETag-bound generation."""
    count = 0
    generation = uuid4().hex
    for account, case, record, etag in iter_records(s3, args.bucket):
        created = datetime.fromisoformat(record["timeCreated"])
        if created.tzinfo is None:
            raise ValueError("Case creation timestamp has no timezone.")
        if not args.from_date <= created.astimezone(timezone.utc).date() <= args.to_date:
            continue
        case_id = record.get("caseId")
        if not isinstance(case_id, str) or not _CASE_ID.fullmatch(case_id) or not _ETAG.fullmatch(etag):
            raise ValueError("Processed record is missing a valid reference.")
        if args.execute:
            sqs.send_message(QueueUrl=args.annotation_queue_url, MessageBody=json.dumps({
                "accountId": account, "displayId": case, "caseId": case_id, "generation": generation,
                "attempt": 0, "replaceETag": etag,
            }))
        count += 1
        if count >= args.max_cases:
            break
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from", dest="from_date", type=date.fromisoformat, required=True)
    parser.add_argument("--to", dest="to_date", type=date.fromisoformat, required=True)
    parser.add_argument("--bucket", default=os.getenv("PROCESSED_BUCKET"))
    parser.add_argument("--annotation-queue-url", default=os.getenv("ANNOTATION_QUEUE_URL"))
    parser.add_argument("--max-cases", type=int, default=100)
    parser.add_argument("--execute", action="store_true", help="Send messages. The default only previews the selection.")
    parser.add_argument("--region")
    parser.add_argument("--profile")
    args = parser.parse_args()
    if args.to_date < args.from_date or not 1 <= args.max_cases <= 10000:
        parser.error("Check the date order and set --max-cases between 1 and 10000.")
    if not args.bucket:
        parser.error("Provide --bucket or PROCESSED_BUCKET.")
    if args.execute and (not args.annotation_queue_url or not _ANNOTATION_QUEUE.fullmatch(args.annotation_queue_url)):
        parser.error("Provide the Case Insights annotation queue URL to execute.")
    try:
        session = boto3.session.Session(profile_name=args.profile, region_name=args.region)
        count = reprocess(session.client("s3"), session.client("sqs") if args.execute else None, args)
    except Exception as exc:
        print(f"Historical selection failed ({type(exc).__name__}); some messages may have been sent.", file=sys.stderr)
        return 1
    print(f"{'Queued' if args.execute else 'Selected'} {count} cases (limit {args.max_cases}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

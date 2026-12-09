#!/usr/bin/env python3
"""Resubmit workflow DLQ references as a fresh execution attempt."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from typing import Any

import boto3

_QUEUE = re.compile(
    r"https://sqs\.([a-z0-9-]+)\.amazonaws\.com/([0-9]{12})/"
    r"CaseInsights-(WorkflowDlq|Summary)-([a-z0-9-]+)\Z"
)
_FIELDS = {"accountId", "displayId", "caseId", "generation", "attempt"}
_PATTERNS = {
    "accountId": re.compile(r"[0-9]{12}\Z"),
    "displayId": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z"),
    "caseId": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+=@-]{0,255}\Z"),
    "generation": re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}\Z"),
    "replaceETag": re.compile(r'"[0-9a-fA-F]{32}(?:-[0-9]+)?"\Z'),
}


def next_attempt(message: str) -> tuple[dict[str, Any], str]:
    """Validate the content-free envelope and derive its exact raw S3 prefix."""
    ref = json.loads(message)
    if not isinstance(ref, dict) or set(ref) not in (_FIELDS, _FIELDS | {"replaceETag"}):
        raise ValueError("Invalid workflow DLQ envelope.")
    for field, regex in _PATTERNS.items():
        if field == "replaceETag" and field not in ref:
            continue
        if not isinstance(ref[field], str) or not regex.fullmatch(ref[field]):
            raise ValueError("Invalid workflow DLQ identifier.")
    if type(ref["attempt"]) is not int or not 0 <= ref["attempt"] < 1_000_000:
        raise ValueError("Invalid workflow attempt.")
    ref["attempt"] += 1
    prefix = f"account_number={ref['accountId']}/case_number={ref['displayId']}/"
    if ref["generation"] == "initial":
        if "replaceETag" in ref:
            raise ValueError("Initial analysis cannot replace an ETag.")
    else:
        if "replaceETag" not in ref:
            raise ValueError("Historical analysis needs an ETag.")
        prefix = f"_analysis/{hashlib.sha256(prefix.encode()).hexdigest()}/{ref['generation']}/"
    return ref, prefix


def recover(sqs: Any, s3: Any, args: argparse.Namespace) -> int:
    """Check raw artifacts, then send before deleting. Duplicate sends are ledger-safe."""
    count = 0
    while count < args.max_messages:
        messages = sqs.receive_message(
            QueueUrl=args.failure_queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=3,
            VisibilityTimeout=60,
        ).get("Messages", [])
        if not messages:
            break
        message = messages[0]
        ref, prefix = next_attempt(message["Body"])
        for name in ("data.json", "annotation.json"):
            s3.head_object(Bucket=args.raw_bucket, Key=prefix + name)
        sqs.send_message(QueueUrl=args.summary_queue_url, MessageBody=json.dumps(ref))
        sqs.delete_message(QueueUrl=args.failure_queue_url, ReceiptHandle=message["ReceiptHandle"])
        count += 1
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--failure-queue-url", default=os.getenv("FAILURE_QUEUE_URL"))
    parser.add_argument("--summary-queue-url", default=os.getenv("SUMMARY_QUEUE_URL"))
    parser.add_argument("--raw-bucket", default=os.getenv("RAW_BUCKET"))
    parser.add_argument("--max-messages", type=int, default=10)
    parser.add_argument("--profile")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    source = _QUEUE.fullmatch(args.failure_queue_url or "")
    dest = _QUEUE.fullmatch(args.summary_queue_url or "")
    if not source or not dest or source[3] != "WorkflowDlq" or dest[3] != "Summary" or any(
        source[index] != dest[index] for index in (1, 2, 4)
    ):
        parser.error("Use the WorkflowDlq and Summary queue URLs from the same deployment.")
    if not 1 <= args.max_messages <= 1000 or (args.execute and not args.raw_bucket):
        parser.error("Set --max-messages between 1 and 1000 and provide --raw-bucket to execute.")
    try:
        session = boto3.session.Session(profile_name=args.profile, region_name=source[1])
        sqs = session.client("sqs")
        if not args.execute:
            visible = sqs.get_queue_attributes(
                QueueUrl=args.failure_queue_url, AttributeNames=["ApproximateNumberOfMessages"],
            )["Attributes"]["ApproximateNumberOfMessages"]
            print(f"Dry run: approximately {visible} visible messages. Add --execute to recover.")
            return 0
        count = recover(sqs, session.client("s3"), args)
    except Exception as exc:
        print(
            f"Workflow recovery stopped ({type(exc).__name__}). A failed message remains queued. "
            "Check raw artifacts and permissions before retrying.",
            file=sys.stderr,
        )
        return 1
    print(f"Resubmitted {count} workflow references.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

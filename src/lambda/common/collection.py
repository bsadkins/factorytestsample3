"""Organisation discovery, account dispatch and cross-account case collection."""

import os
import time
from calendar import monthrange
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

from common.ledger import CaseLedger
from common.runtime import (
    Json,
    PipelineError,
    canonical_json,
    consume_sqs,
    error_code,
    instrument,
    logger,
    metric,
    require_env,
    send_message,
)
from common.storage import (
    METADATA_FIELDS,
    CaseRef,
    account_id,
    assume_role,
    get_existing_cases_batch,
    head_object,
    read_json,
    write_json,
)

if TYPE_CHECKING:
    from mypy_boto3_sqs.type_defs import SendMessageBatchRequestEntryTypeDef

SKIPPABLE_ACCOUNT_ERRORS = {"AccessDenied", "AccessDeniedException", "SubscriptionRequiredException"}


def now_iso() -> str:
    """Return an Athena-compatible UTC timestamp with explicit precision."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def months_before(now: datetime, months: int) -> datetime:
    """Subtract calendar months, clamping dates such as 31 March to February."""
    if months < 1:
        raise PipelineError("Invalid lookback period")
    year, month_index = divmod(now.year * 12 + now.month - 1 - months, 12)
    month = month_index + 1
    return now.replace(year=year, month=month, day=min(now.day, monthrange(year, month)[1]))


@instrument("AccountLookup")
def discover_accounts(event: Json, context: Any) -> Json:
    """Publish a versioned manifest of active member accounts only."""
    organizations = boto3.client("organizations")
    management = require_env("MANAGEMENT_ACCOUNT_ID")
    accounts = []
    skipped = 0
    for page in organizations.get_paginator("list_accounts").paginate():
        for account in page.get("Accounts", ()):
            if account.get("State", account.get("Status")) != "ACTIVE" or account["Id"] == management:
                skipped += 1
                continue
            accounts.append({"accountId": account_id(account["Id"]), "accountName": account["Name"]})
    write_json(
        boto3.client("s3"),
        require_env("ACCOUNT_LIST_BUCKET"),
        os.getenv("ACCOUNT_LIST_KEY", "accounts.json"),
        {"runId": uuid4().hex, "createdAt": now_iso(), "accounts": accounts},
    )
    metric("AccountsDiscovered", len(accounts))
    metric("AccountsSkipped", skipped)
    metric("DiscoveryCompleted")
    return {"accounts": len(accounts), "skipped": skipped}


@instrument("AccountReader")
def dispatch_accounts(event: Json, context: Any) -> Json:
    """Fan out the exact manifest version from the S3 notification in batches of ten."""
    s3, sqs = boto3.client("s3"), boto3.client("sqs")
    bucket = require_env("ACCOUNT_LIST_BUCKET")
    key = os.getenv("ACCOUNT_LIST_KEY", "accounts.json")
    queue = require_env("ACTIVE_ACCOUNTS_QUEUE_URL")
    total = 0
    for record in event.get("Records", ()):
        source = record["s3"]
        data = source["object"]
        if source["bucket"]["name"] != bucket or unquote_plus(data["key"]) != key:
            continue
        version = {"VersionId": data["versionId"]} if data.get("versionId") else {}
        manifest = read_json(s3, bucket, key, **version)
        run_id = manifest["runId"]
        accounts = manifest["accounts"]
        for offset in range(0, len(accounts), 10):
            entries: list[SendMessageBatchRequestEntryTypeDef] = [
                {
                    "Id": str(index),
                    "MessageBody": canonical_json(
                        {
                            "runId": run_id,
                            "accountId": account_id(account["accountId"]),
                            "accountName": account["accountName"],
                        }
                    ),
                }
                for index, account in enumerate(accounts[offset:offset + 10])
            ]
            response = sqs.send_message_batch(QueueUrl=queue, Entries=entries)
            if response.get("Failed"):
                raise PipelineError("Account dispatch was only partially accepted")
            total += len(entries)
    return {"dispatched": total}


def _case_ref(account: str, case: Json) -> CaseRef:
    return CaseRef.from_message(
        {
            "accountId": account,
            "displayId": case["displayId"],
            "caseId": case["caseId"],
            "generation": "initial",
            "attempt": 0,
        }
    )


def _metadata(case: Json, *, retrieved: str) -> Json:
    return {**{field: case.get(field) for field in METADATA_FIELDS}, "Case_Retrieval_Date": retrieved}


def _retrieve(message: Json) -> None:
    account = account_id(message.get("accountId"))
    s3, sqs = boto3.client("s3"), boto3.client("sqs")
    processed, raw = require_env("PROCESSED_BUCKET"), require_env("RAW_BUCKET")
    queue = require_env("ANNOTATION_QUEUE_URL")
    ledger = CaseLedger()
    after = months_before(datetime.now(UTC), int(os.getenv("LOOKBACK_MONTHS", "12")))
    try:
        support = assume_role(account)
        existing = get_existing_cases_batch(s3, processed, account)
        seen: set[str] = set()
        tokens: set[str] = set()
        request: Json = {
            "afterTime": after.isoformat(),
            "includeResolvedCases": True,
            "includeCommunications": False,
            "maxResults": 100,
        }
        while True:
            page = support.describe_cases(**request)
            for case in page.get("cases", ()):
                if case["status"] != "resolved":
                    continue
                ref = _case_ref(account, case)
                if ref.processed_key in existing or ref.processed_key in seen:
                    continue
                seen.add(ref.processed_key)
                entry = ledger.get(ref)
                restore = False
                if entry is not None:
                    if entry["state"] == "failed":
                        restore = head_object(s3, raw, ref.data_key) is None or (
                            head_object(s3, raw, ref.annotation_key) is None
                        )
                    elif entry["state"] == "cleaning" and (
                        time.time() - int(entry["updated"]) >= 1800
                    ):
                        restore = head_object(s3, raw, ref.data_key) is None and (
                            head_object(s3, raw, ref.annotation_key) is None
                        )
                current = ledger.prepare_collection(ref, restore=restore)
                if current is None:
                    continue
                write_json(
                    s3, raw, current.data_key, _metadata(case, retrieved=now_iso()),
                    IfNoneMatch="*",
                )
                send_message(sqs, queue, current.message())
                metric("CasesRetrieved")
            next_token = page.get("nextToken")
            if not next_token:
                break
            if next_token in tokens:
                raise PipelineError("Support case pagination did not advance")
            tokens.add(next_token)
            request["nextToken"] = next_token
    except ClientError as exc:
        if error_code(exc) not in SKIPPABLE_ACCOUNT_ERRORS or (
            exc.operation_name not in {"DescribeCases", "AssumeRole"}
        ):
            raise
        logger.info("member_account_skipped", extra={"reason": error_code(exc)})
        metric("AccountsSkipped")


def _account_message_key(message: Json) -> list[str]:
    run_id = message.get("runId")
    if not isinstance(run_id, str) or len(run_id) != 32 or not run_id.isascii() or not run_id.isalnum():
        raise PipelineError("Invalid discovery run ID")
    return [run_id, account_id(message.get("accountId"))]


@instrument("CaseRetrieval")
def retrieve_cases(event: Json, context: Any) -> Json:
    """Collect resolved cases with per-account, per-run SQS deduplication."""
    return consume_sqs(event, context, _retrieve, scope="retrieval", dedupe_key=_account_message_key)


def publication_status(s3: Any, bucket: str, ref: CaseRef) -> str:
    """Distinguish a completed generation, eligible collection and stale reprocess request."""
    current = head_object(s3, bucket, ref.processed_key)
    if ref.replace_etag is None:
        return "published" if current is not None else "eligible"
    if current is None:
        return "stale"
    if current.get("Metadata", {}).get("generation") == ref.generation:
        return "published"
    return "eligible" if current["ETag"] == ref.replace_etag else "stale"


def _annotate(message: Json) -> None:
    ref = CaseRef.from_message(message)
    s3 = boto3.client("s3")
    raw, processed = require_env("RAW_BUCKET"), require_env("PROCESSED_BUCKET")
    status = publication_status(s3, processed, ref)
    if status == "published":
        return
    if status == "stale":
        raise PipelineError("Processed case changed since reprocess request")
    if not CaseLedger().prepare_annotation(ref):
        return
    if ref.replace_etag is not None and head_object(s3, raw, ref.data_key) is None:
        old = read_json(s3, processed, ref.processed_key, IfMatch=ref.replace_etag)
        if old.get("caseId") != ref.case_id or old.get("displayId") != ref.display:
            raise PipelineError("Reprocess reference does not match processed case")
        write_json(
            s3, raw, ref.data_key, {field: old.get(field) for field in METADATA_FIELDS},
            IfNoneMatch="*",
        )
    data = read_json(s3, raw, ref.data_key)
    if data.get("caseId") != ref.case_id or data.get("displayId") != ref.display:
        raise PipelineError("Annotation reference does not match raw case")
    if head_object(s3, raw, ref.annotation_key) is None:
        support = assume_role(ref.account)
        request: Json = {"caseId": ref.case_id, "maxResults": 100}
        communications: list[Json] = []
        tokens: set[str] = set()
        while True:
            page = support.describe_communications(**request)
            communications.extend(page.get("communications", ()))
            token = page.get("nextToken")
            if not token:
                break
            if token in tokens:
                raise PipelineError("Support communications pagination did not advance")
            tokens.add(token)
            request["nextToken"] = token
        write_json(
            s3, raw, ref.annotation_key,
            {"caseId": ref.case_id, "communications": communications, "retrievedAt": now_iso()},
            IfNoneMatch="*",
        )
    send_message(boto3.client("sqs"), require_env("SUMMARY_QUEUE_URL"), ref.message())


@instrument("CaseAnnotation")
def annotate_cases(event: Json, context: Any) -> Json:
    """Store full case communications then enqueue just the reference."""
    return consume_sqs(
        event, context, _annotate, scope="annotation", dedupe_key=_case_message_key
    )


def _case_message_key(message: Json) -> Json:
    return CaseRef.from_message(message).message()


def _start(message: Json) -> None:
    ref = CaseRef.from_message(message)
    s3 = boto3.client("s3")
    status = publication_status(s3, require_env("PROCESSED_BUCKET"), ref)
    if status == "published":
        return
    if status == "stale":
        raise PipelineError("Processed case changed since reprocess request")
    ledger = CaseLedger()
    if not ledger.prepare_execution(ref):
        return
    try:
        boto3.client("stepfunctions").start_execution(
            stateMachineArn=require_env("STATE_MACHINE_ARN"),
            name=ref.execution_name,
            input=canonical_json(ref.message()),
        )
    except ClientError as exc:
        if error_code(exc) != "ExecutionAlreadyExists":
            raise
        # A Standard execution with the same input and name was accepted earlier.
    ledger.finish(ref, "running")


@instrument("StartStepFunction")
def start_cases(event: Json, context: Any) -> Json:
    """Start one Standard execution per generation and attempt."""
    return consume_sqs(event, context, _start, scope="start", dedupe_key=_case_message_key)

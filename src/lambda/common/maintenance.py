"""Conservative age-fenced removal of incomplete collection folders."""

import os
import re
import time
from itertools import groupby
from typing import Any

import boto3

from common.ledger import CaseLedger
from common.runtime import Json, PipelineError, instrument, logger, metric, require_env
from common.storage import CaseRef, head_object, list_objects

_PARTITION = re.compile(
    r"account_number=(\d{12})/case_number=([A-Za-z0-9][A-Za-z0-9_.-]{0,127})/",
    re.ASCII,
)


def _cleanup_partition(
    s3: Any, ledger: CaseLedger, raw: str, processed: str,
    partition: str, objects: list[Json], now: float, cutoff: float,
) -> bool:
    match = _PARTITION.fullmatch(partition)
    if not match or not objects or any(obj["LastModified"].timestamp() >= cutoff for obj in objects):
        return False
    candidate = CaseRef(match[1], match[2], "orphan")
    if head_object(s3, processed, candidate.processed_key) is not None:
        return False
    item = ledger.get(candidate)
    if item:
        if item["state"] == "cleaning":
            # A previous cleanup crashed. A 30-minute fence exceeds a Lambda invocation.
            cutoff = now - 1800
        elif item["state"] not in {"collecting", "failed", "cleaned"}:
            return False
        if item["updated"] >= cutoff:
            return False
        candidate = ledger.reference(item)
        if candidate.generation != "initial":
            return False
    if not ledger.change(candidate, "cleaning", item):
        return False
    owner = ledger.get(candidate)
    if owner is None or owner["state"] != "cleaning":
        raise PipelineError("Raw cleanup lost its lease")
    result = s3.delete_objects(
        Bucket=raw,
        Delete={"Objects": [{"Key": obj["Key"]} for obj in objects], "Quiet": True},
    )
    if result.get("Errors"):
        raise PipelineError("Raw cleanup could not delete every object")
    if not ledger.change(candidate, "cleaned", owner):
        raise PipelineError("Raw cleanup could not complete")
    return True


@instrument("CaseCleanup")
def cleanup_cases(event: Json, context: Any) -> Json:
    """Remove only aged, unprocessed, non-executing folders; never delete model claims."""
    age = max(16, int(os.getenv("CLEANUP_MIN_AGE_DAYS", "16")))
    now = time.time()
    s3, ledger = boto3.client("s3"), CaseLedger()
    raw, processed = require_env("RAW_BUCKET"), require_env("PROCESSED_BUCKET")
    candidates = (
        obj for obj in list_objects(s3, raw, "account_number=")
        if obj["Key"].rsplit("/", 1)[-1] in {"data.json", "annotation.json"}
    )
    deleted = failures = 0
    try:
        for partition, group in groupby(candidates, lambda obj: obj["Key"].rsplit("/", 1)[0] + "/"):
            try:
                if _cleanup_partition(
                    s3, ledger, raw, processed, partition, list(group), now, now - age * 86400,
                ):
                    deleted += 1
            except Exception as exc:
                logger.warning("cleanup_partition_failed", extra={"error_type": type(exc).__name__})
                failures += 1
    except Exception:
        failures += 1
    metric("CleanupDeletedCases", deleted)
    metric("CleanupErrors", failures)
    if failures:
        raise PipelineError("Raw cleanup encountered failures")
    return {"deleted": deleted}

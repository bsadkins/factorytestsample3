"""Persistent case coordination and at-most-once model invocation claims."""

import time
from dataclasses import replace
from typing import Any
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

from common.runtime import PipelineError, error_code, require_env
from common.storage import CaseRef, digest

BUSY = {"collecting", "starting", "running", "cleaning"}
EXECUTING = {"starting", "running"}


class AmbiguousInvocation(PipelineError):
    """A model call may have completed but has no readable result."""


class CaseLedger:
    """A compare-and-swap state machine scoped to the canonical S3 partition."""

    def __init__(self) -> None:
        self.table = boto3.resource("dynamodb").Table(require_env("IDEMPOTENCY_TABLE_NAME"))

    def get(self, ref: CaseRef) -> dict[str, Any] | None:
        """Read strongly so no following action depends on stale execution state."""
        return self.table.get_item(
            Key={"id": self._case_key(ref)}, ConsistentRead=True
        ).get("Item")

    @staticmethod
    def _case_key(ref: CaseRef) -> str:
        return "case:" + digest(ref.partition)

    @staticmethod
    def reference(item: dict[str, Any]) -> CaseRef:
        """Decode a ledger reference, including DynamoDB's numeric wire type."""
        value = item["ref"].copy()
        value["attempt"] = int(value["attempt"])
        return CaseRef.from_message(value)

    def change(self, ref: CaseRef, state: str, old: dict[str, Any] | None) -> bool:
        """Atomically move one case from the observed revision to a new state."""
        item: dict[str, Any] = {
            "id": self._case_key(ref),
            "ref": ref.message(),
            "state": state,
            "revision": uuid4().hex,
            "updated": int(time.time()),
        }
        try:
            if old is None:
                self.table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
            else:
                self.table.put_item(
                    Item=item,
                    ConditionExpression="revision = :revision",
                    ExpressionAttributeValues={":revision": old["revision"]},
                )
        except ClientError as exc:
            if error_code(exc) == "ConditionalCheckFailedException":
                return False
            raise
        return True

    def prepare_collection(self, ref: CaseRef, *, restore: bool = False) -> CaseRef | None:
        """Claim or refresh collection; use a new attempt after stale raw cleanup."""
        for _ in range(4):
            item = self.get(ref)
            if item is None:
                current = ref
            elif item["state"] == "cleaned" or (item["state"] in {"failed", "cleaning"} and restore):
                previous = self.reference(item)
                if previous.generation != "initial":
                    return None
                current = replace(ref, attempt=previous.attempt + 1)
            elif item["state"] == "collecting" and self.reference(item).generation == "initial":
                current = self.reference(item)
                if current.case_id != ref.case_id:
                    raise PipelineError("Case ID does not match partition")
            else:
                return None
            if self.change(current, "collecting", item):
                return current
        raise PipelineError("Concurrent case collection")

    def prepare_annotation(self, ref: CaseRef) -> bool:
        """Refresh active collection or claim an explicit reprocessing generation."""
        for _ in range(4):
            item = self.get(ref)
            if item is None:
                if ref.replace_etag is None or ref.attempt != 0:
                    return False
            else:
                current = self.reference(item)
                if current == ref:
                    if item["state"] != "collecting":
                        return False
                elif ref.replace_etag is None or current.generation == ref.generation:
                    return False
                elif item["state"] in BUSY:
                    raise PipelineError("Case already has an active generation")
            if self.change(ref, "collecting", item):
                return True
        raise PipelineError("Concurrent case annotation")

    def prepare_execution(self, ref: CaseRef) -> bool:
        """Claim the next execution; an uncertain StartExecution can be replayed."""
        for _ in range(4):
            item = self.get(ref)
            if item is None:
                return False
            current = self.reference(item)
            if item["state"] == "starting" and current == ref:
                return True
            if item["state"] == "collecting" and current == ref:
                pass
            elif item["state"] == "failed" and replace(current, attempt=current.attempt + 1) == ref:
                pass
            else:
                return False
            if self.change(ref, "starting", item):
                return True
        raise PipelineError("Concurrent Step Functions start")

    def active(self, ref: CaseRef) -> bool:
        """Test that this precise execution still owns the workflow."""
        item = self.get(ref)
        return (
            item is not None
            and item["state"] in EXECUTING
            and self.reference(item) == ref
        )

    def finish(self, ref: CaseRef, state: str) -> bool:
        """Record an outcome only for this execution; leave newer attempts alone."""
        for _ in range(4):
            item = self.get(ref)
            if item is None or self.reference(item) != ref:
                return False
            if item["state"] == state:
                return True
            if state == "running" and item["state"] != "starting":
                return False
            if item["state"] not in EXECUTING:
                return False
            if self.change(ref, state, item):
                return True
        raise PipelineError("Concurrent case outcome")

    def claim_invocation(self, ref: CaseRef, invocation: str) -> tuple[str, str] | None:
        """Persist an invocation claim before sending anything to Bedrock."""
        key = "model:" + digest(ref.analysis_prefix + invocation)
        token = uuid4().hex
        try:
            self.table.put_item(
                Item={"id": key, "token": token, "created": int(time.time())},
                ConditionExpression="attribute_not_exists(id)",
            )
        except ClientError as exc:
            if error_code(exc) == "ConditionalCheckFailedException":
                return None
            raise
        return key, token

    def release_rejection(self, claim: tuple[str, str]) -> None:
        """Remove a claim only when Bedrock explicitly rejected the request."""
        key, token = claim
        self.table.delete_item(
            Key={"id": key},
            ConditionExpression="#token = :token",
            ExpressionAttributeNames={"#token": "token"},
            ExpressionAttributeValues={":token": token},
        )

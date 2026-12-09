"""Case references, partitioned S3 storage and Support account sessions."""

import hashlib
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from common.runtime import PipelineError, canonical_json, error_code, parse_object, require_env

ACCOUNT = re.compile(r"\d{12}", re.ASCII)
DISPLAY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/+=@-]{0,255}")
GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
ETAG = re.compile(r'"[0-9a-fA-F]{32}(?:-[0-9]+)?"')
METADATA_FIELDS = (
    "caseId",
    "displayId",
    "subject",
    "serviceCode",
    "categoryCode",
    "severityCode",
    "submittedBy",
    "timeCreated",
    "Case_Retrieval_Date",
)


def digest(value: str) -> str:
    """Make an identifier safe for both DynamoDB and Step Functions."""
    return hashlib.sha256(value.encode()).hexdigest()


def account_id(value: Any) -> str:
    """Validate an AWS account ID before using it in an ARN or partition."""
    if not isinstance(value, str) or not ACCOUNT.fullmatch(value):
        raise PipelineError("Invalid account ID")
    return value


@dataclass(frozen=True)
class CaseRef:
    """The non-content envelope shared by queues, the workflow and failure redrive."""

    account: str
    display: str
    case_id: str
    generation: str = "initial"
    attempt: int = 0
    replace_etag: str | None = None

    @classmethod
    def from_message(cls, value: dict[str, Any]) -> "CaseRef":
        """Validate all path, execution-name and compare-and-set inputs."""
        account = account_id(value.get("accountId"))
        display = value.get("displayId")
        case_id = value.get("caseId")
        generation = value.get("generation")
        attempt = value.get("attempt")
        etag = value.get("replaceETag")
        if (
            not isinstance(display, str)
            or not DISPLAY.fullmatch(display)
            or not isinstance(case_id, str)
            or not CASE_ID.fullmatch(case_id)
            or not isinstance(generation, str)
            or not GENERATION.fullmatch(generation)
            or type(attempt) is not int
            or not 0 <= attempt <= 1_000_000
            or (generation == "initial" and etag is not None)
            or (generation != "initial" and (not isinstance(etag, str) or not ETAG.fullmatch(etag)))
        ):
            raise PipelineError("Invalid case reference")
        return cls(account, display, case_id, generation, attempt, etag)

    def message(self) -> dict[str, Any]:
        """Return a reference suitable for SQS and Standard Step Functions."""
        value = {
            "accountId": self.account,
            "displayId": self.display,
            "caseId": self.case_id,
            "generation": self.generation,
            "attempt": self.attempt,
        }
        if self.replace_etag is not None:
            value["replaceETag"] = self.replace_etag
        return value

    @property
    def partition(self) -> str:
        """Canonical Glue partition path."""
        return f"account_number={self.account}/case_number={self.display}/"

    @property
    def processed_key(self) -> str:
        """The only published object for this partition."""
        return self.partition + "data.json"

    @property
    def analysis_prefix(self) -> str:
        """Per-generation artifacts outside the public Glue partition path."""
        return f"_analysis/{digest(self.partition)}/{self.generation}/"

    @property
    def data_key(self) -> str:
        """Raw case metadata key, isolated for explicit reprocessing."""
        prefix = self.partition if self.generation == "initial" else self.analysis_prefix
        return prefix + "data.json"

    @property
    def annotation_key(self) -> str:
        """Full communication thread key, isolated for explicit reprocessing."""
        prefix = self.partition if self.generation == "initial" else self.analysis_prefix
        return prefix + "annotation.json"

    @property
    def execution_name(self) -> str:
        """Deterministic name for the case, generation and execution attempt."""
        return "case-" + digest(canonical_json(self.message()))


def head_object(s3: Any, bucket: str, key: str) -> dict[str, Any] | None:
    """Return object metadata if present, but never turn AccessDenied into a miss."""
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if error_code(exc) in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise


def read_json(s3: Any, bucket: str, key: str, **kwargs: Any) -> dict[str, Any]:
    """Load JSON from S3 and always close the streaming response."""
    obj = s3.get_object(Bucket=bucket, Key=key, **kwargs)
    with obj["Body"] as body:
        return parse_object(body.read())


def write_json(
    s3: Any, bucket: str, key: str, value: dict[str, Any], **kwargs: Any
) -> bool:
    """Write JSON with bucket-default KMS; return false only for a failed precondition."""
    try:
        s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=canonical_json(value).encode(),
            ContentType="application/json",
            **kwargs,
        )
    except ClientError as exc:
        if error_code(exc) in {"412", "PreconditionFailed"}:
            return False
        raise
    return True


def get_existing_cases_batch(s3: Any, bucket: str, account: str) -> set[str]:
    """Page once over an account's processed partition and return existing record keys."""
    keys: set[str] = set()
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=bucket, Prefix=f"account_number={account_id(account)}/"
    ):
        keys.update(
            item["Key"] for item in page.get("Contents", ()) if item["Key"].endswith("/data.json")
        )
    return keys


def list_objects(s3: Any, bucket: str, prefix: str) -> Iterable[dict[str, Any]]:
    """Iterate over all S3 objects under a prefix without buffering pages."""
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        yield from page.get("Contents", ())


def assume_role(account: str) -> Any:
    """Assume the member reader role and open a classic AWS Support API client."""
    session = boto3.session.Session()
    region = os.getenv("SUPPORT_REGION", "us-east-1")
    role = require_env("MEMBER_ROLE_NAME")
    partition = session.get_partition_for_region(region)
    credentials = session.client("sts").assume_role(
        RoleArn=f"arn:{partition}:iam::{account_id(account)}:role/{role}",
        RoleSessionName="CaseInsights",
    )["Credentials"]
    return session.client(
        "support",
        region_name=region,
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
        config=Config(retries={"mode": "standard", "total_max_attempts": 4}),
    )

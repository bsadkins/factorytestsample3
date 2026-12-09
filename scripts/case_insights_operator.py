"""Safe, streaming reads of canonical processed records for local operators."""

import json
import re
from collections.abc import Iterator
from typing import Any

CASE_KEY = re.compile(
    r"account_number=([0-9]{12})/case_number=([A-Za-z0-9][A-Za-z0-9_.-]{0,127})/data\.json\Z"
)
MAX_RECORD = 1024 * 1024


def iter_records(
    client: Any, bucket: str, account: str | None = None,
) -> Iterator[tuple[str, str, dict[str, Any], str]]:
    """Yield validated partition IDs, record data, and the ETag of that exact read."""
    prefix = f"account_number={account}/" if account else "account_number="
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            match = CASE_KEY.fullmatch(key)
            if not match:
                continue
            obj = client.get_object(Bucket=bucket, Key=key)
            with obj["Body"] as body:
                payload = body.read(MAX_RECORD + 1)
            if len(payload) > MAX_RECORD:
                raise ValueError("Processed record exceeds the size limit.")
            record = json.loads(payload)
            if not isinstance(record, dict) or record.get("displayId") != match[2]:
                raise ValueError("Processed record does not match its partition.")
            yield match[1], match[2], record, obj["ETag"]

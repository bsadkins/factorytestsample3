"""Safe Lambda instrumentation, SQS acknowledgement and AWS retry helpers."""

import json
import os
import random
import time
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Any, TypeVar

from aws_lambda_powertools import Logger, Metrics, Tracer
from aws_lambda_powertools.utilities.idempotency import (
    DynamoDBPersistenceLayer,
    IdempotencyConfig,
    idempotent_function,
)
from botocore.exceptions import ClientError

T = TypeVar("T")
Json = dict[str, Any]
metrics = Metrics(namespace=os.getenv("POWERTOOLS_METRICS_NAMESPACE", "CaseInsights"))
# Serialization otherwise copies POWERTOOLS_SERVICE_NAME into the EMF dimensions.
metrics.provider.service = ""
logger = Logger()


class PipelineError(RuntimeError):
    """A sanitised error safe to include in logs and workflow history."""


def error_code(exc: ClientError) -> str:
    """Read an AWS error code without exposing the service message."""
    return str(exc.response.get("Error", {}).get("Code", "Unknown"))


def instrument(service: str) -> Callable[[Callable[[Json, Any], T]], Callable[[Json, Any], T]]:
    """Instrument a handler without capturing request, response or exception payloads."""
    tracer = Tracer(service=service)

    def decorate(func: Callable[[Json, Any], T]) -> Callable[[Json, Any], T]:
        @logger.inject_lambda_context(log_event=False, clear_state=True)
        @tracer.capture_lambda_handler(capture_response=False, capture_error=False)
        def handler(event: Json, context: Any) -> T:
            try:
                return func(event, context)
            except PipelineError:
                raise
            except Exception as exc:
                # AWS exceptions can echo model output or customer metadata.
                logger.error("stage_failed", extra={"error_type": type(exc).__name__})
                raise PipelineError(f"{service} failed") from None
            finally:
                if metrics.metric_set:
                    metrics.flush_metrics()

        return handler

    return decorate


def metric(name: str, value: int | float = 1, unit: str = "Count") -> None:
    """Add an aggregate metric without account, case or service dimensions."""
    metrics.add_metric(name=name, unit=unit, value=value)


def retry_with_backoff(
    call: Callable[[], T], retry_codes: set[str], *, attempts: int = 4
) -> T:
    """Retry documented, explicitly retryable AWS errors with bounded full jitter."""
    if attempts < 1:
        raise ValueError("attempts must be positive")
    for attempt in range(attempts):
        try:
            return call()
        except ClientError as exc:
            if attempt == attempts - 1 or error_code(exc) not in retry_codes:
                raise
            time.sleep(random.uniform(0, min(2**attempt, 8)))
    raise AssertionError("unreachable")


def require_env(name: str) -> str:
    """Read a required runtime setting without exposing any other environment data."""
    value = os.getenv(name)
    if not value:
        raise PipelineError(f"Missing setting: {name}")
    return value


def parse_object(value: str | bytes) -> Json:
    """Parse a JSON object without leaking the input in diagnostic exceptions."""
    try:
        data = json.loads(value)
    except (ValueError, UnicodeError):
        raise PipelineError("Invalid JSON message") from None
    if not isinstance(data, dict):
        raise PipelineError("Expected a JSON object")
    return data


def canonical_json(value: Any) -> str:
    """Serialise stable UTF-8 JSON for S3, deduplication and workflow inputs."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@lru_cache
def _idempotency_store(table: str) -> DynamoDBPersistenceLayer:
    return DynamoDBPersistenceLayer(table_name=table)


def idempotent_writer(
    context: Any, func: Callable[[Json], None], *, scope: str,
) -> Callable[[Json, Any], None]:
    """Namespace Powertools dedupe for a writer shared by distinct event sources."""
    config = IdempotencyConfig(
        event_key_jmespath="dedupe",
        raise_on_no_idempotency_key=True,
        expires_after_seconds=15 * 24 * 3600,
    )
    if context is not None:
        config.register_lambda_context(context)

    @idempotent_function(
        data_keyword_argument="message",
        config=config,
        persistence_store=_idempotency_store(require_env("IDEMPOTENCY_TABLE_NAME")),
    )
    def process(*, message: Json) -> None:
        func(message["payload"])

    def invoke(payload: Json, key: Any) -> None:
        process(message={"dedupe": [scope, key], "payload": payload})

    return invoke


def consume_sqs(
    event: Json,
    context: Any,
    func: Callable[[Json], None],
    *,
    scope: str,
    dedupe_key: Callable[[Json], Any],
) -> Json:
    """Acknowledge independent SQS messages using shared Powertools persistence."""
    process = idempotent_writer(context, func, scope=scope)
    failures: list[dict[str, str]] = []
    for record in event["Records"]:
        try:
            payload = parse_object(record["body"])
            # Different consumers intentionally receive the same case reference.
            # Run IDs and attempts permit authorised retries without mixing stages.
            process(payload, dedupe_key(payload))
        except Exception as exc:
            logger.warning(
                "sqs_item_failed",
                extra={"stage": scope, "error_type": type(exc).__name__},
            )
            failures.append({"itemIdentifier": record["messageId"]})
    return {"batchItemFailures": failures}


def send_message(sqs: Any, queue: str, message: Mapping[str, Any]) -> None:
    """Send a small reference message, never the case content."""
    sqs.send_message(QueueUrl=queue, MessageBody=canonical_json(message))

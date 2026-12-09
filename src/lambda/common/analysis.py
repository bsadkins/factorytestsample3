"""Reference-only workflow steps with immutable model artifacts and atomic publication."""

import re
from typing import Any

import boto3

from common.collection import now_iso, publication_status
from common.ledger import AmbiguousInvocation, CaseLedger
from common.model import (
    BedrockRejected,
    invoke_bedrock,
    parse_category,
    parse_summary,
    prompt_context,
    render_prompt,
)
from common.runtime import (
    Json,
    PipelineError,
    idempotent_writer,
    instrument,
    logger,
    metric,
    parse_object,
    require_env,
    send_message,
)
from common.storage import METADATA_FIELDS, CaseRef, head_object, read_json, write_json
from common.taxonomy import UNCLASSIFIED


def _allow_work(s3: Any, ledger: CaseLedger, ref: CaseRef) -> bool:
    status = publication_status(s3, require_env("PROCESSED_BUCKET"), ref)
    if status == "published":
        return False
    if status == "stale":
        raise PipelineError("Processed case changed before analysis completed")
    if not ledger.active(ref):
        raise PipelineError("Execution is not the active owner of the case")
    return True


def _read_optional(s3: Any, raw: str, key: str) -> Json | None:
    return read_json(s3, raw, key) if head_object(s3, raw, key) is not None else None


def _put_once(s3: Any, raw: str, key: str, value: Json) -> Json:
    if write_json(s3, raw, key, value, IfNoneMatch="*"):
        return value
    return read_json(s3, raw, key)


def _invoke_once(
    s3: Any,
    raw: str,
    ledger: CaseLedger,
    ref: CaseRef,
    context: Json,
    stage: str,
    prompt: str,
    *,
    correcting: bool,
) -> str:
    invocation = f"{stage}-response-{int(correcting)}"
    key = ref.analysis_prefix + invocation + ".json"
    recorded = _read_optional(s3, raw, key)
    if recorded is None:
        claim = ledger.claim_invocation(ref, invocation)
        if claim is None:
            # Another invocation may have finished between HEAD and the conditional claim.
            recorded = _read_optional(s3, raw, key)
            if recorded is None:
                raise AmbiguousInvocation("Model claim exists without a saved response")
        else:
            try:
                reply = invoke_bedrock(
                    context["modelId"], context["maxTokens"], prompt, system=context["system"]
                )
            except BedrockRejected:
                ledger.release_rejection(claim)
                raise
            except Exception:
                raise AmbiguousInvocation("Model completion is unknown") from None
            # A crash or write uncertainty retains the claim. Only a readable
            # immutable response permits continuation without a new invocation.
            recorded = _put_once(s3, raw, key, {"text": reply})
    text = recorded.get("text")
    if not isinstance(text, str):
        raise PipelineError("Persisted model response is invalid")
    return text


def analyse(event: Json, stage: str) -> Json:
    """Run a stage at most once per prompt variant except explicit AWS rejection."""
    ref = CaseRef.from_message(event)
    s3, ledger = boto3.client("s3"), CaseLedger()
    if not _allow_work(s3, ledger, ref):
        return ref.message()
    raw = require_env("RAW_BUCKET")
    artifact_key = ref.analysis_prefix + stage + ".json"
    if head_object(s3, raw, artifact_key) is not None:
        return ref.message()
    prompt_key = ref.analysis_prefix + "prompt-context.json"
    if stage == "summary":
        context = _read_optional(s3, raw, prompt_key)
        if context is None:
            context = _put_once(s3, raw, prompt_key, prompt_context())
        annotation = read_json(s3, raw, ref.annotation_key)
        if annotation.get("caseId") != ref.case_id:
            raise PipelineError("Annotation case ID does not match workflow")
        metadata = read_json(s3, raw, ref.data_key)
        source: Any = {
            "subject": metadata.get("subject"),
            "serviceCode": metadata.get("serviceCode"),
            "categoryCode": metadata.get("categoryCode"),
            "severityCode": metadata.get("severityCode"),
            "communications": annotation["communications"],
        }
    else:
        context = read_json(s3, raw, prompt_key)
        summary = read_json(s3, raw, ref.analysis_prefix + "summary.json")
        source = summary["Case_Summary"]
    result: Json | None = None
    label = "RCA" if stage == "rca" else "Lifecycle"
    for correction in (False, True):
        reply = _invoke_once(
            s3, raw, ledger, ref, context, stage,
            render_prompt(context, stage, source, correcting=correction),
            correcting=correction,
        )
        if stage == "summary":
            text = parse_summary(reply)
            result = {"Case_Summary": text} if text is not None else None
        else:
            result = parse_category(reply, label, context["categories"][stage])
        if result is not None:
            break
        metric("ModelInvalidOutput")
    if result is None:
        if stage == "summary":
            raise PipelineError("Model did not return a valid 600-650 character summary")
        result = {
            f"{label}_Category": UNCLASSIFIED,
            f"{label}_Reason": "Model did not return a valid classification after correction.",
        }
    if stage != "summary":
        result[f"{label}_Retrieval_Date"] = now_iso()
    _put_once(s3, raw, artifact_key, result)
    return ref.message()


@instrument("CaseSummary")
def summarize(event: Json, context: Any) -> Json:
    """Write the technical summary to encrypted staging, not the execution payload."""
    return analyse(event, "summary")


@instrument("RCAAnalysis")
def classify_rca(event: Json, context: Any) -> Json:
    """Write the root cause classification for this generation."""
    return analyse(event, "rca")


@instrument("LifecycleAnalysis")
def classify_lifecycle(event: Json, context: Any) -> Json:
    """Write the resilience classification for this generation."""
    return analyse(event, "lifecycle")


@instrument("UpdateCaseMetadata")
def publish_case(event: Json, context: Any) -> Json:
    """Publish one complete, conditioned JSON object, never a partial record."""
    ref = CaseRef.from_message(event)
    s3, ledger = boto3.client("s3"), CaseLedger()
    raw, processed = require_env("RAW_BUCKET"), require_env("PROCESSED_BUCKET")
    if not _allow_work(s3, ledger, ref):
        ledger.finish(ref, "complete")
        return ref.message()
    data = read_json(s3, raw, ref.data_key)
    if data.get("caseId") != ref.case_id or data.get("displayId") != ref.display:
        raise PipelineError("Raw metadata does not match workflow reference")
    prompt = read_json(s3, raw, ref.analysis_prefix + "prompt-context.json")
    summary = read_json(s3, raw, ref.analysis_prefix + "summary.json")
    rca = read_json(s3, raw, ref.analysis_prefix + "rca.json")
    lifecycle = read_json(s3, raw, ref.analysis_prefix + "lifecycle.json")
    record = {
        **{key: data.get(key) for key in METADATA_FIELDS},
        "Case_Summary": summary["Case_Summary"],
        **{f"RCA_{field}": rca[f"RCA_{field}"] for field in ("Category", "Reason", "Retrieval_Date")},
        **{
            f"Lifecycle_{field}": lifecycle[f"Lifecycle_{field}"]
            for field in ("Category", "Reason", "Retrieval_Date")
        },
        "Model_Id": prompt["modelId"],
        "Prompt_Version": prompt["version"],
    }
    condition = (
        {"IfNoneMatch": "*"} if ref.replace_etag is None else {"IfMatch": ref.replace_etag}
    )
    written = write_json(
        s3, processed, ref.processed_key, record,
        Metadata={"generation": ref.generation}, **condition,
    )
    if not written and publication_status(s3, processed, ref) != "published":
        raise PipelineError("Processed record condition failed; it was not replaced")
    ledger.finish(ref, "complete")
    if written:
        metric("CasesProcessed")
    return ref.message()


_FAILURE_TYPES = {
    "AmbiguousInvocation", "BedrockThrottled", "BedrockUnavailable", "BedrockRejected",
    "PipelineError", "States.Timeout", "Lambda.TooManyRequestsException",
    "Lambda.ServiceException", "Lambda.AWSLambdaException", "Lambda.SdkClientException",
    "ABORTED", "TIMED_OUT",
}
_TERMINAL_STATUSES = {"ABORTED", "TIMED_OUT"}
_EXECUTION_NAME = re.compile(r"case-[a-f0-9]{64}")


def _terminal_failure(event: Json) -> tuple[CaseRef, str]:
    """Validate a workflow's EventBridge terminal status and recover its reference."""
    detail = event.get("detail")
    if (
        event.get("source") != "aws.states"
        or event.get("detail-type") != "Step Functions Execution Status Change"
        or not isinstance(detail, dict)
    ):
        raise PipelineError("Invalid workflow status event")
    state_machine = require_env("STATE_MACHINE_ARN")
    arn = detail.get("executionArn")
    status = detail.get("status")
    prefix = state_machine.replace(":stateMachine:", ":execution:", 1) + ":"
    if (
        detail.get("stateMachineArn") != state_machine
        or not isinstance(arn, str)
        or not arn.startswith(prefix)
        or not _EXECUTION_NAME.fullmatch(arn[len(prefix):])
        or not isinstance(status, str)
        or status not in _TERMINAL_STATUSES
    ):
        raise PipelineError("Unexpected workflow status event")
    raw = detail.get("input")
    input_details = detail.get("inputDetails")
    if not isinstance(raw, str) or isinstance(input_details, dict) and input_details.get(
        "included"
    ) is False:
        execution = boto3.client("stepfunctions").describe_execution(executionArn=arn)
        if execution.get("stateMachineArn") != state_machine or execution.get("status") != status:
            raise PipelineError("Workflow status changed or did not match its event")
        raw = execution.get("input")
    if not isinstance(raw, str):
        raise PipelineError("Workflow input was unavailable")
    ref = CaseRef.from_message(parse_object(raw))
    if arn != prefix + ref.execution_name:
        raise PipelineError("Workflow reference did not match its execution")
    return ref, status


@instrument("HandleFailure")
def record_failure(event: Json, context: Any) -> Json:
    """Record a failed execution and queue its reference for explicit redrive."""
    reason: str | None
    if "source" in event or "detail-type" in event:
        ref, reason = _terminal_failure(event)
    else:
        ref = CaseRef.from_message(event)
        detail = event.get("failure")
        reason = detail.get("Error") if isinstance(detail, dict) else None

    def notify(message: Json) -> None:
        s3, ledger = boto3.client("s3"), CaseLedger()
        status = publication_status(s3, require_env("PROCESSED_BUCKET"), ref)
        if status == "published":
            ledger.finish(ref, "complete")
            return
        if ledger.finish(ref, "failed"):
            send_message(boto3.client("sqs"), require_env("FAILURE_QUEUE_URL"), message)
            logger.warning(
                "analysis_failed", extra={
                    "reason": reason if isinstance(reason, str) and reason in _FAILURE_TYPES else "Other",
                    "execution_name": ref.execution_name,
                },
            )
            metric("CasesFailed")

    idempotent_writer(context, notify, scope="failure")(ref.message(), ref.execution_name)
    return ref.message()

"""Exercise all handler entry points and at-least-once AWS delivery paths."""

import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import boto3
import pytest
from account_lookup.handler import handler as discovery
from account_reader.handler import handler as dispatch
from botocore.exceptions import ClientError, ReadTimeoutError
from case_annotation.handler import handler as annotation
from case_cleanup.handler import handler as cleanup
from case_retrieval.handler import handler as retrieval
from case_summary.handler import handler as summary
from common import analysis, collection, maintenance
from common.ledger import AmbiguousInvocation, CaseLedger
from common.model import BedrockThrottled
from common.runtime import PipelineError
from common.storage import CaseRef, head_object, read_json, write_json
from handle_failure.handler import handler as failure
from lifecycle_analysis.handler import handler as lifecycle
from rca_analysis.handler import handler as rca
from start_step_function.handler import handler as start
from update_case_metadata.handler import handler as publish

MEMBER = "111122223333"
REF = CaseRef(MEMBER, "123", "case-synthetic-1")
CASE = {
    "caseId": REF.case_id, "displayId": REF.display, "subject": "Synthetic inventory throttle",
    "serviceCode": "example-inventory", "categoryCode": "example-requests",
    "severityCode": "normal", "submittedBy": "test@example.invalid",
    "timeCreated": "2026-02-02T11:20:00Z", "status": "resolved",
    "Case_Retrieval_Date": "2026-02-02T12:20:00Z",
}
SYNTHETIC = json.loads((Path(__file__).parents[1] / "prompts/fixtures.json").read_text())
RCA_RESULT = '{"RCA_Category":"Throttling","RCA_Reason":"The request rate was too high."}'
LIFE_RESULT = (
    '{"Lifecycle_Category":"Load Testing","Lifecycle_Reason":"Check behaviour under expected load."}'
)


def sqs_event(*messages: dict[str, Any] | str, prefix: str = "msg") -> dict[str, Any]:
    return {"Records": [
        {"messageId": f"{prefix}-{idx}", "body": msg if isinstance(msg, str) else json.dumps(msg)}
        for idx, msg in enumerate(messages)
    ]}


def receive(aws: Any, queue: str) -> list[dict[str, Any]]:
    return [
        json.loads(message["Body"])
        for message in aws.sqs.receive_message(
            QueueUrl=aws.env[f"{queue}_QUEUE_URL"], MaxNumberOfMessages=10,
        ).get("Messages", ())
    ]


def raw_case(aws: Any, ref: CaseRef = REF) -> None:
    write_json(
        aws.s3, aws.env["RAW_BUCKET"], ref.data_key,
        {**CASE, "caseId": ref.case_id, "displayId": ref.display},
    )
    write_json(
        aws.s3, aws.env["RAW_BUCKET"], ref.annotation_key,
        {"caseId": ref.case_id, "communications": SYNTHETIC["annotation"]["communications"]},
    )


def activate(aws: Any, context: Any, ref: CaseRef = REF) -> CaseLedger:
    raw_case(aws, ref)
    ledger = CaseLedger()
    assert ledger.prepare_collection(ref) == ref
    assert start(sqs_event(ref.message()), context) == {"batchItemFailures": []}
    assert ledger.active(ref)
    return ledger


def test_daily_flow_uses_versioned_manifest_and_reference_only_workflow(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    organization = Mock()
    organization.get_paginator.return_value.paginate.return_value = [
        {"Accounts": [
            {"Id": "999988887777", "Name": "Synthetic management", "State": "ACTIVE"},
            {"Id": "000011112222", "Name": "Synthetic suspended", "State": "SUSPENDED"},
        ]},
        {"Accounts": [{"Id": MEMBER, "Name": "Synthetic member", "State": "ACTIVE"}]},
    ]
    real_client = boto3.client
    monkeypatch.setattr(
        collection.boto3, "client",
        lambda name, **kwargs: organization if name == "organizations" else real_client(name, **kwargs),
    )
    assert discovery({}, context) == {"accounts": 1, "skipped": 2}
    manifests = aws.env["ACCOUNT_LIST_BUCKET"]
    version = aws.s3.head_object(Bucket=manifests, Key="accounts.json")["VersionId"]
    manifest = read_json(aws.s3, manifests, "accounts.json")
    write_json(aws.s3, manifests, "accounts.json", {"runId": "a" * 32, "accounts": []})
    trigger = {"Records": [
        {"s3": {"bucket": {"name": manifests}, "object": {"key": "unrelated"}}},
        {"s3": {"bucket": {"name": manifests}, "object": {
            "key": "accounts.json", "versionId": version,
        }}},
    ]}
    assert dispatch(trigger, context) == {"dispatched": 1}
    [account_message] = receive(aws, "ACTIVE_ACCOUNTS")
    assert account_message == {
        "accountId": MEMBER, "accountName": "Synthetic member", "runId": manifest["runId"],
    }

    # A resolved but already published case and an open case must not be annotated.
    old_case = {**CASE, "displayId": "456", "caseId": "case-synthetic-existing"}
    write_json(
        aws.s3, aws.env["PROCESSED_BUCKET"], f"account_number={MEMBER}/case_number=456/data.json",
        old_case,
    )
    fake = Mock()
    fake.describe_cases.side_effect = [
        {"cases": [old_case, {**CASE, "status": "opened"}], "nextToken": "page-2"},
        {"cases": [CASE]},
    ]
    fake.describe_communications.side_effect = [
        {"communications": [{"body": "synthetic page 1"}], "nextToken": "page-2"},
        {"communications": [{"body": "synthetic page 2"}]},
    ]
    monkeypatch.setattr(collection, "assume_role", Mock(return_value=fake))
    assert retrieval(sqs_event(account_message, account_message), context) == {"batchItemFailures": []}
    assert fake.describe_cases.call_count == 2
    collect_request = fake.describe_cases.call_args_list[1].kwargs
    assert collect_request["nextToken"] == "page-2"
    assert collect_request["includeResolvedCases"] is True
    assert collect_request["includeCommunications"] is False
    assert abs((datetime.now(UTC) - datetime.fromisoformat(collect_request["afterTime"])).days - 365) <= 1
    [ref] = receive(aws, "ANNOTATION")
    assert ref == REF.message()
    assert annotation(sqs_event(ref, ref), context) == {"batchItemFailures": []}
    assert fake.describe_communications.call_count == 2
    thread = read_json(aws.s3, aws.env["RAW_BUCKET"], REF.annotation_key)
    assert thread["communications"] == [{"body": "synthetic page 1"}, {"body": "synthetic page 2"}]
    [staged] = receive(aws, "SUMMARY")
    assert staged == ref
    assert start(sqs_event(staged, staged), context) == {"batchItemFailures": []}
    [execution] = aws.sfn.list_executions(stateMachineArn=aws.env["STATE_MACHINE_ARN"])["executions"]
    assert execution["name"] == REF.execution_name
    assert json.loads(aws.sfn.describe_execution(executionArn=execution["executionArn"])["input"]) == ref

    bedrock = Mock(side_effect=[SYNTHETIC["summary"], RCA_RESULT, LIFE_RESULT])
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    for handler in (summary, rca, lifecycle, publish):
        assert handler(ref, context) == ref
        assert handler(ref, context) == ref
    assert bedrock.call_count == 3
    output = read_json(aws.s3, aws.env["PROCESSED_BUCKET"], REF.processed_key)
    assert set(output) == {
        "caseId", "displayId", "subject", "serviceCode", "categoryCode", "severityCode",
        "submittedBy", "timeCreated", "Case_Retrieval_Date", "Case_Summary",
        "RCA_Category", "RCA_Reason", "RCA_Retrieval_Date", "Lifecycle_Category",
        "Lifecycle_Reason", "Lifecycle_Retrieval_Date", "Model_Id", "Prompt_Version",
    }
    assert output["Case_Summary"] == SYNTHETIC["summary"]
    assert output["RCA_Category"] == "Throttling"
    assert output["Lifecycle_Category"] == "Load Testing"
    assert len(output["Prompt_Version"]) == 64
    assert output["Model_Id"] == aws.env["BEDROCK_MODEL_ID"]
    assert not receive(aws, "FAILURE")
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert any(entry.get("DiscoveryCompleted") == [1.0] for entry in logs)
    assert all("synthetic page 1" not in json.dumps(entry) for entry in logs)


@pytest.mark.parametrize("operation,code", [
    ("AssumeRole", "AccessDenied"),
    ("DescribeCases", "SubscriptionRequiredException"),
])
def test_skips_member_account_and_acknowledges_only_valid_batch_items(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch, operation: str, code: str,
) -> None:
    rejected = ClientError({"Error": {"Code": code, "Message": "Do not emit this"}}, operation)
    support = Mock()
    if operation == "DescribeCases":
        support.describe_cases.side_effect = rejected
        monkeypatch.setattr(collection, "assume_role", Mock(return_value=support))
    else:
        monkeypatch.setattr(collection, "assume_role", Mock(side_effect=rejected))
    event = sqs_event({"accountId": MEMBER, "runId": "f" * 32}, "{bad")
    assert retrieval(event, context) == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    assert not receive(aws, "ANNOTATION")


def test_bad_categories_correct_once_and_fall_back(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    activate(aws, context)
    bedrock = Mock(side_effect=[
        SYNTHETIC["summary"], '```json\n{"RCA_Category":\n```', RCA_RESULT,
        '{"Lifecycle_Category": ["Tracing","Architecture"], "Lifecycle_Reason":"Bad choice."}',
        '{"Lifecycle_Category":"Not a category", "Lifecycle_Reason":"Bad choice."}',
    ])
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    for handler in (summary, rca, rca, lifecycle, publish):
        assert handler(REF.message(), context) == REF.message()
    assert bedrock.call_count == 5
    assert "did not satisfy" in bedrock.call_args_list[2].args[2]
    record = read_json(aws.s3, aws.env["PROCESSED_BUCKET"], REF.processed_key)
    assert record["RCA_Category"] == "Throttling"
    assert record["Lifecycle_Category"] == "Unclassified"
    assert record["Lifecycle_Reason"].endswith("after correction.")


def test_model_ambiguity_fails_closed_across_redrive(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = activate(aws, context)
    bedrock = Mock(side_effect=ReadTimeoutError(endpoint_url="https://example.invalid"))
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    for _ in range(2):
        with pytest.raises(AmbiguousInvocation):
            summary(REF.message(), context)
    assert failure(
        {**REF.message(), "failure": {"Error": "AmbiguousInvocation", "Cause": "sensitive-marker"}},
        context,
    ) == REF.message()
    assert "sensitive-marker" not in capsys.readouterr().out
    [queued] = receive(aws, "FAILURE")
    assert queued == REF.message()
    assert not ledger.active(REF)
    redrive = replace(REF, attempt=1)
    assert start(sqs_event(queued, redrive.message()), context) == {"batchItemFailures": []}
    assert ledger.active(redrive)
    with pytest.raises(AmbiguousInvocation):
        summary(redrive.message(), context)
    assert bedrock.call_count == 1
    assert head_object(aws.s3, aws.env["PROCESSED_BUCKET"], REF.processed_key) is None


def test_explicit_throttling_allows_retry_but_invalid_summary_does_not_publish(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    activate(aws, context)
    bedrock = Mock(side_effect=[BedrockThrottled("synthetic throttle"), "short", "also short"])
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    with pytest.raises(BedrockThrottled):
        summary(REF.message(), context)
    for _ in range(2):
        with pytest.raises(PipelineError, match="600-650"):
            summary(REF.message(), context)
    assert bedrock.call_count == 3
    assert head_object(aws.s3, aws.env["PROCESSED_BUCKET"], REF.processed_key) is None


def test_in_flight_model_claim_excludes_an_overlapping_invocation(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    activate(aws, context)

    def respond(*args: Any, **kwargs: Any) -> str:
        with pytest.raises(AmbiguousInvocation):
            summary(REF.message(), context)
        return SYNTHETIC["summary"]

    bedrock = Mock(side_effect=respond)
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    assert summary(REF.message(), context) == REF.message()
    assert summary(REF.message(), context) == REF.message()
    assert bedrock.call_count == 1


def test_redrive_reuses_completed_summary_and_freezes_original_prompt_metadata(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = activate(aws, context)
    bedrock = Mock(side_effect=[
        SYNTHETIC["summary"], BedrockThrottled("synthetic throttle"), RCA_RESULT, LIFE_RESULT,
    ])
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    summary(REF.message(), context)
    with pytest.raises(BedrockThrottled):
        rca(REF.message(), context)
    failure({**REF.message(), "failure": {"Error": "BedrockThrottled"}}, context)
    [queued] = receive(aws, "FAILURE")
    assert queued == REF.message()
    monkeypatch.setenv("BEDROCK_MAX_TOKENS", "2222")
    redrive = replace(REF, attempt=1)
    assert start(sqs_event(redrive.message(), redrive.message()), context) == {"batchItemFailures": []}
    assert ledger.active(redrive)
    for handler in (summary, rca, lifecycle, publish):
        assert handler(redrive.message(), context) == redrive.message()
    assert bedrock.call_count == 4
    assert all(call.args[1] == 1000 for call in bedrock.call_args_list)
    published = read_json(aws.s3, aws.env["PROCESSED_BUCKET"], REF.processed_key)
    assert published["RCA_Category"] == "Throttling"


def test_reprocess_retains_previous_record_until_conditional_publication(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = {**CASE, "Case_Summary": "Synthetic former summary"}
    processed = aws.env["PROCESSED_BUCKET"]
    write_json(aws.s3, processed, REF.processed_key, old)
    etag = aws.s3.head_object(Bucket=processed, Key=REF.processed_key)["ETag"]
    request = replace(REF, generation="synthetic-generation", replace_etag=etag)
    support = Mock()
    support.describe_communications.return_value = {"communications": []}
    monkeypatch.setattr(collection, "assume_role", Mock(return_value=support))
    assert annotation(sqs_event(request.message()), context) == {"batchItemFailures": []}
    assert receive(aws, "SUMMARY") == [request.message()]
    assert start(sqs_event(request.message()), context) == {"batchItemFailures": []}
    bedrock = Mock(side_effect=[SYNTHETIC["summary"], RCA_RESULT, LIFE_RESULT])
    monkeypatch.setattr(analysis, "invoke_bedrock", bedrock)
    for handler in (summary, rca, lifecycle):
        handler(request.message(), context)
        assert read_json(aws.s3, processed, REF.processed_key) == old
    publish(request.message(), context)
    publish(request.message(), context)
    v = aws.s3.list_object_versions(Bucket=processed, Prefix=REF.processed_key)["Versions"]
    assert len(v) == 2
    assert read_json(aws.s3, processed, REF.processed_key)["Case_Summary"] == SYNTHETIC["summary"]
    assert bedrock.call_count == 3
    stale = replace(request, generation="stale-generation")
    assert annotation(sqs_event(stale.message()), context) == {
        "batchItemFailures": [{"itemIdentifier": "msg-0"}]
    }



def terminal_event(
    aws: Any, ref: CaseRef, status: str = "ABORTED", include_input: bool = True,
) -> dict[str, Any]:
    prefix = aws.env["STATE_MACHINE_ARN"].replace(":stateMachine:", ":execution:", 1)
    detail: dict[str, Any] = {
        "executionArn": f"{prefix}:{ref.execution_name}",
        "stateMachineArn": aws.env["STATE_MACHINE_ARN"],
        "status": status,
        "inputDetails": {"included": include_input},
    }
    if include_input:
        detail["input"] = json.dumps(ref.message())
    return {
        "source": "aws.states",
        "detail-type": "Step Functions Execution Status Change",
        "detail": detail,
    }


def test_terminal_workflow_event_recovers_and_deduplicates(aws: Any, context: Any) -> None:
    ledger = activate(aws, context)
    event = terminal_event(aws, REF, "ABORTED")
    assert failure(event, context) == REF.message()
    assert failure(event, context) == REF.message()
    assert receive(aws, "FAILURE") == [REF.message()]
    assert not ledger.active(REF)


def test_terminal_event_without_input_uses_describe_execution(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    activate(aws, context)
    states = Mock()
    states.describe_execution.return_value = {
        "stateMachineArn": aws.env["STATE_MACHINE_ARN"],
        "status": "TIMED_OUT",
        "input": json.dumps(REF.message()),
    }
    real_client = boto3.client
    monkeypatch.setattr(
        analysis.boto3, "client",
        lambda name, **kwargs: states if name == "stepfunctions" else real_client(name, **kwargs),
    )
    event = terminal_event(aws, REF, "TIMED_OUT", include_input=False)
    assert failure(event, context) == REF.message()
    states.describe_execution.assert_called_once()
    assert receive(aws, "FAILURE") == [REF.message()]


@pytest.mark.parametrize("mutate", ["status", "machine", "name", "input"])
def test_terminal_event_rejects_stale_or_foreign_status(
    aws: Any, context: Any, mutate: str,
) -> None:
    activate(aws, context)
    event = terminal_event(aws, REF)
    if mutate == "status":
        event["detail"]["status"] = "SUCCEEDED"
    elif mutate == "machine":
        event["detail"]["stateMachineArn"] = aws.env["STATE_MACHINE_ARN"] + "-other"
    elif mutate == "name":
        event["detail"]["executionArn"] += "-tampered"
    else:
        event["detail"]["input"] = json.dumps(replace(REF, attempt=7).message())
    with pytest.raises(PipelineError):
        failure(event, context)
    assert receive(aws, "FAILURE") == []


def test_cleanup_ages_unpublished_folders_and_keeps_execution_and_paid_artifacts(
    aws: Any, context: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = activate(aws, context)
    abandoned = CaseRef(MEMBER, "999", "case-synthetic-expired")
    processed = CaseRef(MEMBER, "888", "case-synthetic-processed")
    for ref in (abandoned, processed):
        raw_case(aws, ref)
        assert ledger.prepare_collection(ref) == ref
    write_json(aws.s3, aws.env["PROCESSED_BUCKET"], processed.processed_key, {"synthetic": True})
    paid = abandoned.analysis_prefix + "summary-response-0.json"
    write_json(aws.s3, aws.env["RAW_BUCKET"], paid, {"text": "synthetic"})
    claim = ledger.claim_invocation(abandoned, "summary-response-0")
    assert claim
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(time=lambda: time.time() + 17 * 86400))
    assert cleanup({}, context) == {"deleted": 1}
    for key in (abandoned.data_key, abandoned.annotation_key):
        assert head_object(aws.s3, aws.env["RAW_BUCKET"], key) is None
    for key in (REF.data_key, REF.annotation_key, paid, processed.data_key):
        assert head_object(aws.s3, aws.env["RAW_BUCKET"], key) is not None
    assert ledger.prepare_collection(abandoned) == replace(abandoned, attempt=1)
    assert ledger.claim_invocation(abandoned, "summary-response-0") is None

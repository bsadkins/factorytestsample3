"""Validate operator tools offline with synthetic data."""

import argparse
import csv
import io
import json
import os
import runpy
import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, Mock

import boto3
import pytest
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
from moto import mock_aws

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
BUCKET = "case-insights-synthetic"
ACCOUNT = "111111111111"
DISPLAY = "synthetic-1"
PARTITION = f"account_number={ACCOUNT}/case_number={DISPLAY}/"
RECORD = {
    "caseId": "case-synthetic-1", "displayId": DISPLAY,
    "subject": "=1+2", "submittedBy": "synthetic@example.test",
    "timeCreated": "2026-01-02T00:30:00+01:00", "serviceCode": "synthetic-service",
}
REF = {
    "caseId": RECORD["caseId"], "displayId": DISPLAY, "accountId": ACCOUNT,
    "generation": "initial", "attempt": 0,
}


@pytest.fixture
def aws():
    with mock_aws():
        session = boto3.session.Session(region_name="us-east-1")
        s3, sqs = session.client("s3"), session.client("sqs")
        s3.create_bucket(Bucket=BUCKET)
        yield s3, sqs


@pytest.fixture
def script(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return lambda file: runpy.run_path(str(SCRIPTS / file))


def _seed(client):
    return client.put_object(
        Bucket=BUCKET, Key=PARTITION + "data.json", Body=json.dumps(RECORD),
    )["ETag"]


def test_csv_export_streams_only_canonical_rows_and_escapes_formulas(aws, script):
    s3, _ = aws
    _seed(s3)
    s3.put_object(Bucket=BUCKET, Key=PARTITION + "annotation.json", Body=b"not an export record")
    export = script("generate_csv_insights.py")["export_csv"]
    output = io.StringIO()
    assert export(s3, argparse.Namespace(bucket=BUCKET, account=None, include_sensitive=False), output) == 1
    rows = list(csv.DictReader(io.StringIO(output.getvalue())))
    assert rows[0]["account_number"] == ACCOUNT and rows[0]["case_number"] == DISPLAY
    assert "subject" not in rows[0] and "submittedBy" not in rows[0]
    output = io.StringIO()
    assert export(s3, argparse.Namespace(bucket=BUCKET, account=ACCOUNT, include_sensitive=True), output) == 1
    rows = list(csv.DictReader(io.StringIO(output.getvalue())))
    assert rows[0]["subject"] == "'=1+2"
    assert rows[0]["submittedBy"] == "synthetic@example.test"


def test_reprocessing_is_opt_in_uses_utc_creation_date_and_current_etag(aws, script):
    s3, sqs = aws
    etag = _seed(s3)
    queue = sqs.create_queue(QueueName="CaseInsights-Annotation-dev")["QueueUrl"]
    reprocess = script("reprocess-cases.py")["reprocess"]
    args = argparse.Namespace(
        bucket=BUCKET, from_date=date(2026, 1, 1), to_date=date(2026, 1, 1),
        execute=False, annotation_queue_url=queue, max_cases=100,
    )
    assert reprocess(s3, sqs, args) == 1
    assert "Messages" not in sqs.receive_message(QueueUrl=queue)
    args.execute = True
    assert reprocess(s3, sqs, args) == 1
    messages = sqs.receive_message(QueueUrl=queue)["Messages"]
    message = json.loads(messages[0]["Body"])
    assert {k: v for k, v in message.items() if k != "generation"} == {
        **{k: v for k, v in REF.items() if k != "generation"}, "replaceETag": etag,
    }
    assert message["generation"] != "initial" and len(message["generation"]) == 32
    assert s3.head_object(Bucket=BUCKET, Key=PARTITION + "data.json")["ETag"] == etag
    args.from_date = args.to_date = date(2026, 1, 2)
    assert reprocess(s3, sqs, args) == 0


def test_workflow_redrive_increments_attempt_without_losing_failed_work(aws, script):
    s3, sqs = aws
    failure = sqs.create_queue(QueueName="CaseInsights-WorkflowDlq-dev")["QueueUrl"]
    summary = sqs.create_queue(QueueName="CaseInsights-Summary-dev")["QueueUrl"]
    _seed(s3)
    sqs.send_message(QueueUrl=failure, MessageBody=json.dumps(REF))
    recover = script("redrive_workflow.py")["recover"]
    args = argparse.Namespace(
        failure_queue_url=failure, summary_queue_url=summary, raw_bucket=BUCKET, max_messages=1,
    )
    with pytest.raises(ClientError):
        recover(sqs, s3, args)
    assert "Messages" not in sqs.receive_message(QueueUrl=summary)
    attrs = sqs.get_queue_attributes(QueueUrl=failure, AttributeNames=["All"])["Attributes"]
    assert attrs["ApproximateNumberOfMessagesNotVisible"] == "1"
    s3.put_object(Bucket=BUCKET, Key=PARTITION + "annotation.json", Body=b"synthetic")
    sqs.send_message(QueueUrl=failure, MessageBody=json.dumps(REF))
    assert recover(sqs, s3, args) == 1
    messages = sqs.receive_message(QueueUrl=summary)["Messages"]
    assert json.loads(messages[0]["Body"]) == {**REF, "attempt": 1}


def test_native_redrive_is_dry_until_execute_and_blocks_workflow_dlq(tmp_path):
    stub = tmp_path / "aws"
    stub.write_text("#!/usr/bin/env bash\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
    stub.chmod(0o700)
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    arn = "arn:aws:sqs:us-east-1:111111111111:CaseInsights-AnnotationDlq-dev"
    base = ["bash", str(SCRIPTS / "redrive-dlq.sh"), "--source-arn"]
    preview = subprocess.run([*base, arn], env=env, capture_output=True, text=True, check=True)
    assert "Dry run" in preview.stdout and "start-message-move-task" not in preview.stdout
    moved = subprocess.run([*base, arn, "--execute", "--rate", "7"], env=env, capture_output=True, text=True, check=True)
    assert moved.stdout.splitlines() == [
        "sqs", "start-message-move-task", "--region", "us-east-1", "--source-arn", arn,
        "--max-number-of-messages-per-second", "7",
    ]
    wrong = subprocess.run(
        [*base, arn.replace("AnnotationDlq", "WorkflowDlq"), "--execute"], env=env,
        capture_output=True, text=True, check=False,
    )
    assert wrong.returncode == 2 and not wrong.stdout


def test_sigv4_bridge_signs_exact_payload_without_redirect_or_credentials_in_body(script):
    client = script("mcp_aws_client.py")
    session = Mock()
    session.get_credentials.return_value = Credentials("AKIASYNTHETIC", "synthetic", "mock-session")
    url = "https://abcd123.execute-api.us-east-1.amazonaws.com/v1/mcp"
    bridge = client["Bridge"](url, "us-east-1", session)
    bridge.opener = MagicMock()
    response = bridge.opener.open.return_value.__enter__.return_value
    response.read.return_value = b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-03-26"}}'
    payload = b'{"jsonrpc":"2.0","id":1,"method":"initialize"}'
    assert json.loads(bridge.send(payload))["id"] == 1
    request = bridge.opener.open.call_args.args[0]
    assert request.data == payload
    assert "/us-east-1/execute-api/aws4_request" in request.get_header("Authorization")
    assert request.get_header("X-amz-security-token") == "mock-session"
    assert bridge.version == "2025-03-26"
    assert client["NoRedirect"]().redirect_request(None, None, 302, "", {}, "https://elsewhere.test") is None
    for invalid in ("http://" + url[8:], url + "?x=1", url.replace("us-east-1", "us-west-2")):
        with pytest.raises(ValueError):
            client["Bridge"](invalid, "us-east-1", session)

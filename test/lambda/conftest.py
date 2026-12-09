"""Isolate AWS resources and Lambda environment variables for Python tests."""

import json
from types import SimpleNamespace
from typing import Any

import boto3
import pytest
from common.runtime import _idempotency_store
from moto import mock_aws

MEMBER = "111122223333"
MANAGEMENT = "999988887777"
HAIKU = "global.anthropic.claude-haiku-4-5-20251001-v1:0"


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Create versioned S3, SQS, DynamoDB and Standard workflow resources in moto."""
    settings = {
        "AWS_DEFAULT_REGION": "us-east-1",
        "MANAGEMENT_ACCOUNT_ID": MANAGEMENT,
        "ACCOUNT_LIST_BUCKET": "test-account-manifests",
        "ACCOUNT_LIST_KEY": "accounts.json",
        "RAW_BUCKET": "test-case-raw",
        "PROCESSED_BUCKET": "test-case-processed",
        "MEMBER_ROLE_NAME": "SyntheticMemberRole",
        "LOOKBACK_MONTHS": "12",
        "IDEMPOTENCY_TABLE_NAME": "test-ledger",
        "BEDROCK_MODEL_ID": HAIKU,
        "BEDROCK_MAX_TOKENS": "1000",
        "CLEANUP_MIN_AGE_DAYS": "16",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    _idempotency_store.cache_clear()
    with mock_aws():
        s3 = boto3.client("s3")
        for label in ("ACCOUNT_LIST_BUCKET", "RAW_BUCKET", "PROCESSED_BUCKET"):
            s3.create_bucket(Bucket=settings[label])
            s3.put_bucket_versioning(
                Bucket=settings[label], VersioningConfiguration={"Status": "Enabled"}
            )
        sqs = boto3.client("sqs")
        for name in ("ACTIVE_ACCOUNTS", "ANNOTATION", "SUMMARY", "FAILURE"):
            setting = name + "_QUEUE_URL"
            settings[setting] = sqs.create_queue(QueueName=name)["QueueUrl"]
            monkeypatch.setenv(setting, settings[setting])
        table = boto3.resource("dynamodb").create_table(
            TableName=settings["IDEMPOTENCY_TABLE_NAME"],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sfn = boto3.client("stepfunctions")
        role = boto3.client("iam").create_role(
            RoleName="SyntheticPipeline",
            AssumeRolePolicyDocument=json.dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow", "Principal": {"Service": "states.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }],
            }),
        )["Role"]["Arn"]
        arn = sfn.create_state_machine(
            name="SyntheticCaseAnalysis", type="STANDARD", roleArn=role,
            definition='{"StartAt":"Done","States":{"Done":{"Type":"Pass","End":true}}}',
        )["stateMachineArn"]
        monkeypatch.setenv("STATE_MACHINE_ARN", arn)
        settings["STATE_MACHINE_ARN"] = arn
        yield SimpleNamespace(s3=s3, sqs=sqs, sfn=sfn, table=table, env=settings)
    _idempotency_store.cache_clear()


@pytest.fixture
def context() -> Any:
    """Provide the exact Lambda context fields consumed by Powertools."""
    return SimpleNamespace(
        function_name="pipeline-unit-test",
        memory_limit_in_mb=256,
        invoked_function_arn="arn:aws:lambda:us-east-1:123456789012:function:synthetic",
        aws_request_id="unit-test",
        get_remaining_time_in_millis=lambda: 60_000,
    )

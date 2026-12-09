"""Check AWS wire contracts, retry boundaries and secret-safe diagnostics."""

import json
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from common import model, runtime, storage
from common.collection import months_before
from common.model import BedrockRejected, BedrockThrottled, BedrockUnavailable

HAIKU = "global.anthropic.claude-haiku-4-5-20251001-v1:0"


def test_model_wire_uses_anthropic_messages_without_sdk_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    client.invoke_model.return_value = {
        "body": BytesIO(json.dumps({
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 12, "output_tokens": 2},
            "content": [
                {"type": "text", "text": "Synthetic output"},
                {"type": "non-text", "text": "Must not appear"},
            ],
        }).encode()),
    }
    factory = Mock(return_value=client)
    emitted = Mock()
    monkeypatch.setattr(model.boto3, "client", factory)
    monkeypatch.setattr(model, "metric", emitted)
    assert model.invoke_bedrock(
        HAIKU, 1000, "synthetic prompt", connect_timeout=2, read_timeout=12,
    ) == "Synthetic output"
    config = factory.call_args.kwargs["config"]
    assert config.retries == {"mode": "standard", "total_max_attempts": 1}
    assert config.connect_timeout == 2
    assert config.read_timeout == 12
    request = client.invoke_model.call_args.kwargs
    assert request["modelId"] == HAIKU
    assert request["contentType"] == "application/json"
    payload = json.loads(request["body"])
    assert payload["anthropic_version"] == "bedrock-2023-05-31"
    assert payload["max_tokens"] == 1000
    assert payload["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "synthetic prompt"}]}
    ]
    assert any(call.args == ("BedrockInputTokens", 12) for call in emitted.call_args_list)
    assert any(call.args == ("BedrockOutputTokens", 2) for call in emitted.call_args_list)


@pytest.mark.parametrize("aws_error,expected", [
    ("ThrottlingException", BedrockThrottled),
    ("ServiceUnavailableException", BedrockUnavailable),
    ("AccessDeniedException", BedrockRejected),
    ("InternalServerException", runtime.PipelineError),
])
def test_bedrock_errors_are_classified_without_aws_message(
    monkeypatch: pytest.MonkeyPatch, aws_error: str, expected: type[Exception],
) -> None:
    client = Mock()
    client.invoke_model.side_effect = ClientError(
        {"Error": {"Code": aws_error, "Message": "sensitive-marker"}}, "InvokeModel",
    )
    monkeypatch.setattr(model.boto3, "client", Mock(return_value=client))
    monkeypatch.setattr(model, "metric", Mock())
    with pytest.raises(expected) as exc:
        model.invoke_bedrock(HAIKU, 1000, "synthetic prompt")
    assert "sensitive-marker" not in str(exc.value)
    assert client.invoke_model.call_count == 1


def test_rejects_oversized_case_before_network(monkeypatch: pytest.MonkeyPatch) -> None:
    client = Mock()
    monkeypatch.setattr(model.boto3, "client", client)
    with pytest.raises(BedrockRejected, match="input budget"):
        model.invoke_bedrock(HAIKU, 1000, "a" * 190_000)
    with pytest.raises(BedrockRejected, match="configuration"):
        model.invoke_bedrock("custom-model", 1000, "synthetic prompt")
    client.assert_not_called()


def test_support_uses_assumed_credentials_and_classic_endpoint(
    aws: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session, sts, support = Mock(), Mock(), Mock()
    role_creds = {"AccessKeyId": "mock-key", "SecretAccessKey": "mock-secret", "SessionToken": "token"}
    sts.assume_role.return_value = {"Credentials": role_creds}
    session.get_partition_for_region.return_value = "aws"
    session.client.side_effect = [sts, support]
    monkeypatch.setattr(boto3.session, "Session", Mock(return_value=session))
    assert storage.assume_role("111122223333") is support
    sts.assume_role.assert_called_once_with(
        RoleArn="arn:aws:iam::111122223333:role/SyntheticMemberRole",
        RoleSessionName="CaseInsights",
    )
    _, config = session.client.call_args
    assert config["region_name"] == "us-east-1"
    assert config["aws_access_key_id"] == role_creds["AccessKeyId"]
    assert config["aws_session_token"] == role_creds["SessionToken"]


def test_retry_jitter_and_calendar_lookback(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeper = Mock()
    monkeypatch.setattr(runtime.time, "sleep", sleeper)
    throttle = ClientError({"Error": {"Code": "Throttling"}}, "Synthetic")
    call = Mock(side_effect=[throttle, throttle, "success"])
    assert runtime.retry_with_backoff(call, {"Throttling"}) == "success"
    assert call.call_count == 3
    assert sleeper.call_count == 2
    with pytest.raises(ClientError):
        runtime.retry_with_backoff(Mock(side_effect=throttle), {"Unavailable"})
    assert months_before(datetime(2024, 3, 31, tzinfo=UTC), 1).isoformat().startswith("2024-02-29")

"""Snapshot-free assertions on the synthesized CloudFormation template."""

import pytest

cdk = pytest.importorskip("aws_cdk")
from aws_cdk.assertions import Match, Template  # noqa: E402

from uni_alert_stack import UniAlertStack  # noqa: E402


@pytest.fixture(scope="module")
def template():
    # Skip Docker bundling in unit tests.
    app = cdk.App(context={"telegramChatId": "@chan", "aws:cdk:bundling-stacks": []})
    return Template.from_stack(UniAlertStack(app, "Test"))


def test_table_is_on_demand_with_ttl(template):
    template.has_resource_properties(
        "AWS::DynamoDB::Table",
        {"BillingMode": "PAY_PER_REQUEST", "TimeToLiveSpecification": {"AttributeName": "expires_at", "Enabled": True}},
    )


def test_queue_has_dlq_after_three_receives(template):
    template.has_resource_properties(
        "AWS::SQS::Queue", {"RedrivePolicy": Match.object_like({"maxReceiveCount": 3}), "VisibilityTimeout": 180}
    )


def test_notifier_uses_partial_batch_failures(template):
    template.has_resource_properties(
        "AWS::Lambda::EventSourceMapping", {"FunctionResponseTypes": ["ReportBatchItemFailures"]}
    )


def test_functions_run_on_arm(template):
    functions = template.find_resources("AWS::Lambda::Function")
    assert len(functions) == 2
    for res in functions.values():
        assert res["Properties"]["Architectures"] == ["arm64"]
        assert res["Properties"]["Runtime"] == "python3.12"


def test_schedule_and_alarms_exist(template):
    template.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(15 minutes)"})
    template.resource_count_is("AWS::CloudWatch::Alarm", 4)


def test_requires_chat_id():
    with pytest.raises(ValueError, match="telegramChatId"):
        UniAlertStack(cdk.App(context={"aws:cdk:bundling-stacks": []}), "NoChat")

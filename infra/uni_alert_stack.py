"""All infrastructure as code. `cdk deploy` creates everything; `cdk destroy` removes it."""

from __future__ import annotations

from pathlib import Path

from aws_cdk import (
    BundlingOptions,
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
)
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as ddb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_event_sources as sources
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_ssm as ssm
from constructs import Construct

SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
NAMESPACE = "UniAlert"


class UniAlertStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        chat_id = self.node.try_get_context("telegramChatId")
        if not chat_id:
            raise ValueError("Missing context: cdk deploy -c telegramChatId=<id>")
        token_param_name = self.node.try_get_context("telegramTokenParam") or "/unialert/telegram-token"
        bedrock_model_id = self.node.try_get_context("bedrockModelId") or ""
        alarm_email = self.node.try_get_context("alarmEmail")
        schedule_minutes = int(self.node.try_get_context("scheduleMinutes") or 15)

        # ---------- Storage ----------
        table = ddb.Table(
            self,
            "Table",
            partition_key=ddb.Attribute(name="pk", type=ddb.AttributeType.STRING),
            sort_key=ddb.Attribute(name="sk", type=ddb.AttributeType.STRING),
            billing_mode=ddb.BillingMode.PAY_PER_REQUEST,  # zero cost when idle
            time_to_live_attribute="expires_at",  # old notices expire for free
            point_in_time_recovery_specification=ddb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=False
            ),
            removal_policy=RemovalPolicy.DESTROY,  # student project: `cdk destroy` cleans up fully
        )

        # ---------- Queue (decouples scraping from delivery) ----------
        dlq = sqs.Queue(self, "NotificationsDLQ", retention_period=Duration.days(14))
        notifier_timeout = Duration.seconds(30)
        queue = sqs.Queue(
            self,
            "NotificationsQueue",
            # AWS guidance: visibility timeout >= 6x the consumer function timeout.
            visibility_timeout=Duration.seconds(notifier_timeout.to_seconds() * 6),
            dead_letter_queue=sqs.DeadLetterQueue(queue=dlq, max_receive_count=3),
        )

        # ---------- Code ----------
        # Graviton (ARM64) is ~20% cheaper per GB-second than x86 for the same work.
        code = lambda_.Code.from_asset(
            SRC_DIR,
            bundling=BundlingOptions(
                image=lambda_.Runtime.PYTHON_3_12.bundling_image,
                command=[
                    "bash",
                    "-c",
                    "pip install -r requirements.txt -t /asset-output "
                    "--platform manylinux2014_aarch64 --only-binary=:all: "
                    "--implementation cp --python-version 3.12 "
                    "&& cp -r unialert sources.yaml /asset-output/",
                ],
            ),
        )
        common_env = {"TABLE_NAME": table.table_name}

        # ---------- Scraper ----------
        scraper = lambda_.Function(
            self,
            "Scraper",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="unialert.handlers.scraper_handler",
            code=code,
            memory_size=256,
            timeout=Duration.minutes(2),
            environment={**common_env, "QUEUE_URL": queue.queue_url},
            log_group=logs.LogGroup(
                self, "ScraperLogs", retention=logs.RetentionDays.TWO_WEEKS, removal_policy=RemovalPolicy.DESTROY
            ),
        )
        table.grant_read_write_data(scraper)
        queue.grant_send_messages(scraper)

        events.Rule(
            self,
            "Schedule",
            schedule=events.Schedule.rate(Duration.minutes(schedule_minutes)),
            targets=[targets.LambdaFunction(scraper, retry_attempts=0)],  # next tick is the retry
        )

        # ---------- Notifier ----------
        notifier_env = {**common_env, "TELEGRAM_TOKEN_PARAM": token_param_name, "TELEGRAM_CHAT_ID": str(chat_id)}
        if bedrock_model_id:
            notifier_env["BEDROCK_MODEL_ID"] = bedrock_model_id

        notifier = lambda_.Function(
            self,
            "Notifier",
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.ARM_64,
            handler="unialert.handlers.notifier_handler",
            code=code,
            memory_size=256,
            timeout=notifier_timeout,
            environment=notifier_env,
            log_group=logs.LogGroup(
                self, "NotifierLogs", retention=logs.RetentionDays.TWO_WEEKS, removal_policy=RemovalPolicy.DESTROY
            ),
        )
        table.grant_read_write_data(notifier)
        ssm.StringParameter.from_secure_string_parameter_attributes(
            self, "TelegramToken", parameter_name=token_param_name
        ).grant_read(notifier)
        if bedrock_model_id:
            notifier.add_to_role_policy(
                iam.PolicyStatement(actions=["bedrock:InvokeModel"], resources=["*"])  # narrow to model ARN in prod
            )
        notifier.add_event_source(
            sources.SqsEventSource(
                queue,
                batch_size=10,
                max_batching_window=Duration.seconds(5),
                report_batch_item_failures=True,  # retry only the failed messages
                max_concurrency=2,  # stay well under Telegram's rate limits
            )
        )

        # ---------- Alarms ----------
        topic = sns.Topic(self, "AlarmTopic")
        if alarm_email:
            topic.add_subscription(subs.EmailSubscription(alarm_email))
        action = cw_actions.SnsAction(topic)

        alarms = [
            cw.Alarm(
                self,
                "DLQNotEmpty",
                alarm_description="Notifications are failing permanently (bad chat id? bot removed?)",
                metric=dlq.metric_approximate_number_of_messages_visible(period=Duration.minutes(5)),
                threshold=0,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1,
            ),
            cw.Alarm(
                self,
                "ScrapeFailures",
                alarm_description="Scraping failed repeatedly in the last hour (site down or layout changed)",
                metric=cw.Metric(
                    namespace=NAMESPACE, metric_name="ScrapeFailure", statistic="Sum", period=Duration.hours(1)
                ),
                threshold=3,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self,
                "AnomalySuppressed",
                alarm_description="A page produced too many new notices at once and they were suppressed",
                metric=cw.Metric(
                    namespace=NAMESPACE, metric_name="AnomalySuppressed", statistic="Sum", period=Duration.minutes(15)
                ),
                threshold=0,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self,
                "LambdaErrors",
                alarm_description="Unhandled errors in the scraper or notifier",
                metric=cw.MathExpression(
                    expression="s + n",
                    using_metrics={
                        "s": scraper.metric_errors(period=Duration.minutes(15)),
                        "n": notifier.metric_errors(period=Duration.minutes(15)),
                    },
                    period=Duration.minutes(15),
                ),
                threshold=0,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
                evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
        ]
        for alarm in alarms:
            alarm.add_alarm_action(action)

        # ---------- Dashboard ----------
        def m(name: str, stat: str = "Sum") -> cw.Metric:
            return cw.Metric(namespace=NAMESPACE, metric_name=name, statistic=stat, period=Duration.hours(1))

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="UniAlert")
        dashboard.add_widgets(
            cw.GraphWidget(title="Scrapes", left=[m("ScrapeSuccess"), m("ScrapeFailure")], width=12),
            cw.GraphWidget(
                title="Scrape latency (ms)", left=[m("ScrapeLatency", "p90"), m("ScrapeLatency", "Average")], width=12
            ),
            cw.GraphWidget(
                title="Notifications", left=[m("NewNotices"), m("NotificationSent"), m("DuplicateSkipped")], width=12
            ),
            cw.GraphWidget(title="Classifier", left=[m("ClassifierLLMSuccess"), m("ClassifierFallback")], width=12),
            cw.AlarmStatusWidget(title="Alarms", alarms=alarms, width=24),
        )

        CfnOutput(self, "TableName", value=table.table_name)
        CfnOutput(self, "QueueUrl", value=queue.queue_url)
        CfnOutput(self, "ScraperFunction", value=scraper.function_name)
        CfnOutput(self, "AlarmTopicArn", value=topic.topic_arn)

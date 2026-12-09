import { ArnFormat, Duration, Stack } from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import { Construct } from 'constructs';
import { CaseInsightsConfig, metricsNamespace } from '../config';
import { retainedIn } from './storage';

interface ObservabilityProps {
  readonly config: CaseInsightsConfig;
  readonly functions: lambda.IFunction[];
  readonly queues: sqs.IQueue[];
  readonly workflow: sfn.StateMachine;
}

export class Observability extends Construct {
  readonly topic: sns.Topic;
  readonly dashboard: cw.Dashboard;

  constructor(scope: Construct, id: string, props: ObservabilityProps) {
    super(scope, id);
    const { config, functions, queues, workflow } = props;
    const stack = Stack.of(this);
    const notificationsKey = new kms.Key(this, 'AlarmKey', {
      alias: `alias/case-insights-alarms-${config.uniqueId}`,
      enableKeyRotation: true, removalPolicy: retainedIn(config), pendingWindow: Duration.days(30),
    });
    // SNS uses the publishing CloudWatch service principal for encrypted alarm messages.
    // Its KMS permissions are confined to this separate key; it has no access to the case data key.
    notificationsKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
      actions: ['kms:GenerateDataKey*', 'kms:Decrypt'],
      resources: ['*'],
    }));
    this.topic = new sns.Topic(this, 'Alarms', {
      topicName: `CaseInsights-Alarms-${config.uniqueId}`, masterKey: notificationsKey, enforceSSL: true,
    });
    this.topic.applyRemovalPolicy(retainedIn(config));
    const alarmArn = stack.formatArn({
      service: 'cloudwatch', resource: 'alarm', resourceName: `CaseInsights-*-${config.uniqueId}`, arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    this.topic.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
      actions: ['sns:Publish'], resources: [this.topic.topicArn],
      conditions: { StringEquals: { 'aws:SourceAccount': stack.account }, ArnLike: { 'aws:SourceArn': alarmArn } },
    }));
    if (config.alarmEmail) this.topic.addSubscription(new subscriptions.EmailSubscription(config.alarmEmail));
    this.dashboard = new cw.Dashboard(this, 'Dashboard', { dashboardName: `CaseInsights-${config.uniqueId}` });
    const period = Duration.minutes(5);
    const metric = (metricName: string, statistic = 'Sum', metricPeriod = period): cw.Metric => new cw.Metric({
      namespace: metricsNamespace(config), metricName, statistic, period: metricPeriod,
    });
    const alarm = (name: string, signal: cw.IMetric, description: string): void => {
      new cw.Alarm(this, name, {
        alarmName: `CaseInsights-${name}-${config.uniqueId}`, alarmDescription: description, metric: signal,
        threshold: 1, evaluationPeriods: 1, treatMissingData: cw.TreatMissingData.NOT_BREACHING,
      }).addAlarmAction(new actions.SnsAction(this.topic));
    };
    functions.forEach((fn, index) => alarm(`LambdaErrors${index + 1}`, fn.metricErrors({ period }), `Lambda errors: ${fn.functionName}`));
    alarm('ExecutionFailed', workflow.metricFailed({ period }), 'A case workflow failed. Check WorkflowDlq and HandleFailure.');
    alarm('ExecutionTimedOut', workflow.metricTimedOut({ period }), 'A case workflow exceeded its deadline.');
    alarm('ExecutionAborted', workflow.metricAborted({ period }), 'A case workflow was stopped before completion.');
    alarm('CleanupErrors', metric('CleanupErrors'), 'Cleanup recorded errors. Inspect cleanup logs and retry safely.');
    const depth = queues.map((queue, index) => {
      const queueDepth = queue.metricApproximateNumberOfMessagesVisible({ statistic: 'Maximum', period });
      alarm(`DeadLetterQueue${index + 1}`, queueDepth, `Messages await investigation or redrive: ${queue.queueName}`);
      return queueDepth.with({ label: queue.queueName });
    });
    new cw.Alarm(this, 'DiscoveryMissing', {
      alarmName: `CaseInsights-DiscoveryMissing-${config.uniqueId}`,
      alarmDescription: 'No successful account manifest write in the last 25 hours. This metric does not imply end-to-end processing completion.',
      metric: metric('DiscoveryCompleted', 'Sum', Duration.hours(1)),
      threshold: 1, evaluationPeriods: 25, datapointsToAlarm: 25,
      comparisonOperator: cw.ComparisonOperator.LESS_THAN_THRESHOLD,
      treatMissingData: cw.TreatMissingData.BREACHING,
    }).addAlarmAction(new actions.SnsAction(this.topic));

    const outcomes = {
      succeeded: workflow.metricSucceeded({ statistic: 'Sum', period }),
      failed: workflow.metricFailed({ statistic: 'Sum', period }),
      timedout: workflow.metricTimedOut({ statistic: 'Sum', period }),
      aborted: workflow.metricAborted({ statistic: 'Sum', period }),
    };
    const successRate = new cw.MathExpression({
      expression: '100 * succeeded / (succeeded + failed + timedout + aborted)',
      usingMetrics: outcomes, period, label: 'Success rate (%)',
    });
    this.dashboard.addWidgets(
      new cw.GraphWidget({ title: 'Accounts', left: ['AccountsDiscovered', 'AccountsSkipped'].map((name) => metric(name)) }),
      new cw.GraphWidget({ title: 'Cases', left: ['CasesRetrieved', 'CasesProcessed', 'CasesFailed'].map((name) => metric(name)) }),
    );
    this.dashboard.addWidgets(
      new cw.GraphWidget({
        title: 'Bedrock', left: ['BedrockInputTokens', 'BedrockOutputTokens', 'BedrockThrottles'].map((name) => metric(name)),
        right: [metric('BedrockLatency', 'p95')],
      }),
      new cw.GraphWidget({ title: 'Case workflow', left: Object.values(outcomes), right: [successRate] }),
    );
    this.dashboard.addWidgets(
      new cw.GraphWidget({ title: 'Dead letter queue depth', left: depth }),
      new cw.GraphWidget({ title: 'Cleanup and discovery', left: ['CleanupDeletedCases', 'CleanupErrors', 'DiscoveryCompleted'].map((name) => metric(name)) }),
    );
  }
}

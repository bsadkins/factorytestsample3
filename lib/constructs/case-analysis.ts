import { ArnFormat, Duration, Stack } from 'aws-cdk-lib';
import * as events from 'aws-cdk-lib/aws-events';
import * as eventTargets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { SqsEventSource } from 'aws-cdk-lib/aws-lambda-event-sources';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import * as sfn from 'aws-cdk-lib/aws-stepfunctions';
import * as tasks from 'aws-cdk-lib/aws-stepfunctions-tasks';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { grantBedrockModel } from './bedrock';
import {
  analyzedCasePaths, dailySchedule, grantLedger, grantListCases, grantObjects, grantQueueSend, PipelineProps, rawCasePaths,
} from './pipeline-shared';
import { PythonLambda } from './python';
import { queuePair, retainedIn, secureQueue } from './storage';

interface CaseAnalysisProps extends PipelineProps {
  readonly promptLayer: lambda.ILayerVersion;
}

export class CaseAnalysis extends Construct {
  readonly summaryQueue: sqs.IQueue;
  readonly failureQueue: sqs.IQueue;
  readonly deadLetters: sqs.IQueue[];
  readonly workflow: sfn.StateMachine;
  readonly functions: lambda.Function[];
  readonly cleanup: lambda.Function;

  constructor(scope: Construct, id: string, props: CaseAnalysisProps) {
    super(scope, id);
    const { config, key, commonLayer, promptLayer, rawBucket, processedBucket, ledger } = props;
    const stack = Stack.of(this);
    const workflowName = `CaseAnalysis-${config.uniqueId}`;
    const workflowArn = stack.formatArn({
      service: 'states', resource: 'stateMachine', resourceName: workflowName, arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    const startTimeout = Duration.seconds(60);
    const summary = queuePair(this, 'Summary', config, key, startTimeout);
    const failed = secureQueue(this, 'WorkflowDlq', config, key);
    NagSuppressions.addResourceSuppressions(failed, [{
      id: 'AwsSolutions-SQS3',
      reason: 'Terminal workflow DLQ written directly by HandleFailure; an operator redrives case references with a new attempt.',
    }]);
    const cleanupDlq = secureQueue(this, 'CleanupDlq', config, key);
    const statusDeliveryDlq = secureQueue(this, 'WorkflowStatusDeliveryDlq', config, key);
    this.summaryQueue = summary.queue;
    this.failureQueue = failed;
    this.deadLetters = [summary.dlq, failed, cleanupDlq, statusDeliveryDlq];
    const base = {
      RAW_BUCKET: rawBucket.bucketName,
      PROCESSED_BUCKET: processedBucket.bucketName,
      IDEMPOTENCY_TABLE_NAME: ledger.tableName,
    };
    const bedrockEnv = {
      ...base, BEDROCK_MODEL_ID: config.bedrockModelId, BEDROCK_MAX_TOKENS: `${config.bedrockMaxTokens}`,
    };
    const slotCount = (index: number) => Math.floor(config.bedrockMaxConcurrency / 3)
      + (index < config.bedrockMaxConcurrency % 3 ? 1 : 0);
    const bedrockStages = [
      ['CaseSummary', 'case_summary'], ['RCAAnalysis', 'rca_analysis'], ['LifecycleAnalysis', 'lifecycle_analysis'],
    ] as const;
    const analyzers = bedrockStages.map(([stage, directory], index) => {
      const fn = new PythonLambda(this, stage, {
        config, key, commonLayer, promptLayer, directory,
        functionName: `Lambda-${stage}-${config.uniqueId}`, timeout: Duration.minutes(3),
        reservedConcurrentExecutions: slotCount(index), environment: bedrockEnv,
      });
      grantBedrockModel(this, fn.role, config);
      grantLedger(fn.role, ledger, 'bedrock');
      grantObjects(fn.role, key, rawBucket, ['GetObject', 'PutObject'], analyzedCasePaths);
      grantObjects(fn.role, key, processedBucket, ['GetObject'], rawCasePaths);
      grantListCases(fn.role, rawBucket, true);
      grantListCases(fn.role, processedBucket, true);
      return fn;
    });
    const update = new PythonLambda(this, 'Publish', {
      config, key, commonLayer, promptLayer, directory: 'update_case_metadata',
      functionName: `Lambda-UpdateCaseMetadata-${config.uniqueId}`, timeout: Duration.minutes(2),
      environment: { ...base, BEDROCK_MODEL_ID: config.bedrockModelId },
    });
    grantLedger(update.role, ledger);
    grantObjects(update.role, key, rawBucket, ['GetObject'], analyzedCasePaths);
    grantObjects(update.role, key, processedBucket, ['GetObject', 'PutObject'], rawCasePaths);
    grantListCases(update.role, processedBucket, true);

    const failure = new PythonLambda(this, 'Failure', {
      config, key, commonLayer, directory: 'handle_failure', functionName: `Lambda-HandleFailure-${config.uniqueId}`,
      environment: { ...base, FAILURE_QUEUE_URL: failed.queueUrl, STATE_MACHINE_ARN: workflowArn }, deadLetterQueue: statusDeliveryDlq,
    });
    grantLedger(failure.role, ledger);
    grantObjects(failure.role, key, processedBucket, ['GetObject'], rawCasePaths);
    grantListCases(failure.role, processedBucket, true);
    grantQueueSend(failure.role, failed);

    const invoke = (stage: string, fn: lambda.IFunction) => new tasks.LambdaInvoke(this, `${stage}Task`, {
      stateName: stage, lambdaFunction: fn, payloadResponseOnly: true, retryOnServiceExceptions: false,
    });
    const fail = new sfn.Fail(this, 'CaseFailed', { error: 'CaseAnalysisFailed', cause: 'Inspect workflow, failure queue and alarms.' });
    const failureDelivery = new sfn.Fail(this, 'FailureDeliveryFailed', {
      error: 'FailureDeliveryFailed', cause: 'Inspect HandleFailure and redrive the failed workflow from Step Functions.',
    });
    const retry = (task: tasks.LambdaInvoke): void => {
      task.addRetry({
        errors: [
          'BedrockThrottled', 'BedrockUnavailable', 'ThrottlingException', 'ServiceUnavailable',
          'Lambda.ServiceException', 'Lambda.AWSLambdaException', 'Lambda.SdkClientException', 'Lambda.TooManyRequestsException',
        ],
        interval: Duration.seconds(5), maxAttempts: 10, backoffRate: 2,
        maxDelay: Duration.minutes(5), jitterStrategy: sfn.JitterType.FULL,
      });
    };
    const handler = invoke('HandleFailure', failure.fn);
    retry(handler);
    handler.addCatch(failureDelivery);
    handler.next(fail);
    const summaryFn = analyzers[0];
    const rcaFn = analyzers[1];
    const lifecycleFn = analyzers[2];
    if (!summaryFn || !rcaFn || !lifecycleFn) throw new Error('Three Bedrock analysis stages are required');
    const summarize = invoke('CaseSummary', summaryFn.fn);
    const classifyRca = invoke('RCAAnalysis', rcaFn.fn);
    const classifyLifecycle = invoke('LifecycleAnalysis', lifecycleFn.fn);
    const publish = invoke('UpdateCaseMetadata', update.fn);
    for (const task of [summarize, classifyRca, classifyLifecycle, publish]) {
      retry(task);
      task.addCatch(handler, { resultPath: '$.failure' });
    }
    const executionLogs = new logs.LogGroup(this, 'ExecutionLogs', {
      logGroupName: `/case-insights/${config.uniqueId}/workflow`,
      encryptionKey: key, retention: config.logRetentionDays, removalPolicy: retainedIn(config),
    });
    this.workflow = new sfn.StateMachine(this, 'Workflow', {
      stateMachineName: workflowName, stateMachineType: sfn.StateMachineType.STANDARD,
      definitionBody: sfn.DefinitionBody.fromChainable(summarize.next(classifyRca).next(classifyLifecycle).next(publish)),
      timeout: Duration.hours(2), tracingEnabled: true,
      logs: { destination: executionLogs, level: sfn.LogLevel.ALL, includeExecutionData: false },
      encryptionConfiguration: new sfn.CustomerManagedEncryptionConfiguration(key),
      removalPolicy: retainedIn(config),
    });
    NagSuppressions.addResourceSuppressions(this.workflow.role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'Step Functions log delivery and X-Ray require global resources. The Lambda integration wildcard covers only published versions or aliases of the individually scoped Lambda functions.',
      appliesTo: ['Resource::*', { regex: '/^Resource::<Analysis(CaseSummary|RCAAnalysis|LifecycleAnalysis|Publish|Failure)Function[A-F0-9]+\\.Arn>:\\*$/' }],
    }], true);

    const statusQueueArn = stack.formatArn({
      service: 'sqs', resource: `CaseInsights-WorkflowStatusDeliveryDlq-${config.uniqueId}`,
    });
    key.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal('events.amazonaws.com')],
      actions: ['kms:Decrypt', 'kms:GenerateDataKey'], resources: ['*'],
      conditions: { StringEquals: {
        'kms:ViaService': `sqs.${stack.region}.${stack.urlSuffix}`,
        'kms:EncryptionContext:aws:sqs:arn': statusQueueArn,
      } },
    }));
    const executionArn = stack.formatArn({
      service: 'states', resource: 'execution', resourceName: `${workflowName}:*`,
      arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    failure.role.addToPolicy(new iam.PolicyStatement({
      actions: ['states:DescribeExecution'], resources: [executionArn],
    }));
    failure.role.addToPolicy(new iam.PolicyStatement({
      actions: ['kms:Decrypt'], resources: [key.keyArn],
      conditions: { StringEquals: {
        'kms:ViaService': `states.${stack.region}.${stack.urlSuffix}`,
        'kms:EncryptionContext:aws:states:stateMachineArn': workflowArn,
      } },
    }));
    NagSuppressions.addResourceSuppressions(failure.role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'The timeout/abort handler needs DescribeExecution for reference payload recovery when EventBridge omits it. All executions are scoped to this one workflow.',
      appliesTo: [{ regex: '/^Resource::arn:.*:states:.*:execution:CaseAnalysis-[a-z0-9-]+:\\*$/' }],
    }], true);
    const terminal = new events.Rule(this, 'TerminalWorkflowEvents', {
      ruleName: `CaseInsights-WorkflowTerminal-${config.uniqueId}`,
      eventPattern: {
        source: ['aws.states'], account: [config.managementAccountId],
        detailType: ['Step Functions Execution Status Change'],
        detail: { stateMachineArn: [this.workflow.stateMachineArn], status: ['ABORTED', 'TIMED_OUT'] },
      },
    });
    terminal.addTarget(new eventTargets.LambdaFunction(failure.fn, {
      deadLetterQueue: statusDeliveryDlq, retryAttempts: 4, maxEventAge: Duration.hours(1),
    }));

    const start = new PythonLambda(this, 'StartExecution', {
      config, key, commonLayer, directory: 'start_step_function', functionName: `Lambda-StartStepFunction-${config.uniqueId}`,
      timeout: startTimeout, reservedConcurrentExecutions: config.bedrockMaxConcurrency,
      environment: { ...base, STATE_MACHINE_ARN: this.workflow.stateMachineArn },
    });
    start.fn.addEventSource(new SqsEventSource(summary.queue, {
      batchSize: 1, reportBatchItemFailures: true, maxConcurrency: config.bedrockMaxConcurrency,
    }));
    this.workflow.grantStartExecution(start.role);
    grantLedger(start.role, ledger, 'powertools');
    grantObjects(start.role, key, processedBucket, ['GetObject'], rawCasePaths);
    grantListCases(start.role, processedBucket, true);
    const cleanup = new PythonLambda(this, 'CleanupFunction', {
      config, key, commonLayer, directory: 'case_cleanup', functionName: `Lambda-CaseCleanup-${config.uniqueId}`,
      timeout: Duration.minutes(10), deadLetterQueue: cleanupDlq,
      environment: { ...base, CLEANUP_MIN_AGE_DAYS: `${config.cleanupMinAgeDays}` },
    });
    this.cleanup = cleanup.fn;
    grantLedger(cleanup.role, ledger);
    grantObjects(cleanup.role, key, rawBucket, ['DeleteObject'], rawCasePaths);
    grantObjects(cleanup.role, key, processedBucket, ['GetObject'], rawCasePaths);
    grantListCases(cleanup.role, rawBucket);
    grantListCases(cleanup.role, processedBucket, true);
    dailySchedule(this, 'Cleanup', config, config.schedules.cleanup, cleanup.fn, cleanupDlq);
    this.functions = [...analyzers.map((item) => item.fn), update.fn, failure.fn, start.fn, cleanup.fn];
  }
}

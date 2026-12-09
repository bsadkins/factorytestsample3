import { ArnFormat, Stack } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as scheduler from 'aws-cdk-lib/aws-scheduler';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { caseRoleName, CaseInsightsConfig } from '../config';

export interface PipelineProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly commonLayer: lambda.ILayerVersion;
  readonly rawBucket: s3.IBucket;
  readonly processedBucket: s3.IBucket;
  readonly ledger: dynamodb.ITable;
}

export const memberReaderStages = ['case_retrieval', 'case_annotation'] as const;

export function grantSupportAssume(role: iam.Role, config: CaseInsightsConfig): void {
  const arn = Stack.of(role).formatArn({
    service: 'iam', region: '', account: '*', resource: 'role', resourceName: caseRoleName(config),
    arnFormat: ArnFormat.SLASH_RESOURCE_NAME,
  });
  role.addToPolicy(new iam.PolicyStatement({
    actions: ['sts:AssumeRole'],
    resources: [arn],
    conditions: { StringEquals: { 'aws:ResourceOrgID': config.orgId } },
  }));
  NagSuppressions.addResourceSuppressions(role, [{
    id: 'AwsSolutions-IAM5',
    reason: 'Member account IDs are discovered at runtime; role name and the resource’s AWS Organization are fixed.',
    appliesTo: [{ regex: '/^Resource::arn:.*:iam::\\*:role\\/Support-Case-Analysis-Role-.*$/' }],
  }], true);
}

export function grantLedger(role: iam.Role, ledger: dynamodb.ITable, mode: 'readWrite' | 'bedrock' | 'powertools' = 'readWrite'): void {
  const actions = ['dynamodb:GetItem', 'dynamodb:PutItem'];
  if (mode === 'powertools') actions.push('dynamodb:DeleteItem', 'dynamodb:UpdateItem');
  ledger.grant(role, ...actions);
  if (mode === 'bedrock') role.addToPolicy(new iam.PolicyStatement({
    actions: ['dynamodb:DeleteItem'], resources: [ledger.tableArn],
    conditions: { 'ForAllValues:StringLike': { 'dynamodb:LeadingKeys': ['model:*'] } },
  }));
}

export function grantObjects(role: iam.Role, key: kms.IKey, bucket: s3.IBucket,
  actions: string[], paths: string[]): void {
  role.addToPolicy(new iam.PolicyStatement({
    actions: actions.map((action) => `s3:${action}`),
    resources: paths.map((path) => bucket.arnForObjects(path)),
  }));
  const kmsActions: string[] = [];
  if (actions.some((action) => action.startsWith('Get') || action === 'PutObject')) kmsActions.push('kms:Decrypt');
  if (actions.includes('PutObject')) kmsActions.push('kms:GenerateDataKey');
  if (kmsActions.length > 0) {
    const stack = Stack.of(role);
    role.addToPolicy(new iam.PolicyStatement({
      actions: kmsActions,
      resources: [key.keyArn],
      conditions: {
        StringEquals: {
          'kms:ViaService': `s3.${stack.region}.${stack.urlSuffix}`,
          // Bucket keys use bucket ARN rather than object ARN as encryption context.
          'kms:EncryptionContext:aws:s3:arn': bucket.bucketArn,
        },
      },
    }));
  }
  if (paths.some((path) => path.includes('*'))) {
    NagSuppressions.addResourceSuppressions(role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'Case and account keys are discovered at runtime; object permissions are restricted to per-account case paths or internal workflow staging.',
      appliesTo: [{ regex: '/^Resource::.*\\/(account_number=|_analysis\\/).*\\*.*$/' }],
    }], true);
  }
}

export const rawCasePaths = ['account_number=*'];
export const analyzedCasePaths = [...rawCasePaths, '_analysis/*'];

export function grantListCases(role: iam.Role, bucket: s3.IBucket, forMissingHead = false): void {
  role.addToPolicy(new iam.PolicyStatement({
    actions: ['s3:ListBucket'],
    resources: [bucket.bucketArn],
    // S3 cannot return 404 for a missing HeadObject unless ListBucket applies without a prefix.
    conditions: forMissingHead ? undefined : { StringLike: { 's3:prefix': ['account_number=*'] } },
  }));
}

export function grantQueueSend(role: iam.Role, queue: sqs.IQueue): iam.Grant {
  const grant = queue.grant(role, 'sqs:SendMessage');
  if (queue.encryptionMasterKey) {
    const stack = Stack.of(role);
    role.addToPolicy(new iam.PolicyStatement({
      actions: ['kms:Decrypt', 'kms:GenerateDataKey'], resources: [queue.encryptionMasterKey.keyArn],
      conditions: { StringEquals: {
        'kms:ViaService': `sqs.${stack.region}.${stack.urlSuffix}`,
        'kms:EncryptionContext:aws:sqs:arn': queue.queueArn,
      } },
    }));
  }
  return grant;
}

export function dailySchedule(scope: Construct, id: string, config: CaseInsightsConfig, cron: string,
  fn: lambda.IFunction, dlq: sqs.IQueue): void {
  const stack = Stack.of(scope);
  const scheduleGroup = new scheduler.ScheduleGroup(scope, `${id}Group`, {
    scheduleGroupName: `CaseInsights-${id}-${config.uniqueId}`,
  });
  const role = new iam.Role(scope, `${id}Role`, {
    roleName: `CaseInsights-Scheduler-${id}-${config.uniqueId}`,
    assumedBy: new iam.ServicePrincipal('scheduler.amazonaws.com', {
      conditions: { StringEquals: { 'aws:SourceAccount': stack.account }, ArnEquals: { 'aws:SourceArn': scheduleGroup.scheduleGroupArn } },
    }),
  });
  role.addToPolicy(new iam.PolicyStatement({ actions: ['lambda:InvokeFunction'], resources: [fn.functionArn] }));
  const deadLetterGrant = grantQueueSend(role, dlq);
  const schedule = new scheduler.Schedule(scope, id, {
    scheduleName: `CaseInsights-${id}-${config.uniqueId}`,
    scheduleGroup,
    schedule: scheduler.ScheduleExpression.expression(cron),
    target: {
      bind: () => ({
        role, arn: fn.functionArn, deadLetterConfig: { arn: dlq.queueArn },
        retryPolicy: { maximumRetryAttempts: 3, maximumEventAgeInSeconds: 7200 },
      }),
    },
  });
  deadLetterGrant.applyBefore(schedule);
}

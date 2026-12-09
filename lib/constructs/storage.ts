import { ArnFormat, CfnResource, Duration, RemovalPolicy, Stack } from 'aws-cdk-lib';
import * as dynamodb from 'aws-cdk-lib/aws-dynamodb';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';

export const retainedIn = (config: CaseInsightsConfig): RemovalPolicy =>
  config.environment === 'prod' ? RemovalPolicy.RETAIN : RemovalPolicy.DESTROY;

export const bucketName = (config: CaseInsightsConfig, label: string): string =>
  `ci-${label}-${config.uniqueId}-${config.managementAccountId}-${config.region}`;

export type StorageBucketProps = {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly accessLogsBucket: s3.IBucket;
  readonly label: string;
  readonly lifecycleRules?: s3.LifecycleRule[];
};

export function dataBucket(scope: Construct, id: string, props: StorageBucketProps): s3.Bucket {
  const { config, key, accessLogsBucket, label, lifecycleRules } = props;
  const name = bucketName(config, label);
  // The logging destination policy is declared in Core using deterministic source ARNs.
  // Updating it from a dependent stack would create a dependency cycle.
  const bucket = new s3.Bucket(scope, id, {
    bucketName: name,
    blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
    objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
    enforceSSL: true,
    versioned: true,
    encryption: s3.BucketEncryption.KMS,
    encryptionKey: key,
    bucketKeyEnabled: true,
    removalPolicy: retainedIn(config),
    autoDeleteObjects: config.environment === 'dev',
    lifecycleRules,
  });
  const resource = bucket.node.defaultChild as s3.CfnBucket;
  resource.loggingConfiguration = {
    destinationBucketName: accessLogsBucket.bucketName,
    logFilePrefix: `${label}/`,
  };
  const policy = accessLogsBucket.node.tryFindChild('Policy');
  if (policy && Stack.of(policy) === Stack.of(bucket)) bucket.node.addDependency(policy);
  if (config.environment === 'dev') configureEmptyBucketProvider(bucket, config, key, label);
  return bucket;
}

function configureEmptyBucketProvider(bucket: s3.Bucket, config: CaseInsightsConfig, key: kms.IKey, label: string): void {
  const stack = Stack.of(bucket);
  const provider = stack.node.findChild('Custom::S3AutoDeleteObjectsCustomResourceProvider');
  if (!provider.node.tryFindChild('EncryptedLogs')) {
    const logGroup = new logs.LogGroup(provider, 'EncryptedLogs', {
      logGroupName: `/case-insights/${config.uniqueId}/cdk/s3-empty-${label}`,
      encryptionKey: key,
      retention: config.logRetentionDays,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const handler = provider.node.findChild('Handler') as CfnResource;
    const role = provider.node.findChild('Role') as CfnResource;
    handler.addPropertyOverride('LoggingConfig.LogGroup', logGroup.logGroupName);
    role.addPropertyDeletionOverride('ManagedPolicyArns');
    role.addPropertyOverride('Policies', [{
      PolicyName: 'WriteProviderLogs',
      PolicyDocument: {
        Version: '2012-10-17',
        Statement: [{
          Effect: 'Allow', Action: ['logs:CreateLogStream', 'logs:PutLogEvents'],
          Resource: stack.formatArn({
            service: 'logs', resource: 'log-group', resourceName: `${logGroup.logGroupName}:log-stream:*`,
            arnFormat: ArnFormat.COLON_RESOURCE_NAME,
          }),
        }],
      },
    }]);
    NagSuppressions.addResourceSuppressions(handler, [{
      id: 'AwsSolutions-L1',
      reason: 'CDK owns the runtime of the dev-only auto-delete custom resource provider.',
    }]);
    NagSuppressions.addResourceSuppressions(role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'Only this provider log group is permitted; log stream names are generated dynamically.',
      appliesTo: [{ regex: '/^Resource::arn:.*:log-group:.*:log-stream:\\*$/' }],
    }]);
  }
}

export class CaseStorage extends Construct {
  readonly dataKey: kms.Key;
  readonly accessLogBucket: s3.Bucket;
  readonly accountListBucket: s3.Bucket;
  readonly rawBucket: s3.Bucket;
  readonly processedBucket: s3.Bucket;
  readonly ledger: dynamodb.Table;

  constructor(scope: Construct, id: string, config: CaseInsightsConfig) {
    super(scope, id);
    const stack = Stack.of(this);
    const removalPolicy = retainedIn(config);
    this.dataKey = new kms.Key(this, 'Key', {
      alias: `alias/case-insights-${config.uniqueId}`,
      enableKeyRotation: true,
      removalPolicy,
      pendingWindow: Duration.days(30),
    });
    const logArn = stack.formatArn({
      service: 'logs', resource: 'log-group', resourceName: `/case-insights/${config.uniqueId}/*`,
      arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    this.dataKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal(`logs.${stack.region}.${stack.urlSuffix}`)],
      actions: ['kms:Encrypt', 'kms:Decrypt', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:DescribeKey'],
      resources: ['*'],
      conditions: { ArnLike: { 'kms:EncryptionContext:aws:logs:arn': logArn } },
    }));
    this.accessLogBucket = new s3.Bucket(this, 'AccessLogs', {
      bucketName: bucketName(config, 'access-logs'),
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      enforceSSL: true,
      versioned: true,
      // S3 server access log delivery requires SSE-S3 as the destination default.
      encryption: s3.BucketEncryption.S3_MANAGED,
      removalPolicy,
      autoDeleteObjects: config.environment === 'dev',
      lifecycleRules: [{
        expiration: Duration.days(config.logRetentionDays),
        noncurrentVersionExpiration: Duration.days(config.logRetentionDays),
      }],
    });
    if (config.environment === 'dev') configureEmptyBucketProvider(this.accessLogBucket, config, this.dataKey, 'access-logs');
    NagSuppressions.addResourceSuppressions(this.accessLogBucket, [{
      id: 'AwsSolutions-S1',
      reason: 'This bucket is the dedicated S3 server access logging destination. Logging it would recurse.',
    }]);
    const labels = ['account-list', 'case-raw', 'case-processed'];
    if (config.enableAnalytics) labels.push('athena-results');
    for (const label of labels) {
      this.accessLogBucket.addToResourcePolicy(new iam.PolicyStatement({
        principals: [new iam.ServicePrincipal('logging.s3.amazonaws.com')],
        actions: ['s3:PutObject'],
        resources: [this.accessLogBucket.arnForObjects(`${label}/*`)],
        conditions: {
          StringEquals: { 'aws:SourceAccount': config.managementAccountId },
          ArnEquals: {
            'aws:SourceArn': stack.formatArn({ service: 's3', region: '', account: '', resource: bucketName(config, label) }),
          },
        },
      }));
    }
    const make = (name: string, label: string, lifecycleRules: s3.LifecycleRule[]) =>
      dataBucket(this, name, { config, key: this.dataKey, accessLogsBucket: this.accessLogBucket, label, lifecycleRules });
    this.accountListBucket = make('Accounts', 'account-list', [{
      noncurrentVersionExpiration: Duration.days(config.rawRetentionDays),
    }]);
    this.rawBucket = make('Raw', 'case-raw', [{
      expiration: Duration.days(config.rawRetentionDays),
      noncurrentVersionExpiration: Duration.days(config.rawRetentionDays),
      abortIncompleteMultipartUploadAfter: Duration.days(1),
    }]);
    this.processedBucket = make('Processed', 'case-processed', [{
      transitions: [{ storageClass: s3.StorageClass.INFREQUENT_ACCESS, transitionAfter: Duration.days(30) }],
      noncurrentVersionTransitions: [{ storageClass: s3.StorageClass.INFREQUENT_ACCESS, transitionAfter: Duration.days(30) }],
    }]);
    // The S3 default minimum is 128 KiB. Allow smaller JSON objects to transition.
    (this.processedBucket.node.defaultChild as s3.CfnBucket)
      .addPropertyOverride('LifecycleConfiguration.Rules.0.ObjectSizeGreaterThan', '0');
    this.ledger = new dynamodb.Table(this, 'Ledger', {
      tableName: `CaseInsights-Ledger-${config.uniqueId}`,
      partitionKey: { name: 'id', type: dynamodb.AttributeType.STRING },
      timeToLiveAttribute: 'expiration',
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: this.dataKey,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
      deletionProtection: config.environment === 'prod',
      removalPolicy,
    });
  }
}

export function secureQueue(scope: Construct, id: string, config: CaseInsightsConfig, key: kms.IKey,
  options: sqs.QueueProps = {}): sqs.Queue {
  return new sqs.Queue(scope, id, {
    ...options,
    queueName: `CaseInsights-${id}-${config.uniqueId}`,
    encryption: sqs.QueueEncryption.KMS,
    encryptionMasterKey: key,
    enforceSSL: true,
    retentionPeriod: options.retentionPeriod ?? Duration.days(14),
    removalPolicy: retainedIn(config),
  });
}

export function queuePair(scope: Construct, id: string, config: CaseInsightsConfig, key: kms.IKey,
  consumerTimeout: Duration): { queue: sqs.Queue; dlq: sqs.Queue } {
  const dlq = secureQueue(scope, `${id}Dlq`, config, key);
  const queue = secureQueue(scope, id, config, key, {
    retentionPeriod: Duration.days(4),
    visibilityTimeout: Duration.seconds(6 * consumerTimeout.toSeconds()),
    deadLetterQueue: { queue: dlq, maxReceiveCount: config.maxReceiveCount },
  });
  return { queue, dlq };
}

import { ArnFormat, Duration, RemovalPolicy, Stack } from 'aws-cdk-lib';
import * as athena from 'aws-cdk-lib/aws-athena';
import * as glue from 'aws-cdk-lib/aws-glue';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { dataBucket } from './storage';

export const CASE_TABLE = 'case_summary';
export const CASE_CATALOG = 'AwsDataCatalog';

const columns = [
  'caseId', 'displayId', 'subject', 'serviceCode', 'categoryCode', 'severityCode', 'submittedBy',
  'timeCreated', 'Case_Retrieval_Date', 'Case_Summary', 'RCA_Category', 'RCA_Reason',
  'RCA_Retrieval_Date', 'Lifecycle_Category', 'Lifecycle_Reason', 'Lifecycle_Retrieval_Date',
  'Model_Id', 'Prompt_Version',
].map((name) => ({ name: name.toLowerCase(), type: 'string' }));

export interface AnalyticsProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly processedBucket: s3.IBucket;
  readonly accessLogsBucket: s3.IBucket;
}

export class Analytics extends Construct {
  public readonly databaseName: string;
  public readonly workGroupName: string;
  public readonly resultsBucket: s3.Bucket;
  public readonly tableName = CASE_TABLE;
  public readonly crawlerName: string;

  constructor(scope: Construct, id: string, props: AnalyticsProps) {
    super(scope, id);
    const { config, key, processedBucket, accessLogsBucket } = props;
    const stack = Stack.of(this);
    const retain = config.environment === 'prod';
    this.databaseName = `case_insights_${config.uniqueId.replace(/-/g, '_')}`;
    this.workGroupName = `CaseInsights-${config.uniqueId}`;
    this.crawlerName = `case-insights-partition-crawler-${config.uniqueId}`;
    this.resultsBucket = dataBucket(this, 'Results', {
      config, key, accessLogsBucket, label: 'athena-results',
      lifecycleRules: [{
        expiration: Duration.days(30),
        noncurrentVersionExpiration: Duration.days(30),
      }],
    });
    const database = new glue.CfnDatabase(this, 'CatalogDatabase', {
      catalogId: stack.account,
      databaseInput: { name: this.databaseName, description: 'Processed AWS Support case insights' },
    });
    const table = new glue.CfnTable(this, 'CaseTable', {
      catalogId: stack.account,
      databaseName: database.ref,
      tableInput: {
        name: this.tableName,
        tableType: 'EXTERNAL_TABLE',
        parameters: { EXTERNAL: 'TRUE', classification: 'json' },
        partitionKeys: [{ name: 'account_number', type: 'string' }, { name: 'case_number', type: 'string' }],
        storageDescriptor: {
          columns,
          location: processedBucket.s3UrlForObject(),
          inputFormat: 'org.apache.hadoop.mapred.TextInputFormat',
          outputFormat: 'org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat',
          serdeInfo: {
            serializationLibrary: 'org.openx.data.jsonserde.JsonSerDe',
            parameters: { 'case.insensitive': 'true', 'ignore.malformed.json': 'false' },
          },
        },
      },
    });
    const workGroup = new athena.CfnWorkGroup(this, 'Workgroup', {
      name: this.workGroupName,
      recursiveDeleteOption: !retain,
      state: 'ENABLED',
      workGroupConfiguration: {
        bytesScannedCutoffPerQuery: config.athenaBytesScannedCutoff,
        enforceWorkGroupConfiguration: true,
        publishCloudWatchMetricsEnabled: true,
        engineVersion: { selectedEngineVersion: 'Athena engine version 3' },
        resultConfiguration: {
          outputLocation: this.resultsBucket.s3UrlForObject('queries/'),
          expectedBucketOwner: stack.account,
          encryptionConfiguration: { encryptionOption: 'SSE_KMS', kmsKey: key.keyArn },
        },
      },
    });
    if (retain) {
      database.applyRemovalPolicy(RemovalPolicy.RETAIN);
      table.applyRemovalPolicy(RemovalPolicy.RETAIN);
      workGroup.applyRemovalPolicy(RemovalPolicy.RETAIN);
    }
    const crawlerRole = new iam.Role(this, 'CrawlerRole', {
      assumedBy: new iam.ServicePrincipal('glue.amazonaws.com'),
    });
    crawlerRole.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:GetBucketLocation', 's3:ListBucket'], resources: [processedBucket.bucketArn],
    }));
    crawlerRole.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:GetObject'], resources: [processedBucket.arnForObjects('account_number=*/case_number=*/data.json')],
    }));
    key.grantDecrypt(crawlerRole);
    const catalog = glueArn(stack, 'catalog');
    const databaseArn = glueArn(stack, 'database', this.databaseName);
    const tableArn = glueArn(stack, 'table', `${this.databaseName}/${this.tableName}`);
    crawlerRole.addToPolicy(new iam.PolicyStatement({
      actions: ['glue:GetDatabase', 'glue:GetTable', 'glue:GetPartitions', 'glue:BatchGetPartition',
        'glue:BatchCreatePartition', 'glue:BatchUpdatePartition', 'glue:CreatePartition', 'glue:UpdatePartition'],
      resources: [catalog, databaseArn, tableArn],
    }));

    // Glue chooses one shared name per account/Region. A retention custom
    // resource can configure a new or existing service group without claiming it.
    const crawlerLogGroup = '/aws-glue/crawlers';
    const crawlerLogRetention = new logs.LogRetention(this, 'CrawlerLogRetention', {
      logGroupName: crawlerLogGroup, retention: config.logRetentionDays, removalPolicy: RemovalPolicy.RETAIN,
    });
    const crawlerLogs = stack.formatArn({ service: 'logs', resource: 'log-group',
      resourceName: crawlerLogGroup, arnFormat: ArnFormat.COLON_RESOURCE_NAME });
    crawlerRole.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogGroup', 'logs:AssociateKmsKey'],
      resources: [crawlerLogs],
    }));
    crawlerRole.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [`${crawlerLogs}:log-stream:*`],
    }));
    const crawlerKey = new kms.Key(this, 'CrawlerLogKey', { enableKeyRotation: true,
      removalPolicy: retain ? RemovalPolicy.RETAIN : RemovalPolicy.DESTROY });
    crawlerKey.grantEncryptDecrypt(crawlerRole);
    crawlerKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal(`logs.${stack.region}.${stack.urlSuffix}`)],
      actions: ['kms:Encrypt', 'kms:Decrypt', 'kms:ReEncrypt*', 'kms:GenerateDataKey*', 'kms:DescribeKey'],
      resources: ['*'],
      conditions: { ArnEquals: { 'kms:EncryptionContext:aws:logs:arn': crawlerLogs } },
    }));
    const security = new glue.CfnSecurityConfiguration(this, 'CrawlerSecurity', {
      name: `CaseInsights-Crawler-${config.uniqueId}`,
      encryptionConfiguration: { cloudWatchEncryption: {
        cloudWatchEncryptionMode: 'SSE-KMS', kmsKeyArn: crawlerKey.keyArn,
      } },
    });
    const crawler = new glue.CfnCrawler(this, 'PartitionCrawler', {
      name: this.crawlerName,
      role: crawlerRole.roleArn,
      crawlerSecurityConfiguration: security.ref,
      databaseName: database.ref,
      targets: { catalogTargets: [{ databaseName: this.databaseName, tables: [this.tableName] }] },
      schedule: { scheduleExpression: config.schedules.crawler },
      schemaChangePolicy: { updateBehavior: 'LOG', deleteBehavior: 'LOG' },
      configuration: JSON.stringify({
        Version: 1, CrawlerOutput: { Partitions: { AddOrUpdateBehavior: 'InheritFromTable' } },
      }),
    });
    crawler.node.addDependency(table);
    crawler.node.addDependency(crawlerLogRetention);
    const retentionProvider = stack.node.tryFindChild('LogRetentionaae0aa3c5b4d4f87b02d85b201efdd8a');
    if (retentionProvider) {
      NagSuppressions.addResourceSuppressions(retentionProvider, [{
        id: 'AwsSolutions-IAM4',
        reason: 'CDK owns and uses the standard Lambda execution logging policy for its retention provider.',
      }, {
        id: 'AwsSolutions-IAM5',
        reason: 'The CDK retention provider is generic; its custom resource target is exactly the AWS-defined crawler log group.',
      }, {
        id: 'AwsSolutions-L1',
        reason: 'CDK supplies the runtime for the crawler log-retention provider.',
      }], true);
    }
    NagSuppressions.addResourceSuppressions(crawlerRole, [{
      id: 'AwsSolutions-IAM5',
      reason: 'A crawler enumerates dynamic partitions and writes to Glue-managed log streams. Access is limited to the processed bucket, fixed catalog hierarchy and crawler log group.',
    }], true);
  }
}

export function glueArn(stack: Stack, resource: string, resourceName?: string): string {
  return stack.formatArn({ service: 'glue', resource, resourceName });
}

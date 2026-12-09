import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import * as cw from 'aws-cdk-lib/aws-cloudwatch';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sns from 'aws-cdk-lib/aws-sns';
import { Construct } from 'constructs';
import { CaseInsightsConfig } from '../config';
import { AccountDiscovery } from '../constructs/account-discovery';
import { CaseAnalysis } from '../constructs/case-analysis';
import { CaseCollection } from '../constructs/case-collection';
import { Observability } from '../constructs/observability';
import { PythonLayers } from '../constructs/python';
import { CaseStorage } from '../constructs/storage';

export interface CaseInsightsCoreStackProps extends StackProps {
  readonly config: CaseInsightsConfig;
}

export class CaseInsightsCoreStack extends Stack {
  readonly processedBucket: s3.IBucket;
  readonly accessLogBucket: s3.IBucket;
  readonly dataKey: kms.IKey;
  readonly alarmTopic: sns.ITopic;
  readonly dashboard: cw.Dashboard;
  readonly commonLayer: lambda.ILayerVersion;
  readonly promptLayer: lambda.ILayerVersion;

  constructor(scope: Construct, id: string, props: CaseInsightsCoreStackProps) {
    super(scope, id, props);
    const { config } = props;
    const storage = new CaseStorage(this, 'Storage', config);
    const layers = new PythonLayers(this, 'Layers', config);
    this.dataKey = storage.dataKey;
    this.processedBucket = storage.processedBucket;
    this.accessLogBucket = storage.accessLogBucket;
    this.commonLayer = layers.commonLayer;
    this.promptLayer = layers.promptLayer;
    const pipeline = {
      config, key: this.dataKey, commonLayer: this.commonLayer, promptLayer: this.promptLayer,
      rawBucket: storage.rawBucket, processedBucket: storage.processedBucket, ledger: storage.ledger,
    };
    const analysis = new CaseAnalysis(this, 'Analysis', pipeline);
    const collection = new CaseCollection(this, 'Collection', { ...pipeline, summaryQueue: analysis.summaryQueue });
    const discovery = new AccountDiscovery(this, 'Discovery', {
      ...pipeline, accountsBucket: storage.accountListBucket, activeAccountsQueue: collection.activeAccountsQueue,
    });
    const observability = new Observability(this, 'Observability', {
      config, workflow: analysis.workflow,
      functions: [discovery.lookup, discovery.reader, collection.retrieval, collection.annotation, ...analysis.functions],
      queues: [...discovery.deadLetters, ...collection.deadLetters, ...analysis.deadLetters],
    });
    this.alarmTopic = observability.topic;
    this.dashboard = observability.dashboard;
    for (const [key, value] of Object.entries({
      AccountLookupFunction: discovery.lookup.functionName,
      AccountListBucket: storage.accountListBucket.bucketName,
      RawBucket: storage.rawBucket.bucketName,
      ProcessedBucket: this.processedBucket.bucketName,
      AccessLogsBucket: this.accessLogBucket.bucketName,
      ActiveAccountsQueueUrl: collection.activeAccountsQueue.queueUrl,
      AnnotationQueueUrl: collection.annotationQueue.queueUrl,
      SummaryQueueUrl: analysis.summaryQueue.queueUrl,
      WorkflowFailureQueueUrl: analysis.failureQueue.queueUrl,
      StateMachineArn: analysis.workflow.stateMachineArn,
      LedgerTable: storage.ledger.tableName,
      AlarmTopicArn: this.alarmTopic.topicArn,
      DashboardName: this.dashboard.dashboardName,
    })) new CfnOutput(this, key, { value });
  }
}

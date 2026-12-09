import { Duration } from 'aws-cdk-lib';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import { SqsEventSource } from 'aws-cdk-lib/aws-lambda-event-sources';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { Construct } from 'constructs';
import {
  analyzedCasePaths, grantLedger, grantListCases, grantObjects, grantQueueSend, grantSupportAssume,
  PipelineProps, rawCasePaths,
} from './pipeline-shared';
import { PythonLambda } from './python';
import { queuePair } from './storage';
import { caseRoleName } from '../config';

interface CaseCollectionProps extends PipelineProps {
  readonly summaryQueue: sqs.IQueue;
}

export class CaseCollection extends Construct {
  readonly activeAccountsQueue: sqs.IQueue;
  readonly annotationQueue: sqs.IQueue;
  readonly deadLetters: sqs.IQueue[];
  readonly retrieval: lambda.Function;
  readonly annotation: lambda.Function;

  constructor(scope: Construct, id: string, props: CaseCollectionProps) {
    super(scope, id);
    const { config, key, rawBucket, processedBucket, commonLayer, ledger, summaryQueue } = props;
    const retrievalTimeout = Duration.minutes(10);
    const annotationTimeout = Duration.minutes(5);
    const active = queuePair(this, 'ActiveAccounts', config, key, retrievalTimeout);
    const annotation = queuePair(this, 'Annotation', config, key, annotationTimeout);
    this.activeAccountsQueue = active.queue;
    this.annotationQueue = annotation.queue;
    this.deadLetters = [active.dlq, annotation.dlq];
    const environment = {
      MEMBER_ROLE_NAME: caseRoleName(config),
      SUPPORT_REGION: 'us-east-1', // The hosted AWS Support API endpoint is independent of the management stack Region.
      RAW_BUCKET: rawBucket.bucketName,
      PROCESSED_BUCKET: processedBucket.bucketName,
      IDEMPOTENCY_TABLE_NAME: ledger.tableName,
    };
    const retrieve = new PythonLambda(this, 'Retrieval', {
      config, key, commonLayer, directory: 'case_retrieval',
      functionName: `Lambda-CaseRetrieval-${config.uniqueId}`, timeout: retrievalTimeout,
      environment: { ...environment, LOOKBACK_MONTHS: `${config.lookbackMonths}`, ANNOTATION_QUEUE_URL: annotation.queue.queueUrl },
    });
    this.retrieval = retrieve.fn;
    const annotate = new PythonLambda(this, 'AnnotationFunction', {
      config, key, commonLayer, directory: 'case_annotation',
      functionName: `Lambda-CaseAnnotation-${config.uniqueId}`, timeout: annotationTimeout,
      environment: { ...environment, SUMMARY_QUEUE_URL: summaryQueue.queueUrl },
    });
    this.annotation = annotate.fn;
    for (const fn of [retrieve, annotate]) {
      grantSupportAssume(fn.role, config);
      grantLedger(fn.role, ledger, 'powertools');
    }
    retrieve.fn.addEventSource(new SqsEventSource(active.queue, { batchSize: 1, reportBatchItemFailures: true }));
    annotate.fn.addEventSource(new SqsEventSource(annotation.queue, { batchSize: 1, reportBatchItemFailures: true }));
    grantQueueSend(retrieve.role, annotation.queue);
    grantQueueSend(annotate.role, summaryQueue);
    grantObjects(retrieve.role, key, rawBucket, ['GetObject', 'PutObject'], rawCasePaths);
    grantListCases(retrieve.role, processedBucket);
    grantListCases(retrieve.role, rawBucket, true);
    grantObjects(annotate.role, key, rawBucket, ['GetObject', 'PutObject'], analyzedCasePaths);
    grantObjects(annotate.role, key, processedBucket, ['GetObject'], rawCasePaths);
    grantListCases(annotate.role, rawBucket, true);
    grantListCases(annotate.role, processedBucket, true);
  }
}

import { ArnFormat, Duration, Stack } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sqs from 'aws-cdk-lib/aws-sqs';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { PythonLambda } from './python';
import { dailySchedule, grantLedger, grantObjects, grantQueueSend, PipelineProps } from './pipeline-shared';
import { bucketName, secureQueue } from './storage';

const accountListKey = 'accounts.json';

interface AccountDiscoveryProps extends PipelineProps {
  readonly accountsBucket: s3.Bucket;
  readonly activeAccountsQueue: sqs.IQueue;
}

export class AccountDiscovery extends Construct {
  readonly lookup: lambda.Function;
  readonly reader: lambda.Function;
  readonly deadLetters: sqs.IQueue[];

  constructor(scope: Construct, id: string, props: AccountDiscoveryProps) {
    super(scope, id);
    const { config, key, commonLayer, accountsBucket, activeAccountsQueue, ledger } = props;
    const lookupDlq = secureQueue(this, 'AccountLookupDlq', config, key);
    const readDlq = secureQueue(this, 'AccountReaderDlq', config, key);
    this.deadLetters = [lookupDlq, readDlq];
    const lookup = new PythonLambda(this, 'Lookup', {
      config, key, commonLayer, directory: 'account_lookup',
      functionName: `Lambda-AccountLookup-${config.uniqueId}`,
      timeout: Duration.minutes(3),
      deadLetterQueue: lookupDlq,
      environment: {
        ACCOUNT_LIST_BUCKET: accountsBucket.bucketName,
        ACCOUNT_LIST_KEY: accountListKey,
        MANAGEMENT_ACCOUNT_ID: config.managementAccountId,
      },
    });
    this.lookup = lookup.fn;
    lookup.role.addToPolicy(new iam.PolicyStatement({ actions: ['organizations:ListAccounts'], resources: ['*'] }));
    NagSuppressions.addResourceSuppressions(lookup.role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'Organizations ListAccounts is a discovery action that does not support a resource ARN.',
      appliesTo: ['Resource::*'],
    }], true);
    grantObjects(lookup.role, key, accountsBucket, ['PutObject'], [accountListKey]);
    dailySchedule(this, 'AccountLookup', config, config.schedules.accountLookup, this.lookup, lookupDlq);

    const stack = Stack.of(this);
    const physicalBucketName = bucketName(config, 'account-list');
    const physicalBucketArn = stack.formatArn({ service: 's3', region: '', account: '', resource: physicalBucketName, arnFormat: ArnFormat.NO_RESOURCE_NAME });
    const reader = new PythonLambda(this, 'Reader', {
      config, key, commonLayer, directory: 'account_reader',
      functionName: `Lambda-AccountReader-${config.uniqueId}`,
      timeout: Duration.minutes(5),
      deadLetterQueue: readDlq,
      environment: {
        ACCOUNT_LIST_BUCKET: physicalBucketName,
        ACCOUNT_LIST_KEY: accountListKey,
        ACTIVE_ACCOUNTS_QUEUE_URL: activeAccountsQueue.queueUrl,
        IDEMPOTENCY_TABLE_NAME: ledger.tableName,
      },
    });
    this.reader = reader.fn;
    const fixedBucket = s3.Bucket.fromBucketAttributes(this, 'AccountSourceArn', {
      bucketName: physicalBucketName, bucketArn: physicalBucketArn,
    });
    grantObjects(reader.role, key, fixedBucket, ['GetObject', 'GetObjectVersion'], [accountListKey]);
    grantLedger(reader.role, ledger, 'powertools');
    grantQueueSend(reader.role, activeAccountsQueue);
    // The source ARN is deterministic rather than Ref to prevent a bucket/notification/permission cycle.
    const permission = new lambda.CfnPermission(this, 'AllowAccountListEvents', {
      action: 'lambda:InvokeFunction', functionName: this.reader.functionArn, principal: 's3.amazonaws.com',
      sourceAccount: config.managementAccountId, sourceArn: physicalBucketArn,
    });
    const bucketResource = accountsBucket.node.defaultChild as s3.CfnBucket;
    bucketResource.notificationConfiguration = {
      lambdaConfigurations: [{
        event: 's3:ObjectCreated:*', function: this.reader.functionArn,
        filter: { s3Key: { rules: [{ name: 'prefix', value: accountListKey }, { name: 'suffix', value: accountListKey }] } },
      }],
    };
    bucketResource.addResourceDependency(permission);
  }
}

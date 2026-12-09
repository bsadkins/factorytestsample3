import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { App, Aspects } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { HAIKU, ROOT, validateConfig } from '../../lib/config';
import { bucketName } from '../../lib/constructs/storage';
import { CaseInsightsCoreStack } from '../../lib/stacks/core-stack';
import { assertNoNagFindings, assertSnapshot, testConfig, testContext } from './helpers';

const outdir = mkdtempSync(join(tmpdir(), 'case-insights-cdk-'));
after(() => rmSync(outdir, { recursive: true, force: true }));
const app = new App({ outdir, context: testContext });
Aspects.of(app).add(new AwsSolutionsChecks());
const config = testConfig();
const env = { account: config.managementAccountId, region: config.region };
const dev = new CaseInsightsCoreStack(app, 'CoreFixture', { config, env });
const prodConfig = testConfig('prod', { uniqueId: 'prod-test' });
const prod = new CaseInsightsCoreStack(app, 'ProdFixture', { config: prodConfig, env, terminationProtection: true });
const template = Template.fromStack(dev);

test('validates models, schedule, production email, MCP dependencies and target OU shape', () => {
  assert.equal(config.bedrockModelId, HAIKU);
  assert.equal(config.schedules.accountLookup, 'cron(0 0 * * ? *)');
  assert.equal(config.logRetentionDays, 90);
  for (const input of [
    { bedrockModelId: 'anthropic.unsupported' },
    { bedrockMaxConcurrency: 2 },
    { enableMcp: true },
    { cleanupMinAgeDays: 30 },
    { memberRoleTargets: ['r-demo', 'ou-demo-00000001'] },
    { schedules: { accountLookup: 'cron(0 24 * * ? *)' } },
  ]) assert.throws(() => validateConfig({ ...config, ...input }));
  assert.throws(() => validateConfig({ ...config, environment: 'prod', alarmEmail: undefined }), /alarmEmail/);
});

test('protects S3, KMS, queues, ledger and logs without breaking S3 log delivery', () => {
  template.resourceCountIs('AWS::S3::Bucket', 4);
  template.resourceCountIs('AWS::SQS::Queue', 11);
  template.resourceCountIs('AWS::KMS::Key', 2);
  for (const { Properties: props } of Object.values(template.findResources('AWS::S3::Bucket'))) {
    assert.equal(props.VersioningConfiguration.Status, 'Enabled');
    assert.equal(props.OwnershipControls.Rules[0].ObjectOwnership, 'BucketOwnerEnforced');
    assert.ok(Object.values(props.PublicAccessBlockConfiguration).every((enabled) => enabled === true));
    const isAccessLogs = props.BucketName === bucketName(config, 'access-logs');
    assert.equal(props.BucketEncryption.ServerSideEncryptionConfiguration[0].ServerSideEncryptionByDefault.SSEAlgorithm,
      isAccessLogs ? 'AES256' : 'aws:kms');
    assert.equal(Boolean(props.LoggingConfiguration), !isAccessLogs);
  }
  template.hasResourceProperties('AWS::S3::BucketPolicy', {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Action: 's3:PutObject', Principal: { Service: 'logging.s3.amazonaws.com' },
      Condition: { StringEquals: { 'aws:SourceAccount': config.managementAccountId }, ArnEquals: { 'aws:SourceArn': Match.anyValue() } },
    })]) },
  });
  const policies = Object.values(template.findResources('AWS::S3::BucketPolicy'));
  for (const policy of policies) assert.match(JSON.stringify(policy), /aws:SecureTransport/);
  for (const { Properties: props } of Object.values(template.findResources('AWS::SQS::Queue'))) {
    assert.ok(props.KmsMasterKeyId);
  }
  for (const { Properties: props } of Object.values(template.findResources('AWS::Logs::LogGroup'))) {
    assert.ok(props.KmsKeyId);
    assert.equal(props.RetentionInDays, 90);
  }
  template.hasResourceProperties('AWS::DynamoDB::Table', {
    BillingMode: 'PAY_PER_REQUEST', SSESpecification: { SSEEnabled: true, SSEType: 'KMS', KMSMasterKeyId: Match.anyValue() },
    KeySchema: [{ AttributeName: 'id', KeyType: 'HASH' }],
    TimeToLiveSpecification: { AttributeName: 'expiration', Enabled: true },
    PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
  });
  template.hasResourceProperties('AWS::KMS::Key', { EnableKeyRotation: true });
  template.hasResourceProperties('AWS::SNS::Topic', { KmsMasterKeyId: Match.anyValue() });
});

test('keeps per-function execution roles, scoped Bedrock policies, queue timeouts and private workflow logs', () => {
  const functions = Object.values(template.findResources('AWS::Lambda::Function', { Properties: { Runtime: 'python3.12' } }));
  assert.equal(functions.length, 11);
  assert.equal(new Set(functions.map(({ Properties }) => JSON.stringify(Properties.Role))).size, 11);
  for (const { Properties } of functions) {
    assert.equal(Properties.TracingConfig.Mode, 'Active');
    assert.equal(Properties.Environment.Variables.POWERTOOLS_TRACER_CAPTURE_RESPONSE, 'false');
  }
  assert.equal(functions.filter(({ Properties }) =>
    /Lambda-(CaseSummary|RCAAnalysis|LifecycleAnalysis)-/.test(Properties.FunctionName))
    .reduce((total, { Properties }) => total + Properties.ReservedConcurrentExecutions, 0), config.bedrockMaxConcurrency);
  const queues = Object.values(template.findResources('AWS::SQS::Queue'));
  for (const [name, seconds] of [['ActiveAccounts', 3600], ['Annotation', 1800], ['Summary', 360]] as const) {
    const queue = queues.find(({ Properties }) => Properties.QueueName === `CaseInsights-${name}-${config.uniqueId}`);
    assert.ok(queue);
    assert.equal(queue.Properties.VisibilityTimeout, seconds);
    assert.equal(queue.Properties.RedrivePolicy.maxReceiveCount, config.maxReceiveCount);
  }
  template.resourcePropertiesCountIs('AWS::Lambda::EventSourceMapping', {
    FunctionResponseTypes: ['ReportBatchItemFailures'],
  }, 3);
  template.hasResourceProperties('AWS::Lambda::EventSourceMapping', {
    ScalingConfig: { MaximumConcurrency: config.bedrockMaxConcurrency },
  });
  template.hasResourceProperties('AWS::StepFunctions::StateMachine', {
    StateMachineType: 'STANDARD', LoggingConfiguration: { IncludeExecutionData: false, Level: 'ALL' },
    TracingConfiguration: { Enabled: true },
    EncryptionConfiguration: { Type: 'CUSTOMER_MANAGED_KMS_KEY', KmsKeyId: Match.anyValue() },
  });
  const definition = Object.values(template.findResources('AWS::StepFunctions::StateMachine'))[0]?.Properties.DefinitionString;
  const definitionText = definition['Fn::Join'][1].map((part: unknown) => typeof part === 'string' ? part : 'ARN').join('');
  const { StartAt, States } = JSON.parse(definitionText);
  assert.equal(StartAt, 'CaseSummary');
  for (const [stage, next] of [
    ['CaseSummary', 'RCAAnalysis'], ['RCAAnalysis', 'LifecycleAnalysis'], ['LifecycleAnalysis', 'UpdateCaseMetadata'],
    ['UpdateCaseMetadata', undefined],
  ]) {
    const step = States[stage ?? ''];
    assert.equal(step.Next, next);
    assert.equal(step.Catch[0].Next, 'HandleFailure');
    assert.equal(step.Catch[0].ResultPath, '$.failure');
    assert.ok(step.Retry[0].ErrorEquals.includes('BedrockThrottled'));
    assert.ok(step.Retry[0].ErrorEquals.includes('BedrockUnavailable'));
  }
  assert.equal(States.HandleFailure.Retry[0].JitterStrategy, 'FULL');
  assert.equal(States.HandleFailure.Next, 'CaseFailed');
  template.hasResourceProperties('AWS::Events::Rule', {
    EventPattern: {
      source: ['aws.states'], account: [config.managementAccountId], 'detail-type': ['Step Functions Execution Status Change'],
      detail: { status: ['ABORTED', 'TIMED_OUT'], stateMachineArn: Match.anyValue() },
    },
    Targets: [Match.objectLike({ DeadLetterConfig: { Arn: Match.anyValue() } })],
  });
  const allPolicies = JSON.stringify(template.findResources('AWS::IAM::Policy'));
  assert.match(allPolicies, /prod-xdkflymybwmvi/);
  assert.match(allPolicies, /"bedrock:InferenceProfileArn"/);
  assert.match(allPolicies, /"NotResource"/);
  assert.match(allPolicies, /"aws:ResourceOrgID"/);
  assert.doesNotMatch(allPolicies, /prod-mxcfnwvpd6kb4/);
  template.hasResourceProperties('AWS::CloudWatch::Alarm', {
    MetricName: 'DiscoveryCompleted', TreatMissingData: 'breaching', EvaluationPeriods: 25,
  });
});

test('keeps production buckets and table and disables the dev emptying provider', () => {
  const prodTemplate = Template.fromStack(prod);
  for (const { DeletionPolicy, UpdateReplacePolicy } of Object.values(prodTemplate.findResources('AWS::S3::Bucket'))) {
    assert.equal(DeletionPolicy, 'Retain');
    assert.equal(UpdateReplacePolicy, 'Retain');
  }
  prodTemplate.resourceCountIs('Custom::S3AutoDeleteObjects', 0);
  template.resourceCountIs('Custom::S3AutoDeleteObjects', 4);
  prodTemplate.hasResourceProperties('AWS::DynamoDB::Table', { DeletionProtectionEnabled: true });
  prodTemplate.hasResourceProperties('AWS::SNS::Subscription', { Protocol: 'email', Endpoint: 'fixture@example.com' });
});

test('synthesizes real Lambda dependency wheels, handlers and prompt assets without a container', () => {
  const assets = readdirSync(outdir).filter((name) => name.startsWith('asset.')).map((name) => join(outdir, name));
  const layer = assets.find((path) => existsSync(join(path, 'python', 'aws_lambda_powertools')));
  const prompts = assets.find((path) => existsSync(join(path, 'templates', 'summary-template.txt')));
  assert.ok(layer);
  assert.ok(prompts);
  assert.equal(readFileSync(join(layer, 'requirements.lock'), 'utf8'), readFileSync(join(ROOT, 'requirements.txt'), 'utf8'));
  assert.ok(existsSync(join(layer, 'python', 'sqlglot', '__init__.py')));
  assert.ok(existsSync(join(layer, 'python', 'common', 'runtime.py')));
  assert.equal(readFileSync(join(prompts, 'templates', 'summary-template.txt'), 'utf8'),
    readFileSync(join(ROOT, 'src', 'templates', 'summary-template.txt'), 'utf8'));
  const native = readdirSync(join(layer, 'python', 'wrapt')).find((name) => name.endsWith('.so'));
  assert.ok(native);
  const elf = readFileSync(join(layer, 'python', 'wrapt', native));
  assert.equal(elf.subarray(0, 4).toString('hex'), '7f454c46');
  assert.equal(elf.readUInt16LE(18), 62); // ELF machine ID for x86-64.
  assert.equal(assets.filter((path) => existsSync(join(path, 'handler.py'))).length, 11);
});

test('core stack snapshot and cdk-nag gates', () => {
  assertNoNagFindings(dev);
  assertNoNagFindings(prod);
  assertSnapshot('core', dev);
});

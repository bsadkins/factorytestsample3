import assert from 'node:assert/strict';
import { test } from 'node:test';
import { App, Aspects } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { bucketName } from '../../lib/constructs/storage';
import { CaseInsightsAnalyticsStack } from '../../lib/stacks/analytics-stack';
import { CaseInsightsCoreStack } from '../../lib/stacks/core-stack';
import { CaseInsightsMcpStack } from '../../lib/stacks/mcp-stack';
import { assertNoNagFindings, assertSnapshot, testConfig, testContext } from './helpers';

const principal = 'arn:aws:iam::111122223333:role/FixtureMcpCaller';

function fixture(prod = false, cors = false) {
  const config = testConfig(prod ? 'prod' : 'dev', {
    enableAnalytics: true, enableMcp: true, mcpAllowedPrincipals: [principal],
    mcpCorsAllowedOrigins: cors ? ['https://fixture.example.test'] : [],
  });
  const app = new App({ context: testContext });
  Aspects.of(app).add(new AwsSolutionsChecks({ verbose: true }));
  const props = { env: { account: config.managementAccountId, region: config.region }, config };
  const core = new CaseInsightsCoreStack(app, 'OptionalFixtureCore', props);
  const analytics = new CaseInsightsAnalyticsStack(app, 'OptionalFixtureAnalytics', {
    ...props, key: core.dataKey, processedBucket: core.processedBucket, accessLogsBucket: core.accessLogBucket,
  });
  const mcp = new CaseInsightsMcpStack(app, 'OptionalFixtureMcp', {
    ...props, analytics, key: core.dataKey, processedBucket: core.processedBucket,
    alarmTopic: core.alarmTopic, dashboard: core.dashboard,
    commonLayer: core.commonLayer, promptLayer: core.promptLayer,
  });
  analytics.addStackDependency(core);
  mcp.addStackDependency(analytics);
  return { app, config, core, analytics, mcp };
}

test('Analytics locks results to a KMS workgroup and crawls only the partitioned case table', () => {
  const { app, config, analytics, core } = fixture(true);
  app.synth();
  const template = Template.fromStack(analytics);
  const resultsName = bucketName(config, 'athena-results');
  template.hasResource('AWS::S3::Bucket', {
    DeletionPolicy: 'Retain',
    Properties: {
      BucketName: resultsName, VersioningConfiguration: { Status: 'Enabled' },
      BucketEncryption: { ServerSideEncryptionConfiguration: Match.arrayWith([Match.objectLike({
        ServerSideEncryptionByDefault: { SSEAlgorithm: 'aws:kms', KMSMasterKeyID: Match.anyValue() },
      })]) },
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true, BlockPublicPolicy: true, IgnorePublicAcls: true, RestrictPublicBuckets: true,
      },
      LoggingConfiguration: { DestinationBucketName: Match.anyValue(), LogFilePrefix: 'athena-results/' },
    },
  });
  Template.fromStack(core).hasResourceProperties('AWS::S3::BucketPolicy', {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Action: 's3:PutObject', Principal: { Service: 'logging.s3.amazonaws.com' },
      Condition: {
        StringEquals: { 'aws:SourceAccount': config.managementAccountId },
        ArnEquals: { 'aws:SourceArn': { 'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' }, `:s3:::${resultsName}`]] } },
      },
    })]) },
  });
  template.hasResourceProperties('AWS::Glue::Table', {
    TableInput: {
      Name: 'case_summary', TableType: 'EXTERNAL_TABLE',
      PartitionKeys: [{ Name: 'account_number', Type: 'string' }, { Name: 'case_number', Type: 'string' }],
      StorageDescriptor: { SerdeInfo: { SerializationLibrary: 'org.openx.data.jsonserde.JsonSerDe' } },
    },
  });
  template.hasResourceProperties('AWS::Athena::WorkGroup', {
    Name: 'CaseInsights-fixture',
    WorkGroupConfiguration: {
      BytesScannedCutoffPerQuery: config.athenaBytesScannedCutoff,
      EnforceWorkGroupConfiguration: true,
      ResultConfiguration: {
        EncryptionConfiguration: { EncryptionOption: 'SSE_KMS', KmsKey: Match.anyValue() },
        OutputLocation: Match.anyValue(), ExpectedBucketOwner: config.managementAccountId,
      },
    },
  });
  template.hasResourceProperties('AWS::Glue::Crawler', {
    Name: 'case-insights-partition-crawler-fixture',
    Schedule: { ScheduleExpression: 'cron(0 9 * * ? *)' },
    Targets: { CatalogTargets: [{ DatabaseName: 'case_insights_fixture', Tables: ['case_summary'] }] },
    SchemaChangePolicy: { DeleteBehavior: 'LOG', UpdateBehavior: 'LOG' },
  });
  assertNoNagFindings(analytics);
  assertSnapshot('analytics', analytics);
});

test('MCP uses an IAM-only, org- and principal-restricted endpoint, WAF and encrypted metadata logs', () => {
  const { app, config, mcp, core } = fixture();
  app.synth();
  const template = Template.fromStack(mcp);
  template.resourceCountIs('AWS::ApiGateway::Method', 1);
  template.hasResourceProperties('AWS::ApiGateway::Method', { HttpMethod: 'POST', AuthorizationType: 'AWS_IAM' });
  const resource = 'execute-api:/v1/POST/mcp';
  template.hasResourceProperties('AWS::ApiGateway::RestApi', {
    EndpointConfiguration: { Types: ['REGIONAL'] },
    Policy: { Statement: Match.arrayWith([
      Match.objectLike({
        Effect: 'Deny', Resource: resource,
        Condition: { StringNotEqualsIfExists: { 'aws:PrincipalOrgID': config.orgId } },
      }),
      Match.objectLike({
        Effect: 'Deny', Resource: resource,
        Condition: { ArnNotEqualsIfExists: { 'aws:PrincipalArn': [principal] } },
      }),
      Match.objectLike({
        Effect: 'Allow', Resource: resource,
        Condition: {
          StringEquals: { 'aws:PrincipalOrgID': config.orgId },
          ArnEquals: { 'aws:PrincipalArn': [principal] },
        },
      }),
    ]) },
  });
  template.hasResourceProperties('AWS::ApiGateway::Stage', {
    StageName: 'v1', TracingEnabled: true, CacheClusterEnabled: false,
    MethodSettings: [Match.objectLike({
      DataTraceEnabled: false, LoggingLevel: 'OFF', ThrottlingRateLimit: 5, ThrottlingBurstLimit: 10,
    })],
    AccessLogSetting: {
      DestinationArn: Match.anyValue(),
      Format: Match.stringLikeRegexp('extendedRequestId.*requestTimeEpoch.*status.*responseLength'),
    },
  });
  template.hasResourceProperties('AWS::Logs::LogGroup', {
    LogGroupName: '/case-insights/fixture/mcp-access', KmsKeyId: Match.anyValue(),
    RetentionInDays: config.logRetentionDays,
  });
  template.hasResourceProperties('AWS::Lambda::Function', {
    ReservedConcurrentExecutions: 20, Runtime: 'python3.12', TracingConfig: { Mode: 'Active' },
    Environment: { Variables: { MCP_CORS_ALLOWED_ORIGINS: '[]', ATHENA_WORKGROUP: 'CaseInsights-fixture' } },
  });
  template.hasResourceProperties('AWS::WAFv2::WebACL', {
    Scope: 'REGIONAL',
    AssociationConfig: { RequestBody: { API_GATEWAY: { DefaultSizeInspectionLimit: 'KB_32' } } },
    Rules: Match.arrayWith([
      Match.objectLike({ Statement: { SizeConstraintStatement: {
        Size: 32768, ComparisonOperator: 'GT', FieldToMatch: { Body: { OversizeHandling: 'MATCH' } },
      } } }),
      Match.objectLike({ Statement: { RateBasedStatement: { AggregateKeyType: 'IP', Limit: 300 } } }),
      Match.objectLike({ Statement: { ManagedRuleGroupStatement: {
        Name: 'AWSManagedRulesCommonRuleSet', VendorName: 'AWS',
      } } }),
    ]),
  });
  template.resourceCountIs('AWS::WAFv2::WebACLAssociation', 1);
  template.hasResourceProperties('AWS::IAM::Policy', {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Action: ['athena:GetQueryExecution', 'athena:GetQueryResults',
        'athena:StartQueryExecution', 'athena:StopQueryExecution'],
      Resource: { 'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' },
        ':athena:us-east-1:111122223333:workgroup/CaseInsights-fixture']] },
    })]) },
  });
  Template.fromStack(core).hasResourceProperties('AWS::SNS::TopicPolicy', {
    PolicyDocument: { Statement: Match.arrayWith([Match.objectLike({
      Condition: { ArnLike: { 'aws:SourceArn': { 'Fn::Join': ['', ['arn:', { Ref: 'AWS::Partition' },
        ':cloudwatch:us-east-1:111122223333:alarm:CaseInsights-*-fixture']] } } },
    })]) },
  });
  for (const alarm of Object.values(template.findResources('AWS::CloudWatch::Alarm'))) {
    assert.match(alarm.Properties.AlarmName, /^CaseInsights-.*-fixture$/);
    assert.equal(alarm.Properties.AlarmActions.length, 1);
  }
  assertNoNagFindings(mcp);
  assertSnapshot('mcp', mcp);
});

test('CORS opt-in installs static OPTIONS but does not relax POST authentication', () => {
  const { app, mcp } = fixture(false, true);
  app.synth();
  const template = Template.fromStack(mcp);
  template.resourceCountIs('AWS::ApiGateway::Method', 2);
  template.hasResourceProperties('AWS::ApiGateway::Method', { HttpMethod: 'POST', AuthorizationType: 'AWS_IAM' });
  template.hasResourceProperties('AWS::ApiGateway::Method', { HttpMethod: 'OPTIONS', AuthorizationType: 'NONE' });
  assertNoNagFindings(mcp);
});

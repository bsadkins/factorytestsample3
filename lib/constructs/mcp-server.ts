import { ArnFormat, Duration, RemovalPolicy, Stack } from 'aws-cdk-lib';
import * as apigateway from 'aws-cdk-lib/aws-apigateway';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as actions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as wafv2 from 'aws-cdk-lib/aws-wafv2';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { CaseInsightsConfig, metricsNamespace } from '../config';
import { CASE_CATALOG, glueArn } from './analytics';
import { grantBedrockModel } from './bedrock';
import { PythonLambda } from './python';

const stageName = 'v1';
const action = 'execute-api:Invoke';
const requestLimitBytes = 32 * 1024;

export interface McpServerProps {
  readonly config: CaseInsightsConfig;
  readonly analytics: {
    readonly databaseName: string;
    readonly workGroupName: string;
    readonly tableName: string;
    readonly resultsBucket: s3.IBucket;
  };
  readonly key: kms.IKey;
  readonly processedBucket: s3.IBucket;
  readonly alarmTopic: sns.ITopic;
  readonly dashboard: cloudwatch.Dashboard;
  readonly commonLayer: lambda.ILayerVersion;
  readonly promptLayer: lambda.ILayerVersion;
}

export class McpServer extends Construct {
  public readonly endpoint: string;
  public readonly invokeArn: string;

  constructor(scope: Construct, id: string, props: McpServerProps) {
    super(scope, id);
    const stack = Stack.of(this);
    const { config, analytics, key, processedBucket, commonLayer, promptLayer, dashboard } = props;
    const name = `CaseInsights-Mcp-${config.uniqueId}`;
    const fnName = `Lambda-Mcp-${config.uniqueId}`;
    const processor = new PythonLambda(this, 'McpLambda', {
      config, key, commonLayer, promptLayer, directory: 'mcp', functionName: fnName,
      memorySize: 512, reservedConcurrentExecutions: 20, timeout: Duration.seconds(27),
      environment: {
        ATHENA_DATABASE: analytics.databaseName,
        ATHENA_WORKGROUP: analytics.workGroupName,
        BEDROCK_MODEL_ID: config.bedrockModelId,
        BEDROCK_MAX_TOKENS: String(config.bedrockMaxTokens),
        MCP_CORS_ALLOWED_ORIGINS: JSON.stringify(config.mcpCorsAllowedOrigins),
      },
    });
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['athena:StartQueryExecution', 'athena:StopQueryExecution', 'athena:GetQueryExecution',
        'athena:GetQueryResults'],
      resources: [stack.formatArn({ service: 'athena', resource: 'workgroup', resourceName: analytics.workGroupName })],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['athena:GetDataCatalog'],
      resources: [stack.formatArn({ service: 'athena', resource: 'datacatalog', resourceName: CASE_CATALOG })],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['glue:GetDatabase', 'glue:GetTable', 'glue:GetPartitions', 'glue:GetPartition',
        'glue:BatchGetPartition', 'glue:GetTables'],
      resources: [glueArn(stack, 'catalog'), glueArn(stack, 'database', analytics.databaseName),
        glueArn(stack, 'table', `${analytics.databaseName}/${analytics.tableName}`)],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:GetBucketLocation', 's3:ListBucket'],
      resources: [processedBucket.bucketArn, analytics.resultsBucket.bucketArn],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:ListBucketMultipartUploads'], resources: [analytics.resultsBucket.bucketArn],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:GetObject'], resources: [processedBucket.arnForObjects('account_number=*/case_number=*/data.json')],
    }));
    processor.role.addToPolicy(new iam.PolicyStatement({
      actions: ['s3:GetObject', 's3:PutObject', 's3:AbortMultipartUpload', 's3:ListMultipartUploadParts'],
      resources: [analytics.resultsBucket.arnForObjects('queries/*')],
    }));
    key.grant(processor.role, 'kms:Decrypt', 'kms:GenerateDataKey', 'kms:DescribeKey');
    grantBedrockModel(this, processor.role, config);

    const accessLogs = new logs.LogGroup(this, 'AccessLogs', {
      logGroupName: `/case-insights/${config.uniqueId}/mcp-access`,
      retention: config.logRetentionDays,
      encryptionKey: key,
      removalPolicy: config.environment === 'prod' ? RemovalPolicy.RETAIN : RemovalPolicy.DESTROY,
    });
    // API Gateway stores one logging role per Region. Each instance's role can
    // deliver to other Case Insights access groups and is retained on deletion.
    const logsRole = new iam.Role(this, 'AccessLogsRole', {
      assumedBy: new iam.ServicePrincipal('apigateway.amazonaws.com'),
    });
    logsRole.applyRemovalPolicy(RemovalPolicy.RETAIN);
    const logArn = stack.formatArn({
      service: 'logs', resource: 'log-group', resourceName: '/case-insights/*/mcp-access:*',
      arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    const loggingPolicy = new iam.Policy(this, 'AccessLogsRolePolicy', {
      roles: [logsRole],
      statements: [
        new iam.PolicyStatement({
          actions: ['logs:CreateLogStream', 'logs:DescribeLogStreams', 'logs:PutLogEvents', 'logs:GetLogEvents',
            'logs:FilterLogEvents'], resources: [logArn],
        }),
        new iam.PolicyStatement({ actions: ['logs:DescribeLogGroups'], resources: ['*'] }),
      ],
    });
    loggingPolicy.applyRemovalPolicy(RemovalPolicy.RETAIN);
    const accountLogging = new apigateway.CfnAccount(this, 'AccountLogging', {
      cloudWatchRoleArn: logsRole.roleArn,
    });
    accountLogging.node.addDependency(loggingPolicy);
    accountLogging.applyRemovalPolicy(RemovalPolicy.RETAIN);

    const endpointResource = `execute-api:/${stageName}/POST/mcp`;
    const policy = new iam.PolicyDocument();
    policy.addStatements(
      new iam.PolicyStatement({
        effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
        actions: [action], resources: [endpointResource],
        conditions: { StringNotEqualsIfExists: { 'aws:PrincipalOrgID': config.orgId } },
      }),
      new iam.PolicyStatement({
        effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
        actions: [action], resources: [endpointResource],
        conditions: { ArnNotEqualsIfExists: { 'aws:PrincipalArn': config.mcpAllowedPrincipals } },
      }),
      new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions: [action], resources: [endpointResource],
        conditions: {
          StringEquals: { 'aws:PrincipalOrgID': config.orgId },
          ArnEquals: { 'aws:PrincipalArn': config.mcpAllowedPrincipals },
        },
      }),
    );
    if (config.mcpCorsAllowedOrigins.length) {
      policy.addStatements(new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions: [action],
        resources: [`execute-api:/${stageName}/OPTIONS/mcp`],
      }));
    }
    const api = new apigateway.RestApi(this, 'Api', {
      restApiName: name,
      endpointTypes: [apigateway.EndpointType.REGIONAL],
      cloudWatchRole: false,
      policy,
      deployOptions: {
        stageName,
        accessLogDestination: new apigateway.LogGroupLogDestination(accessLogs),
        accessLogFormat: apigateway.AccessLogFormat.custom(JSON.stringify({
          requestId: '$context.extendedRequestId',
          timestamp: '$context.requestTimeEpoch',
          status: '$context.status',
          method: '$context.httpMethod',
          latencyMs: '$context.responseLatency',
          responseBytes: '$context.responseLength',
        })),
        dataTraceEnabled: false,
        loggingLevel: apigateway.MethodLoggingLevel.OFF,
        tracingEnabled: true,
        metricsEnabled: true,
        throttlingRateLimit: 5,
        throttlingBurstLimit: 10,
        cacheClusterEnabled: false,
      },
    });
    api.deploymentStage.node.addDependency(accountLogging);
    const resource = api.root.addResource('mcp');
    const method = resource.addMethod('POST', new apigateway.LambdaIntegration(processor.fn, {
      timeout: Duration.seconds(28), allowTestInvoke: false,
    }), { authorizationType: apigateway.AuthorizationType.IAM });
    if (config.mcpCorsAllowedOrigins.length) {
      const preflight = resource.addCorsPreflight({
        allowOrigins: [...config.mcpCorsAllowedOrigins], allowMethods: ['POST', 'OPTIONS'],
        allowHeaders: ['Content-Type', 'Accept', 'Authorization', 'X-Amz-Date', 'X-Amz-Security-Token',
          'X-Amz-Content-Sha256', 'MCP-Protocol-Version'],
      });
      NagSuppressions.addResourceSuppressions(preflight, [{
        id: 'AwsSolutions-APIG4',
        reason: 'CORS opt-in needs an unsigned OPTIONS preflight that returns only static headers; POST still requires AWS_IAM.',
      }, {
        id: 'AwsSolutions-COG4',
        reason: 'OPTIONS does not return case data and POST uses explicit IAM and organisation authorization.',
      }]);
    }
    this.endpoint = api.urlForPath('/mcp');
    this.invokeArn = api.arnForExecuteApi('POST', '/mcp', stageName);

    const visibility = (metricName: string): wafv2.CfnWebACL.VisibilityConfigProperty => ({
      cloudWatchMetricsEnabled: true, sampledRequestsEnabled: false, metricName,
    });
    const acl = new wafv2.CfnWebACL(this, 'WebAcl', {
      name, scope: 'REGIONAL', defaultAction: { allow: {} }, visibilityConfig: visibility(name),
      associationConfig: { requestBody: { API_GATEWAY: { defaultSizeInspectionLimit: 'KB_32' } } },
      customResponseBodies: {
        TooLarge: { contentType: 'APPLICATION_JSON', content: '{"error":"Request exceeds 32 KiB."}' },
      },
      rules: [
        {
          name: 'BodyLimit', priority: 0,
          action: { block: { customResponse: { responseCode: 413, customResponseBodyKey: 'TooLarge' } } },
          statement: { sizeConstraintStatement: {
            comparisonOperator: 'GT', size: requestLimitBytes, fieldToMatch: { body: { oversizeHandling: 'MATCH' } },
            textTransformations: [{ priority: 0, type: 'NONE' }],
          } },
          visibilityConfig: visibility('BodyLimit'),
        },
        {
          name: 'IpRateLimit', priority: 1, action: { block: {} },
          statement: { rateBasedStatement: { aggregateKeyType: 'IP', limit: 300, evaluationWindowSec: 300 } },
          visibilityConfig: visibility('IpRateLimit'),
        },
        {
          name: 'AwsCommon', priority: 2, overrideAction: { none: {} },
          statement: { managedRuleGroupStatement: {
            name: 'AWSManagedRulesCommonRuleSet', vendorName: 'AWS',
            // The managed limit is 8 KiB; the earlier explicit 32 KiB rule replaces it.
            ruleActionOverrides: [{ name: 'SizeRestrictions_BODY', actionToUse: { count: {} } }],
          } },
          visibilityConfig: visibility('AwsCommon'),
        },
      ],
    });
    const association = new wafv2.CfnWebACLAssociation(this, 'StageAcl', {
      webAclArn: acl.attrArn,
      resourceArn: stack.formatArn({
        service: 'apigateway', account: '', resource: '',
        resourceName: `restapis/${api.restApiId}/stages/${stageName}`, arnFormat: ArnFormat.SLASH_RESOURCE_NAME,
      }),
    });
    association.node.addDependency(api.deploymentStage);
    const namespace = metricsNamespace(config);
    const authMetric = new logs.MetricFilter(this, 'AuthenticationFailures', {
      logGroup: accessLogs,
      metricNamespace: namespace,
      metricName: 'McpAuthFailures',
      filterPattern: logs.FilterPattern.literal('{ ($.status = "401") || ($.status = "403") }'),
    }).metric({ statistic: 'Sum', period: Duration.minutes(5) });
    const counters = (metricName: string): cloudwatch.Metric => new cloudwatch.Metric({
      namespace, metricName, statistic: 'Sum', period: Duration.minutes(5),
    });
    const gatewayMetric = (metricName: string): cloudwatch.Metric => new cloudwatch.Metric({
      namespace: 'AWS/ApiGateway', metricName, dimensionsMap: { ApiName: name, Stage: stageName },
      statistic: 'Sum', period: Duration.minutes(5),
    });
    // Plain metric names/dimensions avoid references from the Core dashboard back to this stack.
    dashboard.addWidgets(new cloudwatch.GraphWidget({
      title: 'MCP traffic and failures',
      left: [gatewayMetric('Count'), gatewayMetric('5XXError'), counters('McpAuthFailures'), counters('McpErrors')],
      width: 12,
    }));
    const lambdaErrors = new cloudwatch.Metric({
      namespace: 'AWS/Lambda', metricName: 'Errors', dimensionsMap: { FunctionName: fnName },
      statistic: 'Sum', period: Duration.minutes(5),
    });
    for (const [alarm, metric, threshold] of [
      ['AuthFailures', authMetric, 1], ['GatewayErrors', gatewayMetric('5XXError'), 1],
      ['LambdaErrors', lambdaErrors, 1], ['ToolErrors', counters('McpErrors'), 3],
    ] as const) {
      new cloudwatch.Alarm(this, alarm, {
        alarmName: `CaseInsights-Mcp-${alarm}-${config.uniqueId}`, metric, threshold, evaluationPeriods: 1,
        comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
        treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      }).addAlarmAction(new actions.SnsAction(props.alarmTopic));
    }
    NagSuppressions.addResourceSuppressions(processor.role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'Processed partition object IDs and Athena query IDs are generated dynamically; object access is confined to those two prefixes.',
      appliesTo: [{ regex: '/^Resource::.*(?:account_number=.*\\/data\\.json|queries/.*\\*)$/' }],
    }], true);
    NagSuppressions.addResourceSuppressions(loggingPolicy, [{
      id: 'AwsSolutions-IAM5',
      reason: 'DescribeLogGroups has no resource-level scope. API Gateway uses a shared account-level role that can only write Case Insights access log streams, across deployment IDs.',
    }]);
    NagSuppressions.addResourceSuppressions(api.deploymentStage, [{
      id: 'AwsSolutions-APIG6',
      reason: 'Encrypted access logs record required metadata. Execution logging is disabled to avoid logging raw SQL, PII, and prompt data in service-managed log groups.',
    }, {
      id: 'AwsSolutions-APIG3',
      reason: 'A regional WAF ACL is explicitly associated with the v1 stage using CloudFormation.',
    }]);
    NagSuppressions.addResourceSuppressions(method, [{
      id: 'AwsSolutions-COG4',
      reason: 'MCP uses IAM SigV4 instead of Cognito; the resource policy denies callers outside the configured organisation and IAM ARN allowlist.',
    }]);
    NagSuppressions.addResourceSuppressions(api, [{
      id: 'AwsSolutions-APIG2',
      reason: 'MCP JSON-RPC has method-specific schemas, validated in Lambda; WAF and Lambda independently enforce the request body cap.',
    }]);
  }
}

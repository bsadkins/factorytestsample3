import { spawnSync } from 'node:child_process';
import { copyFileSync, cpSync, existsSync, mkdirSync } from 'node:fs';
import { basename, join } from 'node:path';
import { ArnFormat, AssetHashType, DockerImage, Duration, RemovalPolicy, Stack } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as kms from 'aws-cdk-lib/aws-kms';
import * as lambda from 'aws-cdk-lib/aws-lambda';
import * as logs from 'aws-cdk-lib/aws-logs';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { CaseInsightsConfig, metricsNamespace, ROOT } from '../config';
import { grantQueueSend } from './pipeline-shared';

function sourceFilter(path: string): boolean {
  return !['__pycache__', '.pytest_cache', '.ruff_cache', '.mypy_cache'].includes(basename(path))
    && !path.endsWith('.pyc') && !path.endsWith('.pyo');
}

function runPython(args: string[]): string {
  const python = process.env.CASE_INSIGHTS_PYTHON ?? 'python3.12';
  const result = spawnSync(python, args, {
    encoding: 'utf8',
    env: { ...process.env, PIP_NO_INPUT: '1', PYTHONDONTWRITEBYTECODE: '1' },
    maxBuffer: 4 * 1024 * 1024,
  });
  if (result.error || result.status !== 0) {
    throw new Error(`Lambda bundling requires Python 3.12 with pip and locked Linux x86_64 wheels. ${
      result.error?.message ?? result.stderr.trim() ?? `exit ${result.status}`
    }`);
  }
  return result.stdout.trim();
}

function layerAsset(directory: string, bundle: (output: string) => void): lambda.AssetCode {
  return lambda.Code.fromAsset(directory, {
    assetHashType: AssetHashType.OUTPUT,
    bundling: {
      // CDK requires an image descriptor even for local-only bundling. This image is never used.
      image: DockerImage.fromRegistry('scratch'),
      local: {
        tryBundle(output): boolean {
          bundle(output);
          return true;
        },
      },
    },
  });
}

export class PythonLayers extends Construct {
  readonly commonLayer: lambda.ILayerVersion;
  readonly promptLayer: lambda.ILayerVersion;

  constructor(scope: Construct, id: string, config: CaseInsightsConfig) {
    super(scope, id);
    const commonSource = join(ROOT, 'src', 'lambda', 'common');
    const templates = join(ROOT, 'src', 'templates');
    const lock = join(ROOT, 'requirements.txt');
    const compatibleRuntimes = [lambda.Runtime.PYTHON_3_12];
    const compatibleArchitectures = [lambda.Architecture.X86_64];
    this.commonLayer = new lambda.LayerVersion(this, 'Common', {
      layerVersionName: `CaseInsights-Common-${config.uniqueId}`,
      compatibleRuntimes,
      compatibleArchitectures,
      code: layerAsset(commonSource, (output) => {
        const version = runPython(['-c', 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")']);
        if (version !== '3.12') throw new Error(`Lambda bundling requires Python 3.12, got ${version}`);
        const pythonDir = join(output, 'python');
        mkdirSync(pythonDir, { recursive: true });
        runPython([
          '-m', 'pip', '--isolated', '--disable-pip-version-check', '--no-input', 'install', '--require-hashes',
          '--only-binary=:all:', '--no-compile',
          '--platform', 'manylinux2014_x86_64', '--implementation', 'cp',
          '--python-version', '3.12', '--abi', 'cp312',
          '--target', pythonDir, '-r', lock,
        ]);
        cpSync(commonSource, join(pythonDir, 'common'), { recursive: true, filter: sourceFilter });
        copyFileSync(lock, join(output, 'requirements.lock'));
      }),
    });
    this.promptLayer = new lambda.LayerVersion(this, 'Prompts', {
      layerVersionName: `CaseInsights-Prompts-${config.uniqueId}`,
      compatibleRuntimes,
      compatibleArchitectures,
      code: layerAsset(templates, (output) => {
        cpSync(templates, join(output, 'templates'), { recursive: true, filter: sourceFilter });
      }),
    });
  }
}

export const functionRoleName = (config: CaseInsightsConfig, stage: string): string =>
  `CaseInsights-${stage}-${config.uniqueId}`;

export interface PythonLambdaProps {
  readonly config: CaseInsightsConfig;
  readonly key: kms.IKey;
  readonly directory: string;
  readonly functionName: string;
  readonly commonLayer: lambda.ILayerVersion;
  readonly promptLayer?: lambda.ILayerVersion;
  readonly environment?: Record<string, string>;
  readonly memorySize?: number;
  readonly timeout?: Duration;
  readonly reservedConcurrentExecutions?: number;
  readonly deadLetterQueue?: lambda.FunctionOptions['deadLetterQueue'];
}

export class PythonLambda extends Construct {
  readonly fn: lambda.Function;
  readonly role: iam.Role;

  constructor(scope: Construct, id: string, props: PythonLambdaProps) {
    super(scope, id);
    const { config } = props;
    const stack = Stack.of(this);
    const directory = join(ROOT, 'src', 'lambda', props.directory);
    if (!existsSync(join(directory, 'handler.py'))) {
      throw new Error(`Missing Lambda handler: ${props.directory}/handler.py`);
    }
    const logGroup = new logs.LogGroup(this, 'Logs', {
      logGroupName: `/case-insights/${config.uniqueId}/lambda/${props.directory}`,
      encryptionKey: props.key,
      retention: config.logRetentionDays,
      removalPolicy: config.environment === 'prod' ? RemovalPolicy.RETAIN : RemovalPolicy.DESTROY,
    });
    this.role = new iam.Role(this, 'ExecutionRole', {
      roleName: functionRoleName(config, props.directory),
      assumedBy: new iam.ServicePrincipal('lambda.amazonaws.com'),
    });
    const logStreamArn = stack.formatArn({
      service: 'logs',
      resource: 'log-group',
      resourceName: `${logGroup.logGroupName}:log-stream:*`,
      arnFormat: ArnFormat.COLON_RESOURCE_NAME,
    });
    this.role.addToPolicy(new iam.PolicyStatement({
      actions: ['logs:CreateLogStream', 'logs:PutLogEvents'],
      resources: [logStreamArn],
    }));
    this.role.addToPolicy(new iam.PolicyStatement({
      actions: ['xray:PutTraceSegments', 'xray:PutTelemetryRecords'],
      resources: ['*'],
    }));
    this.fn = new lambda.Function(this, 'Function', {
      functionName: props.functionName,
      runtime: lambda.Runtime.PYTHON_3_12,
      architecture: lambda.Architecture.X86_64,
      code: lambda.Code.fromAsset(directory, { exclude: ['**/__pycache__/**', '**/*.pyc', '**/*.pyo'] }),
      handler: 'handler.handler',
      layers: props.promptLayer ? [props.commonLayer, props.promptLayer] : [props.commonLayer],
      role: this.role,
      logGroup,
      tracing: lambda.Tracing.ACTIVE,
      memorySize: props.memorySize ?? 512,
      timeout: props.timeout ?? Duration.seconds(60),
      reservedConcurrentExecutions: props.reservedConcurrentExecutions,
      deadLetterQueue: props.deadLetterQueue,
      environment: {
        ...props.environment,
        POWERTOOLS_METRICS_NAMESPACE: metricsNamespace(config),
        POWERTOOLS_SERVICE_NAME: props.directory,
        POWERTOOLS_TRACER_CAPTURE_RESPONSE: 'false',
        POWERTOOLS_TRACER_CAPTURE_ERROR: 'false',
      },
    });
    if (props.deadLetterQueue) grantQueueSend(this.role, props.deadLetterQueue).applyBefore(this.fn);
    NagSuppressions.addResourceSuppressions(this.role, [{
      id: 'AwsSolutions-IAM5',
      reason: 'X-Ray emits trace data without resource-level authorization; CloudWatch log streams are created dynamically only inside this function’s named log group.',
      appliesTo: ['Resource::*', { regex: '/^Resource::arn:.*:log-group:.*:log-stream:\\*$/' }],
    }], true);
    if (!props.deadLetterQueue) {
      NagSuppressions.addResourceSuppressions(this.fn, [{
        id: 'AwsSolutions-L1',
        reason: 'Python 3.12 is the required maintained Lambda runtime; lint, types, tests and the containerless lock target Python 3.12.',
      }, {
        id: 'AwsSolutions-L4',
        reason: 'Synchronous callers have their own failure routing, and SQS consumers use their source queue redrive policy.',
      }]);
    } else {
      NagSuppressions.addResourceSuppressions(this.fn, [{
        id: 'AwsSolutions-L1',
        reason: 'Python 3.12 is the required maintained Lambda runtime; lint, types, tests and the containerless lock target Python 3.12.',
      }]);
    }
  }
}

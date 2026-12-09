import { App, Aspects, Tags } from 'aws-cdk-lib';
import { AwsSolutionsChecks } from 'cdk-nag';
import { CaseInsightsConfig, readConfig, SONNET, validateConfig } from '../lib/config';
import { CaseInsightsAnalyticsStack } from '../lib/stacks/analytics-stack';
import { CaseInsightsCoreStack } from '../lib/stacks/core-stack';
import { CaseInsightsMcpStack } from '../lib/stacks/mcp-stack';
import { CaseInsightsMemberRoleStackSet } from '../lib/stacks/member-role-stack-set';

const app = new App();
Aspects.of(app).add(new AwsSolutionsChecks({ verbose: true }));

function addDeployment(config: CaseInsightsConfig): void {
  const { uniqueId, environment, managementAccountId, region } = config;
  const props = { env: { account: managementAccountId, region }, terminationProtection: environment === 'prod', config };
  const core = new CaseInsightsCoreStack(app, `CaseInsightsCoreStack-${uniqueId}`, props);
  const member = new CaseInsightsMemberRoleStackSet(app, `CaseInsightsMemberRoleStackSet-${uniqueId}`, props);
  core.addStackDependency(member);
  const stacks = [core, member];
  if (config.enableAnalytics) {
    const analytics = new CaseInsightsAnalyticsStack(app, `CaseInsightsAnalyticsStack-${uniqueId}`, {
      ...props, key: core.dataKey, processedBucket: core.processedBucket, accessLogsBucket: core.accessLogBucket,
    });
    analytics.addStackDependency(core);
    stacks.push(analytics);
    if (config.enableMcp) {
      const mcp = new CaseInsightsMcpStack(app, `CaseInsightsMcpStack-${uniqueId}`, {
        ...props, analytics, key: core.dataKey, processedBucket: core.processedBucket,
        alarmTopic: core.alarmTopic, dashboard: core.dashboard, commonLayer: core.commonLayer, promptLayer: core.promptLayer,
      });
      mcp.addStackDependency(analytics);
      stacks.push(mcp);
    }
  }
  for (const stack of stacks) {
    Tags.of(stack).add('Application', 'CaseInsights');
    Tags.of(stack).add('Deployment', uniqueId);
    Tags.of(stack).add('Environment', environment);
  }
}

if (app.node.tryGetContext('verifyAll') === 'true') {
  // Synthesize the actual requested configs as well as an all-features fixture with the alternate model.
  const dev = readConfig('dev');
  const prod = readConfig('prod');
  if (dev.uniqueId === prod.uniqueId) throw new Error('dev and prod must have distinct uniqueId values');
  addDeployment(dev);
  addDeployment(prod);
  addDeployment(validateConfig({
    ...dev,
    uniqueId: ['verify-ci', 'verify-alt', 'verify-mcp'].find((id) => id !== dev.uniqueId && id !== prod.uniqueId),
    enableAnalytics: true,
    enableMcp: true,
    bedrockModelId: SONNET,
    mcpAllowedPrincipals: ['arn:aws:iam::111122223333:role/SyntheticMcpCaller'],
  }));
} else {
  addDeployment(readConfig(app.node.tryGetContext('env') ?? 'dev'));
}
app.synth();

import { ArnFormat, Stack } from 'aws-cdk-lib';
import * as iam from 'aws-cdk-lib/aws-iam';
import { NagSuppressions } from 'cdk-nag';
import { Construct } from 'constructs';
import { CaseInsightsConfig, HAIKU, SONNET } from '../config';

// Official Marketplace product IDs from the two approved Bedrock model cards.
const productIds = {
  [HAIKU]: 'prod-xdkflymybwmvi',
  [SONNET]: 'prod-mxcfnwvpd6kb4',
};

export function grantBedrockModel(scope: Construct, role: iam.Role, config: CaseInsightsConfig): void {
  const stack = Stack.of(scope);
  const profile = stack.formatArn({
    service: 'bedrock', resource: 'inference-profile', resourceName: config.bedrockModelId,
    arnFormat: ArnFormat.SLASH_RESOURCE_NAME,
  });
  const model = stack.formatArn({
    service: 'bedrock', region: '*', account: '', resource: 'foundation-model',
    resourceName: config.bedrockModelId.replace(/^global\./, ''), arnFormat: ArnFormat.SLASH_RESOURCE_NAME,
  });
  role.addToPolicy(new iam.PolicyStatement({ actions: ['bedrock:InvokeModel'], resources: [profile] }));
  role.addToPolicy(new iam.PolicyStatement({
    actions: ['bedrock:InvokeModel'], resources: [model],
    conditions: { StringEquals: { 'bedrock:InferenceProfileArn': profile } },
  }));
  const invoke = ['bedrock:InvokeModel', 'bedrock:InvokeModelWithResponseStream'];
  role.addToPolicy(new iam.PolicyStatement({
    effect: iam.Effect.DENY, actions: invoke, notResources: [profile, model],
  }));
  role.addToPolicy(new iam.PolicyStatement({
    effect: iam.Effect.DENY, actions: invoke, resources: [model],
    conditions: { StringNotEqualsIfExists: { 'bedrock:InferenceProfileArn': profile } },
  }));
  const id = productIds[config.bedrockModelId];
  role.addToPolicy(new iam.PolicyStatement({
    actions: ['aws-marketplace:Subscribe'], resources: ['*'],
    conditions: { 'ForAnyValue:StringEquals': { 'aws-marketplace:ProductId': [id] } },
  }));
  for (const conditions of [
    { 'ForAnyValue:StringNotEquals': { 'aws-marketplace:ProductId': [id] } },
    { Null: { 'aws-marketplace:ProductId': 'true' } },
  ]) {
    role.addToPolicy(new iam.PolicyStatement({
      effect: iam.Effect.DENY, actions: ['aws-marketplace:Subscribe'], resources: ['*'], conditions,
    }));
  }
  role.addToPolicy(new iam.PolicyStatement({
    actions: ['aws-marketplace:ViewSubscriptions'], resources: ['*'],
  }));
  NagSuppressions.addResourceSuppressions(role, [{
    id: 'AwsSolutions-IAM5',
    reason: 'Marketplace offers no resource-level scoping or product condition for ViewSubscriptions; Subscribe is product-scoped. A global profile may route to any destination Region, but the destination ARN is restricted to this model and invocation through this profile.',
    appliesTo: ['Resource::*', { regex: '/^Resource::arn:.*:bedrock:\\*::foundation-model\\/anthropic\\.claude-.*$/' }],
  }], true);
}

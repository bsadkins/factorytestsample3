import assert from 'node:assert/strict';
import { test } from 'node:test';
import { App, Aspects } from 'aws-cdk-lib';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AwsSolutionsChecks } from 'cdk-nag';
import { CaseInsightsMemberRoleStackSet } from '../../lib/stacks/member-role-stack-set';
import { assertNoNagFindings, assertSnapshot, testConfig, testContext } from './helpers';

test('StackSet supports root and selected OUs and grants only read-only Support operations', () => {
  const app = new App({ context: testContext });
  Aspects.of(app).add(new AwsSolutionsChecks());
  const config = testConfig();
  const env = { account: config.managementAccountId, region: config.region };
  const root = new CaseInsightsMemberRoleStackSet(app, 'MemberFixture', { config, env });
  const ouIds = ['ou-demo-00000001', 'ou-demo-00000002'];
  const ous = new CaseInsightsMemberRoleStackSet(app, 'MemberOuFixture', { env, config: testConfig('dev', { memberRoleTargets: ouIds }) });
  const template = Template.fromStack(root);
  template.hasResourceProperties('AWS::CloudFormation::StackSet', {
    CallAs: 'SELF', PermissionModel: 'SERVICE_MANAGED',
    AutoDeployment: { Enabled: true, RetainStacksOnAccountRemoval: false },
    ManagedExecution: { Active: true },
    Capabilities: ['CAPABILITY_NAMED_IAM'],
    StackInstancesGroup: [{ DeploymentTargets: { OrganizationalUnitIds: ['r-demo'] }, Regions: ['us-east-1'] }],
    TemplateBody: Match.anyValue(),
  });
  Template.fromStack(ous).hasResourceProperties('AWS::CloudFormation::StackSet', {
    StackInstancesGroup: [{ DeploymentTargets: { OrganizationalUnitIds: ouIds }, Regions: ['us-east-1'] }],
  });
  const embedded = Object.values(template.findResources('AWS::CloudFormation::StackSet'))[0]?.Properties.TemplateBody;
  const trust = JSON.parse(embedded).Resources.SupportCaseRole.Properties;
  assert.deepEqual(trust.AssumeRolePolicyDocument.Statement, [{
    Effect: 'Allow',
    Action: 'sts:AssumeRole',
    Principal: { AWS: { 'Fn::Sub': 'arn:${AWS::Partition}:iam::111122223333:root' } },
    Condition: {
      StringEquals: { 'aws:PrincipalOrgID': 'o-fixture0000' },
      ArnEquals: {
        'aws:PrincipalArn': [
          { 'Fn::Sub': 'arn:${AWS::Partition}:iam::111122223333:role/CaseInsights-case_retrieval-fixture' },
          { 'Fn::Sub': 'arn:${AWS::Partition}:iam::111122223333:role/CaseInsights-case_annotation-fixture' },
        ],
      },
    },
  }]);
  assert.deepEqual(trust.Policies[0].PolicyDocument.Statement, [{
    Effect: 'Allow', Action: ['support:DescribeCases', 'support:DescribeCommunications'], Resource: '*',
  }]);
  assertNoNagFindings(root);
  assertSnapshot('member-role-stack-set', root);
});

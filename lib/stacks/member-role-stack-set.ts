import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import { CfnStackSet } from 'aws-cdk-lib/aws-cloudformation';
import { Construct } from 'constructs';
import { caseRoleName, CaseInsightsConfig } from '../config';
import { memberReaderStages } from '../constructs/pipeline-shared';
import { functionRoleName } from '../constructs/python';

export interface CaseInsightsMemberRoleStackSetProps extends StackProps {
  readonly config: CaseInsightsConfig;
}

export class CaseInsightsMemberRoleStackSet extends Stack {
  constructor(scope: Construct, id: string, props: CaseInsightsMemberRoleStackSetProps) {
    super(scope, id, props);
    const { config } = props;
    // The member template is evaluated in the target account. Matching ARN conditions, rather than
    // embedding IAM principal IDs, keep the trust restricted if a management role is recreated.
    const targetArn = (name: string) => ({ 'Fn::Sub': `arn:\${AWS::Partition}:iam::${config.managementAccountId}:${name}` });
    const templateBody = JSON.stringify({
      AWSTemplateFormatVersion: '2010-09-09',
      Description: 'Read-only AWS Support access for a single Case Insights management deployment.',
      Resources: {
        SupportCaseRole: {
          Type: 'AWS::IAM::Role',
          Properties: {
            RoleName: caseRoleName(config),
            MaxSessionDuration: 3600,
            AssumeRolePolicyDocument: {
              Version: '2012-10-17',
              Statement: [{
                Effect: 'Allow', Action: 'sts:AssumeRole',
                Principal: { AWS: targetArn('root') },
                Condition: {
                  StringEquals: { 'aws:PrincipalOrgID': config.orgId },
                  ArnEquals: { 'aws:PrincipalArn': memberReaderStages.map((name) => targetArn(`role/${functionRoleName(config, name)}`)) },
                },
              }],
            },
            Policies: [{
              PolicyName: 'ReadSupportCases',
              PolicyDocument: {
                Version: '2012-10-17',
                // AWS Support API does not provide resource-level authorization for either action.
                Statement: [{ Effect: 'Allow', Action: ['support:DescribeCases', 'support:DescribeCommunications'], Resource: '*' }],
              },
            }],
          },
        },
      },
    });
    const stackSet = new CfnStackSet(this, 'MemberRoles', {
      stackSetName: `CaseInsights-MemberRole-${config.uniqueId}`,
      description: 'Read-only AWS Support access for targeted member accounts.',
      permissionModel: 'SERVICE_MANAGED', callAs: 'SELF', capabilities: ['CAPABILITY_NAMED_IAM'],
      templateBody,
      autoDeployment: { enabled: true, retainStacksOnAccountRemoval: false },
      // ManagedExecution is an untyped JSON value in the L1, not a JSII struct.
      managedExecution: { Active: true },
      // IAM is global. Only one regional stack instance is required per account.
      stackInstancesGroup: [{
        deploymentTargets: { organizationalUnitIds: [...config.memberRoleTargets] },
        regions: [config.region],
      }],
      operationPreferences: { maxConcurrentPercentage: 20, failureTolerancePercentage: 5, concurrencyMode: 'SOFT_FAILURE_TOLERANCE' },
    });
    new CfnOutput(this, 'MemberStackSetName', { value: stackSet.stackSetName });
    new CfnOutput(this, 'MemberRoleName', { value: caseRoleName(config) });
  }
}

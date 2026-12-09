import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import { Construct } from 'constructs';
import { McpServer, McpServerProps } from '../constructs/mcp-server';

export interface CaseInsightsMcpStackProps extends StackProps, McpServerProps {}

export class CaseInsightsMcpStack extends Stack {
  constructor(scope: Construct, id: string, props: CaseInsightsMcpStackProps) {
    super(scope, id, props);
    const mcp = new McpServer(this, 'Mcp', props);
    new CfnOutput(this, 'McpEndpoint', { value: mcp.endpoint });
    new CfnOutput(this, 'McpInvokeArn', { value: mcp.invokeArn });
  }
}

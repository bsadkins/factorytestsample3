import { CfnOutput, Stack, StackProps } from 'aws-cdk-lib';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { Analytics, AnalyticsProps } from '../constructs/analytics';

export interface CaseInsightsAnalyticsStackProps extends StackProps, AnalyticsProps {}

export class CaseInsightsAnalyticsStack extends Stack {
  public readonly databaseName: string;
  public readonly workGroupName: string;
  public readonly tableName: string;
  public readonly resultsBucket: s3.IBucket;

  constructor(scope: Construct, id: string, props: CaseInsightsAnalyticsStackProps) {
    super(scope, id, props);
    const analytics = new Analytics(this, 'Analytics', props);
    this.databaseName = analytics.databaseName;
    this.workGroupName = analytics.workGroupName;
    this.tableName = analytics.tableName;
    this.resultsBucket = analytics.resultsBucket;
    for (const [key, value] of Object.entries({
      AthenaDatabase: this.databaseName, AthenaWorkGroup: this.workGroupName,
      AthenaResultsBucket: this.resultsBucket.bucketName, GlueCrawler: analytics.crawlerName,
    })) new CfnOutput(this, key, { value });
  }
}

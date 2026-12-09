import assert from 'node:assert/strict';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { Stack } from 'aws-cdk-lib';
import { Annotations, Match, Template } from 'aws-cdk-lib/assertions';
import cdk from '../../cdk.json';
import { CaseInsightsConfig, Environment, ROOT, validateConfig } from '../../lib/config';

export const testContext = cdk.context;

export function testConfig(env: Environment = 'dev', overrides: Record<string, unknown> = {}): CaseInsightsConfig {
  return validateConfig({
    uniqueId: 'fixture',
    orgId: 'o-fixture0000',
    managementAccountId: '111122223333',
    environment: env,
    memberRoleTargets: ['r-demo'],
    alarmEmail: env === 'prod' ? 'fixture@example.com' : undefined,
    ...overrides,
  });
}

export function assertNoNagFindings(stack: Stack): void {
  const failures = Annotations.fromStack(stack).findError('*', Match.anyValue());
  assert.deepEqual(failures, []);
}

export function assertSnapshot(name: string, stack: Stack): void {
  const template = Template.fromStack(stack).toJSON();
  // Runtime assets are exercised directly. Avoid snapshot churn when application code changes.
  const actual = JSON.stringify(template, null, 2).replace(/\b[a-f0-9]{64}(?=\.zip)/g, '<asset>') + '\n';
  const directory = resolve(ROOT, 'test', 'cdk', 'snapshots');
  const file = resolve(directory, `${name}.json`);
  if (process.env.UPDATE_CDK_SNAPSHOTS === '1') {
    mkdirSync(directory, { recursive: true });
    writeFileSync(file, actual);
  }
  assert.equal(actual, readFileSync(file, 'utf8'));
}

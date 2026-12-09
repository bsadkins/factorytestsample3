import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import Ajv from 'ajv';
import { RetentionDays } from 'aws-cdk-lib/aws-logs';
import schema from '../config/schema.json';

export const ROOT = resolve(__dirname, '..');
export const HAIKU = 'global.anthropic.claude-haiku-4-5-20251001-v1:0';
export const SONNET = 'global.anthropic.claude-sonnet-4-5-20250929-v1:0';
export type Environment = 'dev' | 'prod';

export interface CaseInsightsConfig {
  readonly uniqueId: string;
  readonly orgId: string;
  readonly managementAccountId: string;
  readonly region: string;
  readonly environment: Environment;
  readonly enableAnalytics: boolean;
  readonly enableMcp: boolean;
  readonly memberRoleTargets: readonly string[];
  readonly bedrockModelId: typeof HAIKU | typeof SONNET;
  readonly bedrockMaxTokens: number;
  readonly bedrockMaxConcurrency: number;
  readonly lookbackMonths: number;
  readonly rawRetentionDays: number;
  readonly logRetentionDays: RetentionDays;
  readonly alarmEmail?: string;
  readonly mcpAllowedPrincipals: readonly string[];
  readonly mcpCorsAllowedOrigins: readonly string[];
  readonly athenaBytesScannedCutoff: number;
  readonly cleanupMinAgeDays: number;
  readonly maxReceiveCount: number;
  readonly schedules: { readonly accountLookup: string; readonly cleanup: string; readonly crawler: string };
}

const ajv = new Ajv({ allErrors: true, useDefaults: true });
const validate = ajv.compile<CaseInsightsConfig>(schema);

export function validateConfig(input: unknown): CaseInsightsConfig {
  const config = structuredClone(input);
  if (!validate(config)) throw new Error(`Invalid configuration: ${ajv.errorsText(validate.errors)}`);
  if (config.environment === 'prod' && !config.alarmEmail) throw new Error('Production requires an alarmEmail');
  if (config.enableMcp && (!config.enableAnalytics || config.mcpAllowedPrincipals.length === 0)) {
    throw new Error('MCP requires enableAnalytics and a nonempty mcpAllowedPrincipals allowlist');
  }
  if (config.memberRoleTargets.some((target) => target.startsWith('r-')) && config.memberRoleTargets.length !== 1) {
    throw new Error('memberRoleTargets must select one root or one or more OUs, not both');
  }
  if (config.cleanupMinAgeDays >= config.rawRetentionDays) {
    throw new Error('rawRetentionDays must exceed cleanupMinAgeDays');
  }
  return config;
}

export function readConfig(environment: unknown): CaseInsightsConfig {
  if (environment !== 'dev' && environment !== 'prod') throw new Error('Use -c env=dev or -c env=prod');
  const config = validateConfig(JSON.parse(readFileSync(resolve(ROOT, 'config', `${environment}.json`), 'utf8')));
  if (config.environment !== environment) throw new Error('Environment must match the config file name');
  return config;
}

export const caseRoleName = (config: CaseInsightsConfig): string => `Support-Case-Analysis-Role-${config.uniqueId}`;
export const metricsNamespace = (config: CaseInsightsConfig): string => `CaseInsights/${config.uniqueId}`;

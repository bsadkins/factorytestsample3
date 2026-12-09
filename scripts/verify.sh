#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

npm run lint
npm run lint:python
npm run typecheck
npm run typecheck:python
npm run test:cdk
npm run test:python
npm run synth:validate

printf '\nVerification passed: lint, types, tests, CDK synth and cdk-nag.\n'

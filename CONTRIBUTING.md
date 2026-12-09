# Contributing

Read the [code of conduct](CODE_OF_CONDUCT.md) and the
[development guide](docs/development.md) first.

1. Search existing issues. File a focused report with expected and actual
   behaviour, versions, and a minimal synthetic example. Never include AWS
   credentials, customer case data, transcripts or identifying logs. Report
   suspected vulnerabilities privately to the repository maintainers.
2. Branch from `main` using `feat/<topic>`, `fix/<topic>` or `docs/<topic>`.
   Keep commits focused, with short imperative subjects. Do not commit local
   configuration, generated CDK assets, or private test data.
3. Update the relevant tests and documentation. Run `npm run verify` before
   requesting review. If the change affects a live AWS integration, explain
   which AWS checks you ran and which remain unverified.
4. Open a pull request into `main` with the reason for the change, the checks,
   and any deployment, security or migration impact. Never push directly to
   `main`.

<!-- Copy to .github/claude-review.md. The bot reads this file from the PR's BASE branch,
     so a PR can't change the rules it is reviewed against. Keep it short and specific. -->

# Review instructions

## Context
- Clinical research platform. Participant data is PHI/PII under HIPAA and IRB protocols.
- Stack: FastAPI, PostgreSQL (schema per study), PostgREST, PowerSync, React, KMP mobile.

## Always flag
- Participant identifiers (name, email, phone, DOB, device IDs, free text) in logs, metrics,
  exception messages, URLs or query strings.
- Queries that could cross study schemas, or PostgREST/PowerSync rules that widen row access.
- Audit-log writes that are skipped, made optional, or happen outside the same transaction.
- Migrations without a rollback path or that rewrite large tables without batching.
- New dependencies without a pinned version.

## Ignore
- Formatting (ruff/prettier handle it).
- Generated files under `openapi/` and `migrations/versions/` naming.

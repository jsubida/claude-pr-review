# claude-pr-review

A GitHub Action that reviews pull requests with Claude and posts inline review comments.
It's built on the Claude Agent SDK and runs on the Claude API, so it uses API credits
(including the monthly credits that come with Max and Team plans), not Claude Code usage.

- Reads the diff, then opens related files with **read-only** tools (Read, Grep, Glob) to check callers, tests and schemas.
- Posts one review per run: a summary with a risk rating, plus inline comments ranked by severity and GitHub suggestion blocks where they apply.
- Only ever **comments**. It never approves PRs or requests changes, so it can't block merges.
- Every review's footer shows the model, effort, cost and number of turns, so you can track credit use.

## Quick start

Pick one way to authenticate:

| | Keyless (Workload Identity Federation) | API key |
|---|---|---|
| Stored in GitHub | Three IDs as **variables** (not secrets) | `ANTHROPIC_API_KEY` secret |
| Credential lifetime | Minutes; nothing to rotate or leak | Until it expires or is deleted |
| Setup | Console org admin runs a short wizard | Create a key |
| Example workflow | [`examples/claude-review-federated.yml`](examples/claude-review-federated.yml) | [`examples/claude-review.yml`](examples/claude-review.yml) |

### Option A: keyless (recommended)

1. **Console:** in the Claude Console org that receives your plan's API credits, open
   *Settings → Workload identity → Connect workload → GitHub Actions*. The wizard creates the issuer,
   a service account and a federation rule. Use a rule from the table under
   [Keyless authentication](#keyless-authentication). Note the rule ID (`fdrl_…`), the service account ID
   (`svac_…`) and your organization ID (*Settings → Organization*).
2. **GitHub variables** (repo or org):
   ```bash
   gh variable set ANTHROPIC_FEDERATION_RULE_ID --repo OWNER/REPO --body fdrl_...
   gh variable set ANTHROPIC_ORGANIZATION_ID   --repo OWNER/REPO --body 00000000-...
   gh variable set ANTHROPIC_SERVICE_ACCOUNT_ID --repo OWNER/REPO --body svac_...
   ```
3. **Workflow:** copy [`examples/claude-review-federated.yml`](examples/claude-review-federated.yml) to
   `.github/workflows/claude-review.yml` and commit it to the default branch.

### Option B: API key

1. **API key.** In the Claude Console org that receives your plan's API credits, go to *Settings → API keys* and create a key.
2. **Secret.** `gh secret set ANTHROPIC_API_KEY --repo OWNER/REPO` (or *Settings → Secrets and variables → Actions*).
3. **Workflow.** Copy [`examples/claude-review.yml`](examples/claude-review.yml) to `.github/workflows/claude-review.yml`.

Either way, you can optionally copy [`examples/claude-review.md`](examples/claude-review.md) to
`.github/claude-review.md` and edit it. The bot reads it from the PR's *base* branch.

## Using it

| How | What happens |
|---|---|
| Open a PR, reopen it, or mark it ready for review | Automatic review. Draft PRs are skipped. |
| Comment `/claude-review` on a PR | On-demand review. Works on drafts and fork PRs. Only owners, members and collaborators can trigger it. |
| Comment `/claude-review focus on the migration rollback` | On-demand review, with the rest of the comment passed in as extra instructions. |
| *Actions → Claude PR review → Run workflow*, then enter a PR number | Manual review of any open PR. |

The bot adds a 👀 reaction to the trigger comment when it starts. Each run posts a new review.
To re-review automatically on every push, add `synchronize` to the `pull_request` types. This costs more.

## Configuration

All inputs are optional, but you need either `anthropic-api-key` or the three federation IDs.

| Input | Default | Notes |
|---|---|---|
| `model` | `claude-sonnet-5-5` | `claude-haiku-5-5` is cheapest. `claude-opus-5-5` is deepest. |
| `effort` | `medium` | `low` / `medium` / `high` / `xhigh` / `max`, or `none` to omit it (for a model that rejects the effort setting) |
| `anthropic-api-key` | | API key auth. Not needed with federation. |
| `federation-rule-id`, `organization-id`, `service-account-id` | | Keyless auth (all three together). |
| `workspace-id` | | Federation only, when the rule covers more than one workspace. |
| `max-budget-usd` | `1.00` | Hard stop per review, based on a client-side estimate. If it's hit, the bot posts an "incomplete" note. |
| `max-turns` | `30` | Each file lookup uses about one turn. |
| `max-diff-chars` | `150000` | Diff budget for the prompt. Bigger diffs are truncated, and the agent can still Read the files. |
| `exclude` | | Extra globs, one per line. Matching files are **deleted from the agent's checkout** and left out of the prompt. |
| `default-excludes` | `true` | Lockfiles, build output, data files (`*.csv`, `*.parquet`, `*.db`, …) and secrets (`.env*`, `*.pem`, …). |
| `instructions` | | Inline review instructions. |
| `instructions-file` | `.github/claude-review.md` | Read from the base branch. Set to `""` to disable. |
| `min-severity` | `minor` | Findings below this level are dropped. Use `nit` to keep everything. |
| `max-comments` | `25` | Inline comments beyond this go in the review body. |
| `trigger-phrase` | `/claude-review` | If you change it, change the `startsWith(...)` in the workflow's `if:` to match. |
| `review-drafts` | `false` | |
| `pr-number` | | Used by `workflow_dispatch`. |
| `dry-run` | `false` | Prints the review to the job log instead of posting it. |

Outputs: `should-run`, `skipped-reason`, `cost-usd`, `comments-posted`.

## Keyless authentication

With `federation-rule-id`, `organization-id` and `service-account-id` set (and `permissions: id-token: write`
on the job), the action requests a GitHub OIDC token and the Claude CLI exchanges it for a short-lived
Anthropic token. A background thread writes a fresh GitHub token every minute, because each one lives about
five minutes and can be exchanged only once. If you set both an API key and federation, federation is used.

The federation rule decides which workflow runs can get a token. GitHub's `sub` claim differs by event:
`/claude-review` comments and manual runs use `repo:OWNER/REPO:ref:refs/heads/<default branch>`, and
PR-triggered runs use `repo:OWNER/REPO:pull_request`.

| Rule | `subject_prefix` | `claims` | Reviews it allows |
|---|---|---|---|
| **Default branch only** (public repos) | `repo:OWNER/REPO:ref:refs/heads/main` | `repository_owner: OWNER`, `ref: refs/heads/main` | `/claude-review` comments and manual runs |
| **Whole repo** (private repos) | `repo:OWNER/REPO:*` | `repository_owner: OWNER` | Also automatic reviews on PR open (uncomment `pull_request` in the workflow) |

Anthropic's docs warn that a rule matching `pull_request` runs can also match runs from forks, so anyone who can
open a PR could get a token. Use the default-branch rule for public repos. If you also want automatic reviews
there, pass the API key secret on PR events (forks never receive secrets), as this repo's own
[`claude-review.yml`](.github/workflows/claude-review.yml) does.

If the exchange fails, the job log shows the CLI's error. *Console → Workload identity → Authentication history*
shows the reason; `match_subject_prefix` means the rule's subject doesn't match the event.

## Cost

You pay for tokens on the model you choose. Prompt caching across agent turns is automatic.
Rough estimate: $0.10–$0.50 per review on Sonnet 5.5 at medium effort for a typical PR. The
actual cost is in each review's footer and in the job summary. To spend less, use `model: claude-haiku-5-5`,
`effort: low`, keep `synchronize` off, and rely on `/claude-review` for re-reviews.

## Security and data handling

- **No PHI.** The API org that holds plan credits is not HIPAA-ready, so keep participant data out.
  Add your fixture or export paths to `exclude`; matching files are deleted before the agent starts.
- **PR code is never executed.** The agent has only Read, Grep and Glob. It has no shell, no web access and no edit tools.
- **Sandbox.** A default-deny hook allows tool calls only inside the checkout. Before the agent starts, the bot deletes `.git` and every symlink.
  The checkout is made without persisted credentials. Repo-level `.claude/` settings, hooks, `CLAUDE.md`,
  skills and `.mcp.json` from the PR are **not** loaded.
- **Secrets.** GitHub tokens and the OIDC request token are removed from the agent's environment, and the OIDC token
  file sits outside the checkout where the agent can't read it. All output is scrubbed for API keys,
  GitHub tokens, JWTs and private keys before it's posted.
- **Prompt injection.** PR text and code are marked as untrusted. The worst a malicious PR can do is make the review's comments wrong or misleading.
- **Fork PRs.** GitHub doesn't pass secrets to `pull_request` runs from forks, so automatic reviews skip them.
  A maintainer can comment `/claude-review` after looking at the diff.
- Don't trigger this action from `pull_request_target`.

## Organization repos

- The action lives in a **public** repo, so private and internal org repos can use it. Org repos can't use an action from a private personal repo.
- If the org restricts which actions may run (*Org settings → Actions → General → Policies*), an admin needs to allow
  `jsubida/claude-pr-review@*`. The alternative is to fork this repo into the org and point workflows at the fork.
- Pin `@v1` for updates within v1, or a commit SHA for strict reproducibility.

## Local dry run

The bot deletes `.git`, symlinks and excluded files in the directory it reviews, so only point it at a throwaway clone.

```bash
python -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt
git clone --depth 50 https://github.com/OWNER/REPO /tmp/review-src && (cd /tmp/review-src && gh pr checkout 123)
GITHUB_REPOSITORY=OWNER/REPO CPR_GITHUB_TOKEN="$(gh auth token)" ANTHROPIC_API_KEY=sk-ant-... \
CPR_PR_NUMBER=123 CPR_SRC_DIR=/tmp/review-src CPR_SCRATCH_CHECKOUT=1 CPR_DRY_RUN=true \
python -m pr_review run
```

## Development

```bash
pip install pytest && python -m pytest -q
```

Layout: `action.yml` (composite action) → `pr_review/main.py` (event handling, posting) →
`agent.py` (Agent SDK call, prompt, output schema), `guard.py` (sandbox, redaction), `diff.py` (patch parsing,
comment anchoring), `federation.py` (OIDC token refresh), `github.py` (REST client).

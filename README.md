<!-- markdownlint-disable MD033 MD041 -->
<div align="center">

# Azure DevOps ↔ GitHub Bidirectional Sync

**A grounded, opinionated reference implementation for keeping an Azure DevOps repository
and a GitHub mirror in sync — branches, pull requests, comments, reviews, and statuses —
with Azure DevOps as the authoritative system.**

[![CI](https://github.com/evtapps/azure-devops-github-bidirectional-sync/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/evtapps/azure-devops-github-bidirectional-sync/actions/workflows/ci.yml)
[![CodeQL](https://github.com/evtapps/azure-devops-github-bidirectional-sync/actions/workflows/codeql.yml/badge.svg?branch=main)](https://github.com/evtapps/azure-devops-github-bidirectional-sync/actions/workflows/codeql.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-261230.svg)](https://docs.astral.sh/ruff/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen)](https://pre-commit.com/)

</div>

> [!IMPORTANT]
> **Project status — reference implementation.**
> `ado-gh-sync` runs in a single documented production topology and is
> deliberately narrow in scope. It is not a hardened multi-tenant product.
> Before any deployment that accepts traffic from an untrusted network,
> read [`SECURITY.md`](SECURITY.md) and [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md).

## Table of contents

- [Why this exists](#why-this-exists)
- [What it does](#what-it-does)
- [Architecture in one picture](#architecture-in-one-picture)
- [Design principles](#design-principles)
- [Product-level constraints](#product-level-constraints)
- [Quickstart](#quickstart)
- [Required credentials](#required-credentials)
- [Configuration](#configuration)
- [How branch sync works](#how-branch-sync-works)
- [How PR sync works](#how-pr-sync-works)
- [Merge-strategy behavior](#merge-strategy-behavior)
- [Comments, reviews, and statuses](#comments-reviews-and-statuses)
- [Operational behavior](#operational-behavior)
- [Known limitations](#known-limitations)
- [Documentation](#documentation)
- [Contributing](#contributing)
- [Security](#security)
- [License](#license)
- [Acknowledgments](#acknowledgments)

---

## Why this exists

Many organizations adopt GitHub for visibility, marketplace integrations,
and developer ergonomics — but keep mission-critical Git on Azure DevOps
for policy, compliance, or pipeline reasons. Tools that "mirror" Azure
DevOps to GitHub typically handle Git refs but leave humans stranded:
review conversations live on whichever side a developer happened to open,
PR state drifts, and audit trails fragment.

`ado-gh-sync` is the **smallest production-grade service that keeps both
sides truly in sync** — refs *and* PRs *and* comments *and* statuses —
without ever destructively rewriting human work on the non-authoritative
side.

It is designed for the team that wants their developers to be able to
review on GitHub while keeping Azure DevOps as the single, audited source
of truth for what actually merges.

## What it does

`ado-gh-sync` synchronizes:

- **Git branches and tags**, by mirroring refs through `git fetch` and
  `git push` against a local bare mirror.
- **Pull requests** in both directions — creation, title, description,
  state, draft toggle, completion.
- **Reviewers** — Azure DevOps reviewers ↔ GitHub requested reviewers,
  and Azure DevOps reviewer votes published as GitHub commit statuses
  named `ado-review/<reviewer>`.
- **Commit statuses and check runs** between systems, deduplicated to
  avoid status spam.
- **PR comment threads** — Azure DevOps file threads become GitHub
  review threads (or fallback transcript comments when the diff context
  is stale); Azure DevOps *general* threads become single
  bot-maintained "transcript" comments on the GitHub side, with
  slash-command replies that route back into the original Azure DevOps
  thread.
- **Thread resolution state** in both directions.
- **Missed and out-of-order webhook deliveries**, repaired by a
  built-in periodic reconciler that runs as a daemon thread inside the
  FastAPI process.
- **Loop prevention and delivery idempotency**, via inline HTML-comment
  markers, a short-TTL echo table, and a unique `delivery_id` index.

## Architecture in one picture

```mermaid
flowchart LR
    subgraph ADO["Azure DevOps (authoritative)"]
        AdoRepo[Repository]
        AdoPR[Pull Request]
        AdoHook[Service Hook]
        AdoRepo --> AdoHook
        AdoPR --> AdoHook
    end

    subgraph Service["ado-gh-sync (single-replica FastAPI + Postgres)"]
        Web[Webhook endpoints<br/>/webhooks/ado<br/>/webhooks/github]
        Engine[SyncEngine<br/>coordinator]
        Mirror[Local bare<br/>git mirror]
        Reconciler[Reconcile worker<br/>daemon thread]
        DB[(Postgres<br/>idempotency,<br/>maps, echoes)]

        Web --> Engine
        Engine --> Mirror
        Engine --> DB
        Reconciler --> Engine
    end

    subgraph GH["GitHub (mirror)"]
        GhRepo[Mirror repo]
        GhPR[Mirrored Pull Request]
        GhApp[GitHub App webhook]
        GhRepo --> GhApp
        GhPR --> GhApp
    end

    AdoHook -- webhook --> Web
    GhApp   -- webhook --> Web

    Mirror -- "git push refs" --> GhRepo
    Mirror -- "git push refs (protected ADO-wins)" --> AdoRepo
    Engine -- "REST API: PRs, comments, statuses" --> GhRepo
    Engine -- "REST API: PRs, comments, statuses" --> AdoRepo

    Reconciler -. "every RECONCILE_INTERVAL_SECONDS" .-> Engine
```

The full diagram, including the marker/echo loop-prevention path and the
reconciler's repair loop, lives in
[`docs/01-architecture.md`](docs/01-architecture.md).

## Design principles

### 1. Azure DevOps is authoritative

This service is intentionally opinionated:

- Protected branches are **ADO-wins** — divergence is reconciled by
  force-pushing GitHub back to Azure DevOps.
- PR completion is **ADO-wins** — merges happen in Azure DevOps; GitHub
  is reflected.
- On divergence of *non-protected* refs, the service does **not**
  force-push. It records divergence in `RefState` and waits for a
  human.

### 2. Git data and collaboration data travel through different pipes

- **Git objects and refs** are mirrored with the Git protocol via a
  local bare mirror.
- **PRs, comments, reviewer votes, thread resolution, and statuses**
  are synchronized through the GitHub and Azure DevOps REST/GraphQL
  APIs.

That split is what makes the system practical and reliable.

### 3. Model mismatches are handled explicitly

GitHub and Azure DevOps do not model PR collaboration in exactly the
same way. The service handles this with explicit mappings:

- **ADO file threads** ↔ **GitHub review threads/comments**
- **ADO general threads** → **GitHub issue-comment transcript mirrors**
- **GitHub issue comments** → **ADO general thread roots**
- **GitHub replies to ADO general threads** → slash commands inside
  GitHub issue comments:
  - `/ado-thread-reply <thread_id> your reply`
  - `/ado-thread-resolve <thread_id>`
  - `/ado-thread-reopen <thread_id>`

## Product-level constraints

This service works best when you adopt the following rules:

1. Teams do real merge completion in Azure DevOps.
2. GitHub protected branches should block direct human pushes and
   human merges on the mirror repo.
3. GitHub PRs are mirrors or collaboration surfaces, not the merge
   authority.
4. Use **same-repository** pull requests for GitHub → ADO creation.
   Fork-based PRs are intentionally not supported by this reference
   implementation (see [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md)).
5. ADO → GitHub cannot create native GitHub approvals on behalf of
   real humans in service-account mode. Instead:
   - mapped ADO reviewers are requested on GitHub when possible,
   - ADO reviewer votes are published as GitHub commit statuses such
     as `ado-review/<reviewer>`.

## Quickstart

The fastest path to a working dev loop on your laptop:

```bash
git clone https://github.com/evtapps/azure-devops-github-bidirectional-sync.git
cd azure-devops-github-bidirectional-sync

cp .env.example .env
# Fill in GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY, GITHUB_WEBHOOK_SECRET,
# AZDO_PAT or AZDO_BEARER_TOKEN, AZDO_WEBHOOK_USERNAME, AZDO_WEBHOOK_PASSWORD.

docker compose up --build -d
docker compose exec app ado-gh-sync init-db
docker compose exec app ado-gh-sync list-repo-pairs   # → []
```

Register your first repo pair:

```bash
docker compose exec app ado-gh-sync add-repo-pair \
  --name my-sync \
  --gh-owner my-org \
  --gh-repo my-repo \
  --ado-organization my-org \
  --ado-project my-project \
  --ado-repository-id 11111111-2222-3333-4444-555555555555 \
  --ado-repository-name my-repo \
  --default-branch refs/heads/main \
  --protected-branches main,master,release/*,hotfix/* \
  --allow-gh-feature-branch-pushes \
  --allow-gh-pr-creation
```

Add reviewer identity mappings:

```bash
docker compose exec app ado-gh-sync add-user-mapping \
  --repo-pair-id 1 \
  --ado-unique-name alice@example.com \
  --ado-display-name "Alice Doe" \
  --gh-login alice \
  --gh-display-name "Alice Doe"
```

For the full ~45-minute end-to-end first-repo path (GitHub App creation,
ADO Service Hooks, smoke tests), follow
[`docs/12-quickstart-first-repo.md`](docs/12-quickstart-first-repo.md).
For multi-pair scale and day-2 operations, follow
[`docs/11-devops-rollout-runbook.md`](docs/11-devops-rollout-runbook.md).

### Run from source (no Docker)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

export PYTHONPATH=src
ado-gh-sync init-db
uvicorn ado_gh_sync.main:app --app-dir src --reload
```

## Required credentials

### GitHub

Create a **GitHub App** with at least these repository permissions:

| Permission | Access |
|---|---|
| Pull requests | Read & write |
| Contents | Read & write |
| Issues | Read & write |
| Metadata | Read-only |
| Checks | Read |
| Commit statuses | Read & write |

Configure the App's webhook URL to `https://<your-sync-host>/webhooks/github`
and subscribe to: **Push, Create, Delete, Pull request, Pull request review,
Pull request review comment, Pull request review thread, Issue comment,
Status, Check run.**

Set `GITHUB_WEBHOOK_SECRET` to the shared secret you configured on the App,
and place the App private key in `GITHUB_APP_PRIVATE_KEY`.

### Azure DevOps

For outbound REST calls, prefer `AZDO_BEARER_TOKEN`
(Microsoft Entra / managed identity / service principal) over a
long-lived PAT in `AZDO_PAT`.

For inbound webhooks, point Azure DevOps Service Hooks to
`https://<your-sync-host>/webhooks/ado`, authenticate with HTTP Basic
using `AZDO_WEBHOOK_USERNAME` / `AZDO_WEBHOOK_PASSWORD`, and optionally
require a shared-secret header via
`AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME` and
`AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE`.

Subscribe to at least:

- `git.push`
- `git.pullrequest.created`
- `git.pullrequest.updated`
- `ms.vss-code.git-pullrequest-comment-event`

## Configuration

Start from [`.env.example`](.env.example). The variables most commonly
adjusted:

| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | `sqlite:////data/ado-gh-sync.db` | Use a Postgres URL in production. |
| `MIRROR_ROOT` | `/data/mirrors` | Where bare mirrors live. Bind a volume here. |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Public-facing URL of this service. |
| `RECONCILE_INTERVAL_SECONDS` | `60` | Reconcile cadence. Scale up for many pairs to stay under GitHub's rate limit. |
| `PROTECTED_BRANCH_PATTERNS` | `main,master,release/*,hotfix/*` | **CSV**, not JSON — see [`docs/09 §1.6`](docs/09-deployment-and-operations.md). |
| `ALLOW_GITHUB_FEATURE_BRANCH_PUSHES` | `true` | Default per-pair policy; can be overridden per repo pair. |
| `ALLOW_GITHUB_PR_CREATION` | `true` | Default per-pair policy. |
| `ALLOW_GITHUB_CLOSE_TO_ADO` | `false` | Default per-pair policy. |
| `ALLOW_GITHUB_MERGE_TO_ADO` | `false` | Default per-pair policy. |
| `GITHUB_APP_ID` | — | Required. |
| `GITHUB_APP_PRIVATE_KEY` | — | PEM, escaped newlines accepted. |
| `GITHUB_WEBHOOK_SECRET` | — | Required. |
| `GITHUB_BOT_LOGIN` | — | Strongly recommended for loop prevention. |
| `AZDO_BEARER_TOKEN` *or* `AZDO_PAT` | — | One is required. Bearer wins if both are set. |
| `AZDO_WEBHOOK_USERNAME` / `AZDO_WEBHOOK_PASSWORD` | — | Required for inbound webhooks. |

> **Restart on env change.** `Settings` are cached for the lifetime of the
> process (`config.get_settings` uses `@lru_cache`). After editing `.env`
> run `docker compose up -d --force-recreate app` (or
> `docker compose restart app`).

The complete reference, including pool sizing, advanced flags, and parsing
semantics, lives in
[`docs/09-deployment-and-operations.md`](docs/09-deployment-and-operations.md).

## How branch sync works

### Protected branches

- Azure DevOps always wins.
- If the protected ref differs between Azure DevOps and GitHub, the
  service pushes Azure DevOps → GitHub.
- If the histories diverge, the service force-pushes GitHub back to
  Azure DevOps on protected refs.

### Non-protected branches

- Fast-forward Azure DevOps → GitHub is mirrored automatically.
- Fast-forward GitHub → Azure DevOps is mirrored automatically *when
  enabled per pair*.
- Divergence is recorded in `RefState.divergence_detected` and not
  force-pushed by default. A human resolves it in Azure DevOps; the next
  reconcile sweep then propagates the resolved state.

This gives you real two-way sync for feature branches without risking
silent destructive rewrites.

## How PR sync works

### Azure DevOps → GitHub

When an Azure DevOps PR appears or changes:

- source and target refs are reconciled first;
- a GitHub PR is created or updated;
- mapped reviewers are requested on GitHub;
- Azure DevOps reviewer votes become GitHub commit statuses;
- Azure DevOps general threads become bot-maintained transcript
  comments on the GitHub PR;
- Azure DevOps file threads become GitHub review comments when the
  diff context is still valid;
- Azure DevOps thread resolution maps to GitHub thread resolved /
  unresolved state.

### GitHub → Azure DevOps

When a GitHub PR appears or changes:

- if allowed and unmapped, an Azure DevOps PR is created;
- title / body changes propagate to Azure DevOps;
- mapped requested reviewers are added to Azure DevOps;
- GitHub reviews update Azure DevOps reviewer votes;
- GitHub issue comments become Azure DevOps general threads;
- GitHub review comments become Azure DevOps file threads;
- GitHub check runs and commit statuses become Azure DevOps PR
  statuses.

## Merge-strategy behavior

Azure DevOps merge completion stays authoritative.

- `noFastForward` merge commit: the resulting target branch is
  mirrored, and GitHub can usually infer the PR as merged by indirect
  merge.
- `squash`, `rebase`, `rebaseMerge`: the authoritative Git refs are
  mirrored, then the GitHub PR is **explicitly closed with an
  explanatory note** because GitHub cannot be marked merged without
  changing Git history there.

## Comments, reviews, and statuses

### General threads

Azure DevOps general threads are mirrored to GitHub as a single
bot-maintained transcript issue comment. GitHub users reply back into
the Azure DevOps thread with:

```text
/ado-thread-reply 1234 This is my reply
/ado-thread-resolve 1234
/ado-thread-reopen 1234
```

### File threads

- Azure DevOps file threads attempt to become real GitHub review
  threads.
- If the diff mapping is no longer valid, they fall back to a normal
  GitHub PR comment transcript.
- GitHub review-comment roots create Azure DevOps file threads.
- GitHub replies become Azure DevOps thread comments.
- Because GitHub review-comment replies cannot nest infinitely, deeper
  Azure DevOps reply trees are flattened to the root GitHub review
  thread when mirrored back.

### Statuses

- Azure DevOps reviewer votes → GitHub commit statuses
  `ado-review/<reviewer>`.
- Azure DevOps PR statuses → GitHub commit statuses
  `ado-status/<genre>/<name>`.
- GitHub commit statuses → Azure DevOps PR statuses, genre
  `github-sync`.
- GitHub check runs → Azure DevOps PR statuses, genre `github-sync`.

Loop prevention ignores statuses that the service itself already
mirrored.

## Operational behavior

### Webhooks are not enough by themselves

The service also runs a periodic reconciler. This is intentional. It
repairs:

- missed deliveries,
- out-of-order deliveries,
- transient API failures,
- webhook-time race conditions.

Webhooks are the fast path; the reconciler is the truth.

### Local mirror cache

Each repo pair gets a local bare mirror under `MIRROR_ROOT`. This
makes ref sync efficient and lets the service reason about fast-forward
vs. divergence using native Git ancestry checks (`merge-base
--is-ancestor`).

## Known limitations

1. **Fork-based GitHub PRs are not supported.**
2. **Azure DevOps → GitHub cannot submit native GitHub approvals as
   individual humans** in service-account mode.
3. **GitHub general PR comments are not truly threaded**, so Azure
   DevOps general threads use transcript comments plus slash commands.
4. **Some historic line comments cannot be recreated as native review
   comments** if the diff context no longer exists; the service falls
   back to a transcript comment.
5. **The implementation is intentionally conservative on branch
   divergence** and requires manual intervention rather than
   destructive automatic rewrites on non-protected refs.

The full risk register lives in
[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md) (`F-01`
through the current head). It is the most important doc to read before
production deployment.

## Documentation

The [`docs/`](docs) tree is the authoritative, implementation-grounded
reference. Every claim cites a source file and line range.

| # | Doc | When to read it |
|---|---|---|
| 01 | [Architecture](docs/01-architecture.md) | The big picture. **Start here.** |
| 02 | [Data model](docs/02-data-model.md) | Understanding persisted state. |
| 03 | [Git mirror & ref sync](docs/03-git-mirror.md) | Branch / tag debugging. |
| 04 | [Sync engine](docs/04-sync-engine.md) | PRs, threads, reviews, statuses. |
| 05 | [Markers & loop prevention](docs/05-markers-and-loop-prevention.md) | Echoes, slash commands. |
| 06 | [Webhooks](docs/06-webhooks.md) | Endpoint wiring and auth. |
| 07 | [API clients](docs/07-api-clients.md) | What REST surface is actually used. |
| 08 | [Reconciler](docs/08-reconciler.md) | The non-webhook repair path. |
| 09 | [Deployment & operations](docs/09-deployment-and-operations.md) | Config, runbook, parsing semantics. |
| 10 | [Flaws & risks](docs/10-flaws-and-risks.md) | **Read before production.** |
| 11 | [DevOps rollout runbook](docs/11-devops-rollout-runbook.md) | End-to-end onboarding. |
| 12 | [Quickstart: first repo](docs/12-quickstart-first-repo.md) | Condensed ~45-minute path. |
| 13 | [Azure DevOps pipeline example](docs/13-azure-devops-pipeline-example.md) | One worked deployment topology. Reference only. |
| —  | [Maintainers' guide](docs/MAINTAINERS.md) | For architectural contributors. |

## Contributing

We welcome bug fixes, documentation improvements, and well-scoped
quality-of-life PRs. Architectural rewrites should start with a
[Discussion](https://github.com/evtapps/azure-devops-github-bidirectional-sync/discussions).

Read [`CONTRIBUTING.md`](CONTRIBUTING.md) for the development setup,
code style, commit conventions, and PR checklist; and
[`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md) for community expectations.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install
pytest tests/ -v
ruff check . && ruff format --check .
```

## Security

Do **not** open public GitHub issues for security vulnerabilities. Use a
[private GitHub Security Advisory](https://github.com/evtapps/azure-devops-github-bidirectional-sync/security/advisories/new),
or follow the disclosure process in [`SECURITY.md`](SECURITY.md). Known
weaknesses (F-01 through F-37) are catalogued in
[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md).

## License

MIT — see [`LICENSE`](LICENSE).

## Acknowledgments

Built on [FastAPI](https://fastapi.tiangolo.com/),
[SQLAlchemy](https://www.sqlalchemy.org/),
[Pydantic](https://docs.pydantic.dev/),
[PyJWT](https://pyjwt.readthedocs.io/), and the Azure DevOps and GitHub
REST and GraphQL APIs. Lint and format by [ruff](https://docs.astral.sh/ruff/).

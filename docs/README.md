# ado-gh-sync — Technical Documentation

This directory is the authoritative, implementation-grounded reference for the
`ado-gh-sync` service. Every claim in these files is traceable to a concrete
source location in `src/ado_gh_sync/`. Where something is a judgement call,
speculation, or known gap, it is called out explicitly.

## Scope and audience

These documents are written for engineers who are:

1. Onboarding to the service and need to understand **what it does and why**,
2. Debugging a production incident and need a **ground-truth map from
   observed behavior to code path**, or
3. Evaluating the design critically for **architectural flaws, race
   conditions, or security weaknesses**.

They are intentionally grounded in the code. Every doc cites
`file.py:line_number` so claims can be audited. If a behaviour is described
here that does not match the source, the source wins and the docs should be
fixed.

## Reading order

| # | Topic | Read this when |
|---|-------|----------------|
| [01](01-architecture.md) | System architecture | You want the big picture and the design invariants. **Start here.** |
| [02](02-data-model.md) | Data model | You need to understand how state is persisted and which tables link to which. |
| [03](03-git-mirror.md) | Git mirror & ref sync | You are debugging branches/tags, divergence, force pushes, or deletions. |
| [04](04-sync-engine.md) | Sync engine (PRs, threads, reviews, statuses) | You are debugging PR creation, comment mirroring, reviewer votes, or merge handling. |
| [05](05-markers-and-loop-prevention.md) | Markers, echoes, slash commands | You see a loop or an event being swallowed and want to know why. |
| [06](06-webhooks.md) | Webhook endpoints & auth | You are wiring up webhooks or chasing a dropped delivery. |
| [07](07-api-clients.md) | GitHub / Azure DevOps REST clients | You need to know what API surface the service actually calls. |
| [08](08-reconciler.md) | Periodic reconciler | You want to understand the non-webhook repair path. |
| [09](09-deployment-and-operations.md) | Config, Docker, CLI, runbook | You are deploying, bootstrapping, or running day-2 operations. |
| [10](10-flaws-and-risks.md) | Known flaws, risks, and open issues | You are hardening the service or doing a security / design review. |
| [11](11-devops-rollout-runbook.md) | DevOps rollout runbook (multi-repo) | You are the DevOps team being handed the service. End-to-end process to deploy, onboard each repo pair, and scale to ~30-40 pairs. |
| [12](12-quickstart-first-repo.md) | Quickstart: first repo running | You want the condensed command-by-command checklist to get one repo pair syncing from scratch (~45 min). |
| [13](13-azure-devops-pipeline-example.md) | Azure DevOps pipeline (example) | You are evaluating one specific deployment topology — Azure DevOps Pipelines → AKS. **Reference only**, not the supported public CI. |
| [MAINTAINERS](MAINTAINERS.md) | Maintainers' guide | You are making non-trivial changes — architecture, sync engine, markers, settings. Captures invariants, gotchas, and the module map. |

## Source-code map (cross reference)

```
src/ado_gh_sync/
├── __main__.py            # entry point for `python -m ado_gh_sync`
├── main.py                # FastAPI app + ReconcileWorker lifespan  → docs 01, 08
├── webhooks.py            # /webhooks/github, /webhooks/ado         → docs 06
├── sync_engine.py         # SyncEngine — the coordinator            → docs 04, 05
├── clients_github.py      # GitHub REST + GraphQL client            → docs 07
├── clients_azure.py       # Azure DevOps REST client                → docs 07
├── gitmirror.py           # local bare mirror + git plumbing        → docs 03
├── markers.py             # HTML-comment markers + slash commands   → docs 05
├── models.py              # SQLAlchemy ORM models                   → docs 02
├── database.py            # engine + session_scope                  → docs 02
├── config.py              # pydantic Settings                       → docs 09
├── utils.py               # signature verify, mapping helpers       → docs 04, 05, 06
├── cli.py                 # admin CLI                               → docs 09
└── scripts/bootstrap_local.sh
```

## Conventions used across the docs

- **Diagrams** are Mermaid flowcharts/sequence diagrams (render natively on
  GitHub, GitLab, and most Markdown viewers).
- **Line-number citations** use `file:line` (e.g. `sync_engine.py:495`).
- Callouts:
  - **Invariant** — property the code relies on and must be preserved.
  - **Gotcha** — non-obvious behavior that has bitten or will bite someone.
  - **Flaw** — a likely defect or design weakness, cross-referenced to
    [10-flaws-and-risks.md](10-flaws-and-risks.md).
- The phrase **"ADO"** throughout is shorthand for Azure DevOps.

## Where to go when you have a specific question

- *"A branch I pushed to GitHub didn't appear in ADO"* →
  [03-git-mirror.md](03-git-mirror.md) + [08-reconciler.md](08-reconciler.md).
- *"A comment I wrote appeared twice / appeared as the bot"* →
  [05-markers-and-loop-prevention.md](05-markers-and-loop-prevention.md).
- *"An ADO PR completion didn't close the GitHub PR"* →
  [04-sync-engine.md](04-sync-engine.md) §Merge completion.
- *"My webhook returns 401"* →
  [06-webhooks.md](06-webhooks.md).
- *"Does the service handle fork PRs?"* → No. See
  [10-flaws-and-risks.md](10-flaws-and-risks.md).

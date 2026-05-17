# Maintainers' Guide

> **Audience:** maintainers and contributors making non-trivial,
> architecture-touching changes to `ado-gh-sync`. If you are onboarding
> as a user or operator, start with [README.md](../README.md) and the
> numbered docs in [docs/README.md](README.md) — they are the entry path
> for everyday use.
>
> This guide collects the load-bearing invariants, design splits,
> gotchas, and module map that every long-lived contributor eventually
> learns. It is intentionally pragmatic and code-grounded; treat the
> sources in `src/ado_gh_sync/` as authoritative and update this file
> when the code shifts.

## Commands

The service has only a tiny `unittest`-based regression suite (under
`tests/`) for settings parsing. Common workflows:

```bash
# Docker (standard path — brings up Postgres + app)
docker compose up --build -d
docker compose exec app python -m ado_gh_sync init-db
docker compose exec app python -m ado_gh_sync add-repo-pair --name ... --gh-owner ... ...
docker compose exec app python -m ado_gh_sync add-user-mapping --repo-pair-id 1 ...
docker compose exec app python -m ado_gh_sync list-repo-pairs

# Local Python run (SQLite fallback unless DATABASE_URL is set)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=src
python -m ado_gh_sync init-db
uvicorn ado_gh_sync.main:app --app-dir src --reload

# Disable the periodic reconciler (e.g. when debugging a single webhook path)
DISABLE_RECONCILE_WORKER=1 uvicorn ado_gh_sync.main:app --app-dir src --reload

# Run the regression tests (Python 3.12 venv, deps from requirements.txt)
python -m unittest discover -s tests -v
```

All CLI subcommands live in `src/ado_gh_sync/cli.py` and are dispatched through `python -m ado_gh_sync <subcommand>`.

## Architecture

This is a **bi-directional sync service with Azure DevOps as the authoritative system**. Everything in the codebase derives from two non-obvious design splits.

### Split 1: Git data vs. collaboration data travel through different pipes

- **Git refs** (branches, tags) are synced through the Git protocol via a local bare mirror managed by `gitmirror.GitMirrorManager`. Each repo pair has a mirror at `MIRROR_ROOT/<slug>.git`, and ADO/GitHub are tracked as remotes `ado/` and `gh/`. Ancestry checks (`merge-base --is-ancestor`) distinguish fast-forward from divergence — this is what enables non-destructive non-protected-ref sync.
- **PRs, comments, reviewer votes, thread state, statuses** are synced via REST APIs in `clients_azure.AzureDevOpsClient` and `clients_github.GitHubClient`. GitHub auth goes through a GitHub App → installation token flow (`clients_github.py`); ADO auth uses PAT or Entra bearer.

If you're touching ref-level behavior, work in `gitmirror.py`. If you're touching collaboration behavior, work in `sync_engine.py` and the REST clients.

### Split 2: ADO and GitHub have asymmetric PR/thread models, reconciled explicitly

This is the reason `sync_engine.py` is the largest file (~78KB) and why the codebase has so many edge cases:

- **ADO file threads ↔ GitHub review threads** — attempts native mapping, falls back to a plain PR comment when the diff context is stale (see `render_file_thread_fallback_comment` in `markers.py`).
- **ADO general threads → GitHub transcript comments** — GitHub has no native equivalent. The service mirrors each ADO general thread as a single bot-maintained "transcript" issue comment, and GitHub users reply *back* using slash commands parsed in `markers.parse_ado_thread_command`: `/ado-thread-reply <id>`, `/ado-thread-resolve <id>`, `/ado-thread-reopen <id>`.
- **Merge strategies** — ADO `noFastForward` merges allow GitHub to infer "merged"; `squash`/`rebase`/`rebaseMerge` cannot (Git history differs), so the GitHub PR gets explicitly closed with a note. See merge-completion handling in `sync_engine.py`.

### Loop prevention: the marker + echo pattern

Every mirrored body (PR description, comment, transcript) is rendered with an HTML-comment marker like `<!-- ado-gh-sync {"v":1,"type":"comment","source":"ado",...} -->`. Functions in `markers.py` are the **only** sources of user-visible text written to the other system — always go through `render_*` + `append_marker` to guarantee the marker is present.

Two complementary mechanisms prevent echo:
1. `markers.extract_marker` — decoding a marker on inbound webhook content lets the engine recognize "this thing came from us" and skip it.
2. `EchoOperation` table — short-TTL rows (`record_echo` / `consume_echo` in `sync_engine.py`) suppress the *next* inbound event after we wrote something, for categories where the marker approach isn't sufficient (e.g. statuses, which have no body).

When adding a new mirrored resource type, you must update **both**: render with a marker, and record+consume an echo.

### Delivery idempotency

`Delivery` table (unique on `source, delivery_id`) ensures each webhook is processed at most once. `record_delivery` returns `False` on duplicate; webhook handlers bail out in that case.

### Periodic reconciliation is not optional

`main.ReconcileWorker` is a daemon thread started by FastAPI lifespan and calling `SyncEngine.reconcile_all()` every `RECONCILE_INTERVAL_SECONDS`. It exists because webhooks miss, arrive out of order, and silently fail. If you add a new sync code path, make sure the reconciler would eventually reach the same state — webhooks alone are insufficient.

Set `DISABLE_RECONCILE_WORKER=1` in the environment to skip it during local debugging.

### Settings parse at module import — and `pydantic-settings` JSON-decodes complex env values

`get_settings()` is called at module load by `main.py`, `database.py`, and `webhooks.py`. Any `Settings()` failure happens **before** logging is configured: the operator sees a bare stderr traceback and the container exits before the healthz endpoint binds. Two consequences when you touch `config.py`:

1. **For `list[T]`/`dict[K,V]`/`set[T]` fields backed by env**, pydantic-settings v2 JSON-decodes the env value *before* any `field_validator` runs. CSV like `main,release/*` raises `SettingsError`. Two acceptable patterns:
   - **JSON env** (default): document the env contract as `MY_VAR=["a","b"]`.
   - **CSV / custom string**: annotate the field with `Annotated[List[str], NoDecode]` and add a `@field_validator(..., mode='before')` that splits/strips. This is the pattern used by `protected_branch_patterns` (`config.py:26-28, 52-61`). Always pair it with a regression test in `tests/test_settings_*.py`.
2. **Anything that can fail at construction** (filesystem checks, required-field validation, etc.) should ideally move into the FastAPI `lifespan` so failures surface as structured logs rather than a stderr traceback. See `docs/10-flaws-and-risks.md` F-37 and `docs/09-deployment-and-operations.md` §1.6 for the full rationale.

### Entry points

- `main.py` — FastAPI app, lifespan, reconcile worker wiring
- `webhooks.py` — `/webhooks/github` (HMAC-SHA256 signature) and `/webhooks/ado` (HTTP Basic + optional shared-secret header). Both funnel into `SyncEngine.handle_github` / `handle_ado`.
- `sync_engine.py` — the coordinator; everything non-trivial lives here
- `cli.py` — admin CLI (init-db, add-repo-pair, add-user-mapping, list-repo-pairs)

### Data model (`models.py`)

- `RepoPair` — one row per synced repo pair; holds per-pair allow-flags (`allow_github_feature_branch_pushes`, `allow_github_pr_creation`, `allow_github_close_to_ado`, `allow_github_merge_to_ado`) and protected-branch patterns.
- `UserMapping` — ADO ↔ GitHub identity; reviewer mapping is per-pair.
- `PullRequestMap`, `ThreadMap`, `CommentMap` — mirror tables bridging IDs across systems. These are the lookup keys the engine uses to avoid re-creating resources it already mirrored.
- `RefState` — per-ref SHAs from both sides plus `divergence_detected`. Protected refs force-push ADO-wins; non-protected refs set this flag and *stop* rather than rewrite history.

### Protected vs. non-protected ref behavior

Protected branch matching uses `utils.is_protected_ref` with glob patterns (default `main,master,release/*,hotfix/*`). This is the main safety rail:
- protected: ADO wins, force-push if needed
- non-protected: fast-forward auto-mirrors, divergence is recorded and waits for a human

Don't add code paths that force-push non-protected refs without explicit per-pair opt-in.

# 09 — Deployment and Operations

This document covers how to configure, deploy, bootstrap, and operate
`ado-gh-sync` day-to-day.

## 1. Configuration surface

All configuration is loaded by `config.Settings`
(`src/ado_gh_sync/config.py`). It reads from the process environment
and/or a `.env` file in the working directory (Pydantic
`BaseSettings` behavior, with `extra='ignore'`).

For type-safe parsing rules — particularly **why `PROTECTED_BRANCH_PATTERNS`
is CSV and not a JSON array**, how to add new env-driven complex fields
without crashing the container at boot, and the restart semantics that
follow from `lru_cache` plus import-time loading — see [§1.6 Settings
parsing semantics](#16-settings-parsing-semantics-pydantic-settings-contract)
below.

### 1.1 General

| Env var | Default | Notes |
|---------|---------|-------|
| `APP_NAME` | `ado-gh-sync` | Used as User-Agent for outgoing HTTP. |
| `LOG_LEVEL` | `INFO` | Python logging level name. |
| `DATABASE_URL` | `sqlite:////data/ado-gh-sync.db` | Any SQLAlchemy URL. Postgres strongly recommended. |
| `MIRROR_ROOT` | `/data/mirrors` | Filesystem path for bare Git mirrors. Created on startup. |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Currently only stored in Settings; not used in code yet. |
| `RECONCILE_INTERVAL_SECONDS` | `120` | Period for `ReconcileWorker`. |

### 1.2 Default repo-pair policy

These become the **defaults** baked into the process. Per-pair values on
`RepoPair` override them where a field exists on the model.

| Env var | Default | Where |
|---------|---------|-------|
| `PROTECTED_BRANCH_PATTERNS` | `main,master,release/*,hotfix/*` | Fallback when `RepoPair.protected_branch_patterns_json` is empty (`sync_engine.py:161-162`). CSV only — parsed by the app's settings validator (`config.py:52-61`), with the field annotated `Annotated[List[str], NoDecode]` (`config.py:26-28`) to opt out of `pydantic-settings`' default JSON decoding. See [§1.6](#16-settings-parsing-semantics-pydantic-settings-contract) for the full rule set. Globs allowed (`release/*`). |
| `ALLOW_GITHUB_FEATURE_BRANCH_PUSHES` | `true` | Only used directly by `cli.add-repo-pair` as the `--allow-gh-feature-branch-pushes` default; per-pair override always wins at runtime. |
| `ALLOW_GITHUB_PR_CREATION` | `true` | Same as above. |
| `ALLOW_GITHUB_CLOSE_TO_ADO` | `false` | Same as above. |
| `ALLOW_GITHUB_MERGE_TO_ADO` | `false` | Same as above. |
| `SYNC_COMMIT_STATUSES` | `true` | Global flag; consulted at `sync_github_statuses_to_ado` (1477). |
| `SYNC_PR_STATUSES` | `true` | Global flag; consulted at `sync_ado_statuses_to_github` (884). |

### 1.3 GitHub credentials

| Env var | Required? | Purpose |
|---------|-----------|---------|
| `GITHUB_APP_ID` | yes, for GitHub REST | `iss` in App JWT. |
| `GITHUB_APP_PRIVATE_KEY` | yes, for GitHub REST | RSA PEM; can use `\n`-escaped newlines (the settings validator decodes them — `config.py:63-70`). |
| `GITHUB_WEBHOOK_SECRET` | yes, for webhook verification | HMAC secret. |
| `GITHUB_BOT_LOGIN` | recommended | e.g. `ado-github-sync[bot]`. Used as a backup loop-prevention check (`sync_engine.py:1058, 1203`). |
| `GITHUB_API_URL` | no | Default `https://api.github.com`. Override for GHES. |
| `GITHUB_GIT_BASE_URL` | no | Default `https://github.com`. Override for GHES. |
| `GITHUB_API_VERSION` | no | Default `2022-11-28`. |

### 1.4 Azure DevOps credentials

| Env var | Required? | Purpose |
|---------|-----------|---------|
| `AZDO_BEARER_TOKEN` *or* `AZDO_PAT` | one is required | REST API + Git over HTTPS auth. Bearer wins if both are set. |
| `AZDO_API_BASE_URL` | no | Default `https://dev.azure.com`. Override for Azure DevOps Server. |
| `AZDO_WEBHOOK_USERNAME` | yes | Basic auth user for `/webhooks/ado`. |
| `AZDO_WEBHOOK_PASSWORD` | yes | Basic auth password. |
| `AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME` | optional | Extra header name to require on every ADO webhook. |
| `AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE` | optional | Paired with the header name. |

**Invariant.** If neither `AZDO_BEARER_TOKEN` nor `AZDO_PAT` is set, every
ADO API call (REST or Git) raises at call time (`clients_azure.py:29`,
`gitmirror.py:59`). Configure one at startup and don't unset at runtime.

### 1.5 Operational toggles

| Env var | Behavior |
|---------|----------|
| `DISABLE_RECONCILE_WORKER` | `1`, `true`, `yes` (case insensitive) disables the background sweep. |

### 1.6 Settings parsing semantics (pydantic-settings contract)

Everything in this section is grounded in `config.py` and `requirements.txt`
(`pydantic>=2.9.0`, `pydantic-settings>=2.6.0`). It exists because a
mis-set `PROTECTED_BRANCH_PATTERNS` can crash the container at import
time — see the troubleshooting row in
[12-quickstart-first-repo.md §12](12-quickstart-first-repo.md#12-first-run-troubleshooting).

#### 1.6.1 Env type contract

`pydantic-settings` parses environment values **based on the field's
declared type**, applied **before** any `field_validator`:

| Field type | Env value treatment | Example env value |
|------------|---------------------|-------------------|
| `str`, `Optional[str]` | Verbatim string | `LOG_LEVEL=INFO` |
| `int` | Cast via `int()` | `RECONCILE_INTERVAL_SECONDS=900` |
| `bool` | Truthy strings: `1/true/yes/on` (case-insensitive) | `SYNC_PR_STATUSES=true` |
| `list[T]`, `dict[K,V]`, `set[T]`, sub-models | **JSON-decoded first**, then validated | `MY_LIST=["a","b"]` |
| `list[T]` annotated with `NoDecode` | Raw string handed to `field_validator` | `PROTECTED_BRANCH_PATTERNS=main,release/*` |

The fourth row is the foot-gun. With a plain `list[str]` and
`PROTECTED_BRANCH_PATTERNS=main,release/*`, the source tries
`json.loads("main,release/*")`, raises `JSONDecodeError`, and bubbles up
as `pydantic_settings.exceptions.SettingsError: error parsing value for
field …`. The `field_validator` never runs.

#### 1.6.2 Why we use `NoDecode`, not model-wide `enable_decoding=False`

`config.Settings` keeps the documented CSV operator UX by annotating the
one affected field:

```python
from typing import Annotated
from pydantic_settings import BaseSettings, NoDecode

protected_branch_patterns: Annotated[List[str], NoDecode] = Field(
    default_factory=lambda: ['main', 'master', 'release/*', 'hotfix/*']
)
```

This is deliberately field-scoped:

- **`NoDecode` (chosen).** Single field opts out of JSON decoding. Other
  current and future complex fields keep predictable JSON semantics. No
  surprise blast radius. (`config.py:26-28`.)
- **`SettingsConfigDict(enable_decoding=False)` (rejected).** Disables
  JSON decoding for *every* complex field on the model. Every future
  list/dict env field would silently start receiving raw strings unless
  explicitly re-opted-in with `ForceDecode`. Higher risk of subtle bugs.

If you add a new complex env field, choose:

- **JSON env values** (default, no extra wiring): document the operator
  contract as `MY_THING=["a","b"]` or `MY_THING={"k":"v"}`.
- **CSV / custom string format**: annotate the field with `NoDecode`
  *and* add a `field_validator(..., mode='before')` that parses the raw
  string. Mirror the pattern used by `protected_branch_patterns`
  (`config.py:26-28, 52-61`) and `github_app_private_key`
  (`config.py:39-40, 63-70`, the latter normalizes `\n`-escaped PEM
  newlines).

#### 1.6.3 Restart and cache semantics

`get_settings()` is decorated with `@lru_cache(maxsize=1)`
(`config.py:80-82`). The first call freezes the parsed `Settings`
instance for the lifetime of the process. Editing `.env` (or the
container's `environment:` block) requires:

```bash
docker compose up -d --force-recreate app
# or, if .env wasn't part of the build context change:
docker compose restart app
```

A bare `docker compose up -d` is **not** enough when only `.env`
changed, because the existing container's process has already cached
the old settings.

#### 1.6.4 Settings load happens at module import time

Three modules call `get_settings()` (or instantiate something that
does) **at module load**, before any logging is configured:

| Module | Line | Effect on import failure |
|--------|------|--------------------------|
| `main.py` | `settings = get_settings()` (`main.py:14`) | Uvicorn fails to import the FastAPI app and exits non-zero. |
| `database.py` | `ENGINE = make_engine()` → `get_settings()` (`database.py:16-24`) | Any importer of `database` (which includes `cli.py`, `sync_engine.py`, `webhooks.py`) fails before logging is set up. |
| `webhooks.py` | `engine = SyncEngine(get_settings())` (`webhooks.py:17`) | Same as above. (See also F-04: this is the second `SyncEngine` instance.) |

Consequences operators should know about:

- A `SettingsError` (or any other `Settings()` constructor error) is
  reported as a **bare Python traceback on stderr**, not as the
  service's structured log lines. Look at `docker compose logs app` for
  raw `Traceback (most recent call last):`, not for `INFO` lines.
- The healthz endpoint never starts serving in this state, so any
  health-check based ingress will keep failing closed.
- The `ReconcileWorker` is not running either; no background drift
  repair occurs until the container can boot.

A defensive refactor would lazy-load settings inside `lifespan` so
parse failures land in the structured logger and produce a deterministic
exit code. Tracked indirectly via [10-flaws-and-risks.md](10-flaws-and-risks.md)
F-37.

#### 1.6.5 `docker-compose.yml` env precedence

`docker-compose.yml` injects two values via `environment:` *in addition
to* `env_file: [.env]`:

```yaml
app:
  env_file: [.env]
  environment:
    DATABASE_URL: postgresql+psycopg://ado_gh_sync:ado_gh_sync@db:5432/ado_gh_sync
    MIRROR_ROOT: /data/mirrors
```

Process env > dotenv in pydantic-settings, so the values in
`environment:` **win** over whatever `.env` says for those two keys.
That's intentional (the compose stack is the only place where the
db service hostname is `db`), but it surprises operators who try to
override `DATABASE_URL` by editing `.env` and find it ignored. If you
need a different `DATABASE_URL`, edit `docker-compose.yml` (or use
`docker compose --env-file path/to/other.env up` plus an override
file).

#### 1.6.6 Regression coverage

`tests/test_settings_protected_branches.py` pins:

- CSV with globs parses to a clean list.
- Whitespace and empty entries are stripped.
- Missing env var falls back to the documented defaults.
- The CLI's `--protected-branches` default round-trips the parsed list
  through `cli.build_parser()` (this is the call site that crashed in
  the original failure mode).

Run with:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

When you add a new complex env field, add at least one regression test
in the same shape — it's a 5-line guard against the exact failure mode
this section exists to document.

## 2. Runtime prerequisites

- Python 3.12 (Dockerfile base).
- `git` available on `$PATH` (installed by the Dockerfile).
- A writable `MIRROR_ROOT` with enough space for **every ref's object
  graph** across all repo pairs. A busy monorepo can easily be multi-GB.
- Database connectivity.

## 3. Database

### 3.1 SQLite (default, dev only)

- `sqlite:////data/ado-gh-sync.db` — note the `////` (four slashes) for
  an absolute path.
- `check_same_thread=False` is set in `database.make_engine`
  (`database.py:19-21`) so the FastAPI request threads and the
  reconciler thread can share the engine.
- **Foreign key enforcement is off by default.** Schema declares
  cascades, but SQLite ignores them unless `PRAGMA foreign_keys = ON` is
  issued. This is *not* set by the code; cascading deletes will not work
  on SQLite. See [10-flaws-and-risks.md](10-flaws-and-risks.md).

### 3.2 PostgreSQL (production recommended)

Docker Compose defaults:

```yaml
DATABASE_URL: postgresql+psycopg://ado_gh_sync:ado_gh_sync@db:5432/ado_gh_sync
```

Uses `psycopg3` driver (`requirements.txt:8`).

### 3.3 Schema creation

`SyncEngine.init_db()` calls `Base.metadata.create_all(ENGINE)` — this
creates tables idempotently but **does not migrate** existing ones.
Changes to `models.py` that are not backward-compatible require manual
migration.

The CLI entry point:

```bash
python -m ado_gh_sync init-db
```

## 4. Docker Compose bring-up

From `docker-compose.yml`:

```yaml
services:
  db:
    image: postgres:17
    volumes: [postgres_data:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ado_gh_sync -d ado_gh_sync"]
  app:
    build: .
    depends_on:
      db: { condition: service_healthy }
    env_file: [.env]
    environment:
      DATABASE_URL: postgresql+psycopg://ado_gh_sync:ado_gh_sync@db:5432/ado_gh_sync
      MIRROR_ROOT: /data/mirrors
    volumes: [mirror_data:/data]
    ports: ["8000:8000"]
volumes:
  postgres_data: {}
  mirror_data: {}
```

```bash
cp .env.example .env
# edit .env
docker compose up --build -d

# one-time init
docker compose exec app python -m ado_gh_sync init-db

# configure a pair
docker compose exec app python -m ado_gh_sync add-repo-pair \
  --name my-sync \
  --gh-owner my-org --gh-repo my-repo \
  --ado-organization my-org \
  --ado-project my-project \
  --ado-repository-id 11111111-2222-3333-4444-555555555555 \
  --ado-repository-name my-repo \
  --default-branch refs/heads/main \
  --protected-branches 'main,master,release/*,hotfix/*' \
  --allow-gh-feature-branch-pushes \
  --allow-gh-pr-creation
```

## 5. Local Python run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONPATH=src
python -m ado_gh_sync init-db
uvicorn ado_gh_sync.main:app --app-dir src --reload
```

Without a `DATABASE_URL`, this falls back to SQLite at
`/data/ado-gh-sync.db` — you probably want to set
`DATABASE_URL=sqlite:///./dev.db` for local work.

## 6. CLI (`python -m ado_gh_sync …`)

All subcommands live in `src/ado_gh_sync/cli.py`.

### 6.1 `init-db`

Creates all tables and ensures `MIRROR_ROOT` exists.

### 6.2 `add-repo-pair`

| Flag | Required | Notes |
|------|:--------:|-------|
| `--name` | ✔ | Human-readable label |
| `--gh-owner`, `--gh-repo` | ✔ | Combined uniqueness constraint. |
| `--ado-organization`, `--ado-project`, `--ado-repository-id`, `--ado-repository-name` | ✔ | Repository id is a UUID on ADO; repository name is the clone name (used to build Git URLs). |
| `--default-branch` | defaults `refs/heads/main` | Stored but currently only informational. |
| `--protected-branches` | default from `PROTECTED_BRANCH_PATTERNS` | CSV, supports globs (e.g. `release/*`). |
| `--allow-gh-feature-branch-pushes` | off by default | Enables ADO-side ref creation/update from GH on non-protected refs. |
| `--allow-gh-pr-creation` | off by default | Enables reconciler-driven GH→ADO PR creation. |
| `--allow-gh-close-to-ado` | off by default | Propagate GH closed-unmerged → ADO abandoned. |
| `--allow-gh-merge-to-ado` | off by default | Only used to decide whether to log a warning; see [10-flaws-and-risks.md](10-flaws-and-risks.md). |

### 6.3 `list-repo-pairs`

Dumps a JSON object per pair (name, GH/ADO coords, flags, patterns).

### 6.4 `add-user-mapping`

Creates a `UserMapping` row for identity resolution. Any field may be
omitted, but a pair of ADO + GH identifiers is required for the mapping
to be useful. Lookups are by `gh_login` or `(ado_user_id OR
ado_unique_name)`.

## 7. Webhook wiring

See [06-webhooks.md](06-webhooks.md) for endpoint details. Operational
checklist:

- [ ] Deploy `ado-gh-sync` behind a reverse proxy with HTTPS.
- [ ] GitHub App → Webhook URL `https://<host>/webhooks/github`; Secret
      `GITHUB_WEBHOOK_SECRET`. Subscribe to the events listed in
      [06-webhooks.md](06-webhooks.md) §GitHub App subscription requirements.
- [ ] Install the App on the target GitHub repo.
- [ ] ADO Project → Service Hooks → add each of `git.push`,
      `git.pullrequest.created`, `git.pullrequest.updated`,
      `ms.vss-code.git-pullrequest-comment-event` with consumer URL
      `https://<host>/webhooks/ado` and Basic auth credentials matching
      `AZDO_WEBHOOK_USERNAME` / `AZDO_WEBHOOK_PASSWORD`. Optionally
      include the shared-secret header.
- [ ] Configure `RepoPair` via CLI.
- [ ] Configure at least one `UserMapping` per pair for every human who
      reviews on both systems (otherwise votes/reviewer requests will be
      silently dropped).

## 8. GitHub branch protection

Because this service treats ADO as the authoritative merge target, the
GitHub side should **not** be able to merge authoritatively. Recommended
settings on the GitHub repository:

- Require pull requests for all listed protected branches.
- Restrict who can push (ideally only the GitHub App).
- Require the `ado-review/*` statuses the service publishes.
- Disable "Allow merge commits" / "Allow squash merging" / "Allow rebase
  merging" on the mirror repo, or at minimum tightly limit it to
  administrative users.

These are *product* invariants — the service will warn if a GH merge
happens (`sync_engine.py:1024-1028`) but will not prevent it.

## 9. Runbook — common operational tasks

### 9.1 A new ref is diverged — `RefState.divergence_detected = true`

(Applies only to non-protected refs; protected refs are auto-reset to
ADO.)

1. Determine which side should win.
2. Fix the branch manually **on ADO** (the authoritative side).
3. Wait for the next reconciler tick, or force one by restarting the
   service.

Query the state:

```sql
SELECT ref_name, ado_sha, gh_sha, divergence_detected, last_error
  FROM ref_states
 WHERE repo_pair_id = :id AND divergence_detected = TRUE;
```

### 9.2 A webhook was lost

1. Either wait for the next reconciler tick (default 120 s) or,
2. Replay: GitHub → Settings → Webhooks → Recent Deliveries → Redeliver.
   The service will dedupe on `X-GitHub-Delivery` — **but only if the
   delivery id is the same**, which is the case for Redeliver.

### 9.3 A mirror got into a weird state

1. Stop the service.
2. Delete `$MIRROR_ROOT/<slug>.git/`.
3. Start the service. `ensure_repo` will recreate the bare repo on the
   next `fetch_all`.

No DB state needs to change; `RefState` will be overwritten on the next
reconcile.

### 9.4 A comment got duplicated on GitHub

Most likely causes (in order):

1. A marker got stripped somewhere the service does not control (e.g. a
   user edited the bot's transcript comment).
2. Two processes (e.g. two replicas) are racing. This service is *not*
   HA-safe; run a single replica.
3. An `EchoOperation` row expired before the webhook arrived (network
   delay > 600 s).

Workaround: delete the duplicate on GitHub by hand. The reconciler
will re-create the transcript mirror from ADO.

### 9.5 GitHub rate limit exceeded

Symptoms: `RuntimeError: GitHub API … failed: 403` with
`rate limit` in the text. The clients don't back off.

Mitigations:

- Increase `RECONCILE_INTERVAL_SECONDS`.
- Reduce active pairs or restrict subscribed webhook events.
- Add a retrying HTTP adapter (not currently present).

## 10. Service shutdown semantics

On `SIGTERM` / `SIGINT`, FastAPI tears down `lifespan`:

```python
if worker.thread.is_alive():
    worker.stop()     # sets stop_event
                      # then thread.join(timeout=max(5, interval))
```

Current in-flight requests finish; new requests are rejected. The
worker may take up to one interval to stop.

## 11. What is *not* provided

Called out explicitly so no one expects it:

- No HA / leader election. Run a single replica.
- No authz on the CLI — it connects straight to the DB.
- No dashboard / admin UI.
- No rate-limit-aware client.
- No retry queue.
- No migrations.

These are the top items if you want to harden beyond the reference
implementation.

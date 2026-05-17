# 11 — DevOps Rollout Runbook

> **Reference deployment.** Concrete numbers, SKUs, cadences, and capacity
> targets in this runbook (e.g. "scale to 30–40 pairs",
> `RECONCILE_INTERVAL_SECONDS ≥ 1800` for that load, Azure Flexible
> Server Burstable SKU choices) reflect one specific production
> deployment the maintainer ran. They are useful as a calibrated
> starting point, not as a one-size-fits-all prescription. Recalibrate
> for your own GitHub App rate-limit budget, ADO project sizes, and
> cluster capacity before adopting verbatim.

This document is a step-by-step handoff for the team that will run
`ado-gh-sync` in production. It consolidates the operational content from
[09-deployment-and-operations.md](09-deployment-and-operations.md),
[06-webhooks.md](06-webhooks.md), [08-reconciler.md](08-reconciler.md), and
[10-flaws-and-risks.md](10-flaws-and-risks.md) into an actionable rollout
sequence, then explains how to scale from 1 repo pair to roughly 30–40.

Every step below is grounded in the actual runtime code. Where the
defaults in `.env.example` or the `README.md` quick-start don't match
production-safe behavior, this runbook calls the delta out explicitly.

## 0. Mental model, in one picture

```mermaid
flowchart LR
    subgraph GH["GitHub"]
        App["GitHub App<br/>one per org, webhooks enabled"]
        GHRepo["GitHub mirror repo"]
        App -- installed on --> GHRepo
    end
    subgraph ADO["Azure DevOps"]
        AdoProj["ADO project"]
        AdoRepo["ADO repository (authoritative)"]
        AdoProj --> AdoRepo
        AdoHook["Service Hooks<br/>git.push + 3 PR events"]
        AdoRepo --> AdoHook
    end
    subgraph Service["ado-gh-sync service (single replica)"]
        FastAPI["FastAPI /webhooks/github<br/>FastAPI /webhooks/ado"]
        Worker["ReconcileWorker<br/>daemon thread"]
        Engine["SyncEngine"]
        FastAPI --> Engine
        Worker --> Engine
    end
    subgraph State["Persistent state"]
        PG[("Postgres<br/>RepoPair, PullRequestMap,<br/>ThreadMap, RefState, Delivery")]
        Mirrors[("MIRROR_ROOT volume<br/>bare Git mirrors, 1 per pair")]
    end
    App -- signed webhooks --> FastAPI
    AdoHook -- basic auth webhooks --> FastAPI
    Engine --> PG
    Engine --> Mirrors
    Engine -- GitHub App token --> App
    Engine -- PAT / bearer --> AdoRepo
```

Three invariants drive everything in this runbook:

1. **There is exactly one `SyncEngine` process.** The service is not
   HA-safe; running more than one replica causes duplicate transcript
   comments, duplicate installation-token minting, and mirror races
   ([10-flaws-and-risks.md](10-flaws-and-risks.md) F-27, F-04).
2. **Azure DevOps is authoritative.** Protected branches are force-reset
   to ADO on divergence. The GitHub side must be locked down so humans
   cannot merge there (see §4.5 and `README.md` "GitHub protection /
   ruleset setup").
3. **Repo selection is DB-gated.** The webhook handlers bail out with
   `"No repo pair configured for …"` if there is no enabled `RepoPair`
   row matching the incoming event
   (`src/ado_gh_sync/sync_engine.py:336-338, 407-409`). Installing the
   GitHub App or adding an ADO service hook without creating the
   corresponding `RepoPair` row is a no-op.

## 1. One-time platform setup

Do these steps exactly once per environment (dev, stage, prod). They
are not repeated for each repo.

### 1.1 Provision infrastructure

The reference deployment is `docker-compose.yml`: a single `app`
container plus a `postgres:17` container with two named volumes. For a
production host, reproduce the same topology:

| Resource | Spec | Why |
|----------|------|-----|
| Compute | 1 VM / container instance, 2 vCPU / 4 GB RAM to start | Single replica; `SyncEngine` is pure Python with occasional `git` subprocesses. |
| Reverse proxy / ingress | TLS-terminating, forwards `/webhooks/github`, `/webhooks/ado`, and `/healthz` to port 8000 | GitHub and ADO both require HTTPS for webhook delivery. |
| Database | PostgreSQL 14+ (compose pins 17). At least 20 GB. | SQLite default is dev-only; foreign keys and concurrent access are only correct on Postgres ([docs/02-data-model.md](02-data-model.md) §5). |
| Mirror storage | Block volume mounted at `MIRROR_ROOT` (default `/data/mirrors`). Budget **2–5 GB per active repo pair** plus headroom. | Each pair has a bare mirror directory `<gh_owner>__<gh_repo>__<ado_repo_id>.git` (`gitmirror.py:24-26`) that accumulates object history from both remotes. |
| DNS record | e.g. `sync.<yourdomain>` pointed at the ingress | The same hostname is configured into both the GitHub App and every ADO service hook; changing it later means re-registering everything. |

Budget disk as `pairs × mean_repo_size × 1.3`. The service never
garbage-collects old mirrors ([10-flaws-and-risks.md](10-flaws-and-risks.md)
F-28); plan to run `cleanup-mirrors` manually (§5.4) or monitor disk.

### 1.2 Create the GitHub App (once)

The service authenticates to GitHub as a GitHub App, not a PAT. Create
one at the **organization** level with the scope and events below; you
will install the same App on every mirror repo later.

**Permissions.** From `README.md` "Required credentials" and verified
against the REST calls in `src/ado_gh_sync/clients_github.py`:

- Pull requests: **Read & write**
- Contents: **Read & write**
- Issues: **Read & write**
- Metadata: **Read**
- Checks: **Read**
- Commit statuses: **Read & write**

**Webhook.** In the App settings:

- Webhook URL: `https://<your-sync-host>/webhooks/github`
- Webhook secret: a generated high-entropy string; store in your secret
  manager as `GITHUB_WEBHOOK_SECRET`.
- Active: **on**.

**Events** ([docs/06-webhooks.md](06-webhooks.md) §2.4):

- Push, Create, Delete
- Pull request
- Pull request review
- Pull request review comment
- Pull request review thread
- Issue comment
- Status
- Check run

**Outputs you need to capture and feed to the service:**

| Setting in GitHub App | Environment variable |
|-----------------------|----------------------|
| App ID | `GITHUB_APP_ID` |
| Generated `.pem` private key | `GITHUB_APP_PRIVATE_KEY` (PEM body, newlines can be `\n`-escaped — the config loader normalizes them at `config.py:63-70`) |
| Webhook secret | `GITHUB_WEBHOOK_SECRET` |
| Bot account login, e.g. `ado-github-sync[bot]` | `GITHUB_BOT_LOGIN` (recommended; used as a backup loop-prevention signal at `sync_engine.py:1058, 1203`) |

### 1.3 Create the ADO service account (once)

You need a single identity that the sync service uses for ADO REST and
Git. Use **one** of:

- **Microsoft Entra bearer token** via managed identity or service
  principal → `AZDO_BEARER_TOKEN`. Preferred per `README.md`.
- **Personal Access Token** (full access scopes: Code read/write, Pull
  Request read/write, Work Items read-only if you later extend) →
  `AZDO_PAT`.

If both are set, bearer wins (`clients_azure.py`, `gitmirror.py:46-59`).
If neither is set, every ADO call raises immediately — the service will
start but produce nothing useful. Alert on this at deploy time by
tailing logs for `Azure DevOps … not configured`.

Also generate two opaque secrets for incoming ADO webhook auth:

- `AZDO_WEBHOOK_USERNAME` (e.g. `ado-hook`)
- `AZDO_WEBHOOK_PASSWORD` (high-entropy)

Optionally pick a shared header pair to add defence-in-depth (see the
**Gotcha** note in [06-webhooks.md](06-webhooks.md) §3.1 about the
plain-string credential compare):

- `AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME` (e.g. `X-Ado-Hook-Token`)
- `AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE`

**Security invariant.** Never leave `AZDO_WEBHOOK_USERNAME` or
`AZDO_WEBHOOK_PASSWORD` empty. With both empty, any caller posting an
empty `Basic Og==` header is accepted
([10-flaws-and-risks.md](10-flaws-and-risks.md) "Auth bypass if creds
unset").

### 1.4 Write the service `.env`

Start from `.env.example` and apply the production-safe overrides
below. The full variable reference is in
[09-deployment-and-operations.md](09-deployment-and-operations.md) §1.

```env
APP_NAME=ado-gh-sync
LOG_LEVEL=INFO

DATABASE_URL=postgresql+psycopg://ado_gh_sync:<pw>@<pg-host>:5432/ado_gh_sync
MIRROR_ROOT=/data/mirrors

# See §3.3: raise this significantly for multi-pair installs.
RECONCILE_INTERVAL_SECONDS=900

# Default branch patterns treated as "ADO wins, force if needed".
# Anything not matching these is a feature branch.
PROTECTED_BRANCH_PATTERNS=main,master,release/*,hotfix/*

# GitHub App (§1.2)
GITHUB_APP_ID=<appid>
GITHUB_APP_PRIVATE_KEY="-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----"
GITHUB_WEBHOOK_SECRET=<random>
GITHUB_BOT_LOGIN=ado-github-sync[bot]

# ADO identity (§1.3) — pick one
AZDO_BEARER_TOKEN=
AZDO_PAT=<if not using bearer>

# Incoming ADO webhook auth (§1.3)
AZDO_WEBHOOK_USERNAME=ado-hook
AZDO_WEBHOOK_PASSWORD=<random>
AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME=X-Ado-Hook-Token
AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE=<random>
```

**Deltas from `.env.example` that matter for prod:**

- `DATABASE_URL` must be Postgres. The SQLite default has no foreign-key
  cascade, no connection pooling semantics, and no HA story.
- `RECONCILE_INTERVAL_SECONDS` default is 120; that's too tight past a
  handful of pairs (see §3.3).
- The four `ALLOW_GITHUB_*` variables in `.env.example` only affect CLI
  *default arguments* in a handful of code paths; at runtime, the
  per-pair `RepoPair` flags are what get checked. Do not rely on these
  env vars — always set the flags explicitly when running
  `add-repo-pair` (§2.3). This is the mismatch recorded in
  [09-deployment-and-operations.md](09-deployment-and-operations.md)
  §1.2 and verified against `src/ado_gh_sync/cli.py:30-33` and
  `src/ado_gh_sync/sync_engine.py`.
- `PUBLIC_BASE_URL` is currently read into `Settings` but never used in
  code (`src/ado_gh_sync/config.py:23`); it is informational.

Store the `.env` in your secrets store, not the repo. Inject at runtime
via `env_file` (Docker), Kubernetes `Secret`, or similar.

### 1.5 Deploy and initialize the database

Bring the stack up and run the one-time DB init. On Compose:

```bash
cp .env.example .env  # then paste the prod-safe values from §1.4
docker compose up --build -d
docker compose exec app python -m ado_gh_sync init-db
```

`init-db` calls `Base.metadata.create_all` (`sync_engine.py:81-83`) —
idempotent for first run, but does **not** perform migrations. Every
subsequent deploy that changes `src/ado_gh_sync/models.py` requires
manual DDL until Alembic is added
([10-flaws-and-risks.md](10-flaws-and-risks.md) F-26).

The FastAPI `lifespan` also calls `init_db()` on startup (`main.py:52`),
so new tables appear after a normal deploy — but existing columns are
never altered.

### 1.6 Verify the service is alive

```bash
curl -fsS https://<your-sync-host>/healthz
# -> {"ok":true}
```

Also:

- Check logs for `Azure DevOps Git auth not configured` — if you see
  this, §1.3 credentials are missing.
- Tail logs for `Periodic reconciliation failed`. On an empty DB with
  no `RepoPair` rows the reconciler should emit nothing — one clean
  tick every `RECONCILE_INTERVAL_SECONDS`.

### 1.7 Back up the two stateful components

Set up scheduled backups for both:

- **Postgres.** Contains `RepoPair`, `UserMapping`, `PullRequestMap`,
  `ThreadMap`, `CommentMap`, `RefState`, `Delivery`, `EchoOperation`
  ([docs/02-data-model.md](02-data-model.md)). Losing this forces the
  reconciler to re-learn every PR mapping from scratch and will create
  new GitHub mirrors alongside orphaned old ones.
- **`MIRROR_ROOT`.** Bare Git history. Regenerable, but a fresh clone
  for a busy repo can take minutes; during that window divergence
  decisions are delayed.

Daily snapshots of both volumes are enough — this is coordination
state, not billing-grade audit data.

## 2. Onboarding a single repo pair

Do these steps each time you want a new ADO ↔ GitHub pair to start
syncing. Assume §1 is already done.

The flow below takes ~10 minutes of human work per repo and can be
automated end-to-end (see §3.2).

### 2.1 Prerequisite check

Before you begin, confirm:

1. The ADO repository exists and the service account (§1.3) has Git
   read/write and PR read/write on it.
2. The GitHub mirror repo exists (create it empty if not — the service
   does not create GitHub repos; it pushes into existing ones).
3. The org GitHub App from §1.2 is reachable by a user who can install
   it on the mirror repo.
4. There is no pre-existing `RepoPair` row that overlaps on
   `(gh_owner, gh_repo)` or `(ado_organization, ado_project,
   ado_repository_id)` — both tuples are DB-unique
   (`models.py:15-17`).

### 2.2 Install the GitHub App on the mirror repo

In GitHub → the org → Settings → GitHub Apps → your sync App →
**Configure** → pick the mirror repo from the "Only select
repositories" list and save.

You do **not** need to copy the installation id manually. The service
resolves it on first use via `GET /repos/{owner}/{repo}/installation`
(`clients_github.py:93-95`) and caches it onto the `RepoPair` row
(`sync_engine.py:152-159`). If you later reinstall the App, that cache
goes stale — clear it with:

```sql
UPDATE repo_pairs SET gh_installation_id = NULL WHERE id = <pair_id>;
```

(See the Gotcha in [02-data-model.md](02-data-model.md) §2.1.)

### 2.3 Register the repo pair via CLI

Run on the running container, passing the explicit direction flags you
want. On Compose:

```bash
docker compose exec app python -m ado_gh_sync add-repo-pair \
  --name <short-label> \
  --gh-owner <gh-org> \
  --gh-repo <gh-repo> \
  --ado-organization <ado-org> \
  --ado-project <ado-project> \
  --ado-repository-id <ado-repo-guid> \
  --ado-repository-name <ado-repo-name> \
  --default-branch refs/heads/main \
  --protected-branches 'main,master,release/*,hotfix/*' \
  --allow-gh-feature-branch-pushes \
  --allow-gh-pr-creation
```

**How to fill the fields:**

- `--name`: any human-readable label; it shows up in logs as the
  `pair.name` (e.g. `Reconcile failed for <name>`).
- `--gh-owner`, `--gh-repo`: the GitHub org and repo slug.
- `--ado-organization`: the ADO org slug from `dev.azure.com/<org>/…`.
- `--ado-project`: the ADO project name.
- `--ado-repository-id`: the UUID from ADO REST
  `GET /{org}/{project}/_apis/git/repositories?api-version=7.1`, field
  `value[].id`. This is the canonical lookup key.
- `--ado-repository-name`: the clone name (what goes into the Git URL).
- `--default-branch`: stored for future use; today only informational
  ([09-deployment-and-operations.md](09-deployment-and-operations.md)
  §6.2).
- `--protected-branches`: glob CSV. Matching refs become "ADO wins,
  force-push on divergence" (`sync_engine.py:504-563`). Empty list
  falls back to the global `PROTECTED_BRANCH_PATTERNS` at runtime
  (`sync_engine.py:161-162`), which is a silent default worth knowing
  about.
- `--allow-gh-feature-branch-pushes`: pass **only** if this repo's
  teams are allowed to push feature branches on GitHub and have them
  mirrored back to ADO. Without this flag, GH→ADO ref creation is
  disabled for this pair.
- `--allow-gh-pr-creation`: pass **only** if GitHub PRs should be
  mirrored as new ADO PRs (and then merged on the ADO side).
- `--allow-gh-close-to-ado`: opt-in; if set, a PR closed-unmerged on
  GitHub abandons the mirrored ADO PR (`sync_engine.py:1030-1038`).
- `--allow-gh-merge-to-ado`: opt-in, **currently only a warning toggle**
  (`sync_engine.py:1024-1028`). Does not actually propagate GH merges
  to ADO — ADO is authoritative.

**Gotcha — always pass the allow flags you want.** The CLI defines
them as `action='store_true'` (`cli.py:30-33`), so **omitting a flag
writes `False` into the DB**, even though the ORM default on the column
is `True` (`models.py:34-37`) and `.env.example` has
`ALLOW_GITHUB_FEATURE_BRANCH_PUSHES=true`. The env var does not reach
the CLI. This is the most common rollout mistake.

You get back `Repo pair created with id=<N>`. Keep that id — you need
it for the next step and for any future DB surgery.

### 2.4 Add user identity mappings

Reviewer requests, vote → status mirroring, and thread authorship
attribution all go through `UserMapping` rows scoped to the pair:

```bash
docker compose exec app python -m ado_gh_sync add-user-mapping \
  --repo-pair-id <N> \
  --ado-user-id <ado-user-guid> \
  --ado-unique-name alice@example.com \
  --ado-display-name "Alice Doe" \
  --gh-login alice \
  --gh-display-name "Alice Doe"
```

Rules:

- `(repo_pair_id, ado_user_id)` and `(repo_pair_id, gh_login)` are each
  unique (`models.py:51-52`). One row per identity per pair.
- Lookups: `find_user_mapping_by_gh(login)` (`sync_engine.py:164-171`)
  and `find_user_mapping_by_ado(user_id OR unique_name)`
  (`sync_engine.py:173-194`). Any one of `ado_user_id` or
  `ado_unique_name` is enough; supplying both is safer because ADO
  payloads sometimes omit `id` for guest accounts.
- The **same human across two pairs needs two rows.** The uniqueness is
  per-pair (intentional — a sync can cross orgs).

Missing mappings fail silently — the reviewer is just not requested on
the other system, the vote status is not mirrored. Budget for this: at
rollout time, ingest your HR / IDP list and bulk-insert mappings for
everyone who might review anywhere.

### 2.5 Wire the ADO service hooks for this repo

Open the ADO project → **Project settings → Service hooks → Create
subscription → "Web Hooks"** and create **four** subscriptions, each
scoped to the specific repository:

| ADO event type | Consumer URL | Notes |
|----------------|--------------|-------|
| `Code pushed` (`git.push`) | `https://<sync-host>/webhooks/ado` | Triggers `reconcile_refs` on the changed repo pair. |
| `Pull request created` (`git.pullrequest.created`) | same | Triggers PR create/mirror. |
| `Pull request updated` (`git.pullrequest.updated`) | same | Covers merge completion, reviewer changes, title/body edits. |
| `Pull request commented on` (`ms.vss-code.git-pullrequest-comment-event`) | same | Required for thread / reviewer-vote updates. |

On each, set:

- HTTP Basic auth: `AZDO_WEBHOOK_USERNAME` / `AZDO_WEBHOOK_PASSWORD`
  from §1.3.
- (If configured) **Add the custom header**
  `AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME:
  AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE`.
- **Filters:** scope to the specific repo (and, for PR events, either
  target branch or "all"); leave source-branch filter empty.
- **Resource details to send:** "All".
- **Messages / Detailed messages:** default is fine.

ADO service hooks are **per-event-type, per-repo**. That means 4
subscriptions × N repos — 120 subscriptions for 30 pairs, 160 for 40.
Automate this with the Azure DevOps REST API
(`POST /_apis/hooks/subscriptions?api-version=7.1`) or Azure CLI;
clicking 160 subscriptions by hand is a source of bugs.

### 2.6 Lock down GitHub so ADO stays authoritative

In GitHub, on the mirror repo, before real users touch it:

- **Verify the default branch.** If the GitHub repo was empty at
  install time, GitHub auto-set its default branch to whatever ref the
  engine pushed first — which is often a feature branch, not your real
  default. Symptom in the log:
  `! [remote rejected] <branch> (refusing to delete the current branch)`
  on every reconcile cycle. Fix in **Settings → Branches → Default
  branch**, switch to your real default (matches `RepoPair.default_branch`,
  e.g. `master`). The App's default permission set does not include
  `Administration: write`, so this cannot be done from the engine
  unless you explicitly grant that scope; the manual one-click fix is
  almost always faster.
- Branch protection / ruleset on each pattern in
  `PROTECTED_BRANCH_PATTERNS`:
  - Require pull requests.
  - Restrict who can push — ideally **only the GitHub App**.
  - Require the `ado-review/*` statuses the service publishes.
  - Turn off "Allow merge commits", "Allow squash merging", "Allow
    rebase merging" — or restrict to admins.
- Branch protection / ruleset on every pattern that matches your
  production tags if any (e.g. `release/*`).

The service logs a warning if a GitHub-side merge happens
(`sync_engine.py:1024-1028`) but does not prevent it. These repo
settings are the only thing that prevents a GitHub admin from merging
around ADO.

### 2.7 First-sync validation

Follow `README.md` "End-to-end validation checklist" for a full
exercise. Minimum smoke test per new pair:

1. Push a feature branch on ADO → confirm it appears on GitHub within
   one reconcile tick (or immediately via the `git.push` webhook).
2. Create an ADO PR → confirm a GitHub PR appears with the bot marker
   in the body (`<!-- ado-gh-sync … -->`).
3. Add an ADO file-level comment thread → confirm it appears on GitHub
   as either a review comment or, if the diff context is stale, a
   transcript issue comment.
4. Have a mapped human add an ADO reviewer vote → confirm
   `ado-review/<login>` statuses appear on the head commit on GitHub.
5. Complete the PR in ADO → confirm the target branch is mirrored and
   the GitHub PR is closed (or inferred merged) with an explanatory
   note based on merge strategy (`sync_engine.py:651-673`).

Log queries that matter during validation:

- `Handling GitHub event=… action=… repo=…` — webhook was routed.
- `Ignored GitHub … echo for …` — loop prevention fired (expected).
- `Branch histories diverged; manual reconciliation required.` — refs
  can't fast-forward; see §5.1.

### 2.8 Record-keeping

Track the four onboarding outputs in whatever runbook ticket system
you use:

- `repo_pair_id` returned by `add-repo-pair`.
- Count of `user_mappings` inserted.
- The 4 ADO service-hook subscription ids.
- A link to the GitHub App installation URL for this repo.

You'll need these to decommission the pair cleanly (§5.5).

## 3. Scaling to 30–40 repo pairs

The service is designed to hold many `RepoPair` rows in one process.
The reconciler at `sync_engine.py:442-450` sweeps every enabled pair on
each tick; the webhook path routes to the right pair by DB lookup
(`sync_engine.py:335, 406`). There is no per-pair process, shard, or
queue.

Scaling is therefore about three things: **automating onboarding**,
**tuning the reconcile interval**, and **capacity-planning the
infrastructure**.

### 3.1 Keep the single-replica invariant

Do **not** increase replicas for load. Running two instances against
the same Postgres + `MIRROR_ROOT` causes:

- Duplicate installation-token minting per 9-minute window, per
  installation ([10-flaws-and-risks.md](10-flaws-and-risks.md) F-04).
- Duplicate reconciler sweeps — API pressure doubles.
- Races on the shared bare mirror directory (git per-ref lock files
  prevent corruption, but sync_engine paths can emit duplicate
  transcript comments — [10-flaws-and-risks.md](10-flaws-and-risks.md)
  §9.4, F-27).

If the one replica becomes a bottleneck for 30–40 pairs, follow the
order-of-operations in F-27 before reaching for a second replica:
lengthen `RECONCILE_INTERVAL_SECONDS`, drop unnecessary webhook
subscriptions, then partition pairs by hash across two instances with a
code change. "Just add replicas" is not supported by the reference
implementation.

### 3.2 Script the onboarding steps

The five human steps in §2 map to automatable APIs:

| §2 step | Automation surface |
|---------|--------------------|
| 2.2 Install GitHub App | GitHub App installations API: `PUT /user/installations/{installation_id}/repositories/{repository_id}` — or org-admin-driven. |
| 2.3 `add-repo-pair` | Wrap `docker compose exec app python -m ado_gh_sync add-repo-pair …` in a shell script driven from a CSV / YAML of pairs. |
| 2.4 `add-user-mapping` | Same shell script, second loop over a mapping list. |
| 2.5 ADO service hooks | Azure DevOps REST: `POST /_apis/hooks/subscriptions?api-version=7.1` — four calls per repo, one per event type. |
| 2.6 GitHub branch protection | GitHub REST: `PUT /repos/{owner}/{repo}/branches/{branch}/protection` for each protected pattern, or org-level Rulesets. |

A reasonable repo-onboarding pipeline is a single YAML
describing all pairs + user mappings + protected branches, consumed by
a Python/Bash script that issues the REST/CLI calls above. The
reference implementation has no built-in bulk importer — the CLI only
handles one pair or mapping at a time. If and when you build this
pipeline, check in the YAML and treat it as the source of truth for
which repos are in sync.

### 3.3 Tune the reconciler interval

The default is 120 s (`config.py:24`). That is **too tight for 30–40
active pairs** and will self-inflict GitHub rate limiting
([docs/10-flaws-and-risks.md](10-flaws-and-risks.md) F-22,
[docs/08-reconciler.md](08-reconciler.md) §6).

Rough math, using the worst-case per-tick costs in
[docs/08-reconciler.md](08-reconciler.md) §6:

- Per active pair per tick: `git fetch` × 2, 1 ADO PR list, then for
  each open PR roughly `1 ADO get_pull + 1 GitHub get_pull + 1
  list_threads + 1 list_pr_statuses + N per-thread mirror calls`.
  Typical small-PR pair: 20–50 GitHub calls per tick. Busy monorepo
  pair with dozens of PRs: 200+ per tick.
- GitHub installation rate limit: **5 000 req/hour per installation**.
  If all 40 pairs share one GitHub App installation per org, the cap
  applies org-wide.

| Pairs | Avg GitHub calls / tick / pair | Interval that keeps you under 5 000 req/hr |
|-------|-------------------------------:|--------------------------------------------|
| 10    | 40                             | ≥ 300 s (5 min)                            |
| 20    | 40                             | ≥ 600 s (10 min)                           |
| 40    | 40                             | ≥ 1 200 s (20 min)                         |
| 40    | 80 (busy PR history)           | ≥ 2 400 s (40 min)                         |

Conservative starting value for 30–40 pairs: **`RECONCILE_INTERVAL_SECONDS=1800`**
(30 minutes). Treat webhooks as the fast path; treat the reconciler as
the repair layer, not a poller.

Also turn off webhook event subscriptions you don't use. For example,
if you don't track check runs on a given App, untick "Check run". Every
unused event is pure webhook noise that still takes a DB write
(`Delivery` row, `sync_engine.py:326-327`).

### 3.4 Capacity plan the infrastructure

At 40 active pairs, expectations:

- **Disk (MIRROR_ROOT):** 80–200 GB typical. Pre-provision the whole
  volume; resizing while the service runs is awkward because `git
  fetch` will fill headroom quickly on first ingestion.
- **Postgres:** low — a few hundred MB per year at moderate traffic.
  `Delivery` grows monotonically
  ([10-flaws-and-risks.md](10-flaws-and-risks.md) F-23); schedule a
  monthly DELETE for rows older than 30 days once you're comfortable,
  or leave it and revisit in a year.
- **App CPU / memory:** negligible between ticks; spikes during
  reconciler sweeps. Watch memory during the first few ticks after
  onboarding — `git fetch` subprocesses are run sequentially inside
  the same process.
- **Network egress:** dominated by `git fetch` from GitHub. Rate-limit
  impact is reviewed in §3.3.

### 3.5 Observability at scale

There are no built-in metrics or traces
([10-flaws-and-risks.md](10-flaws-and-risks.md) F-24). Put minimum
instrumentation on the outside:

- Ship stdout/stderr to a log aggregator.
- Create alerts on the log strings that actually indicate problems:
  - `Periodic reconciliation failed` — the whole tick blew up.
  - `Reconcile failed for <name>` — a single pair failed a tick; rare
    is OK, every tick is a hard bug.
  - `GitHub API … failed: 403 …rate limit` — raise the interval per
    §3.3.
  - `Azure DevOps webhook missing organization/project/repository
    context` — a malformed or misconfigured hook.
  - `No repo pair configured for …` at high volume — someone wired up
    a webhook for a repo that isn't in the DB.
- Export a cheap metric by scraping log counts if your pipeline
  supports it (e.g. Vector, Loki, Splunk).
- Monitor volume utilization on `MIRROR_ROOT` and Postgres PVC.

Budget a weekly 5-minute review of the `Delivery` growth curve,
divergent `RefState` rows (§5.1), and disk usage. There is no admin
UI to surface these, so they need explicit queries or a dashboard you
build.

## 4. What the team still has to decide per repo

When a team requests onboarding, make them answer these five questions
before you run §2. Each maps to a `RepoPair` flag or GitHub setting:

1. **Do feature-branch pushes on GitHub need to flow back to ADO?**
   If yes → `--allow-gh-feature-branch-pushes`. If no → don't pass it;
   non-protected GH-side pushes will be ignored.
2. **Can users open PRs on GitHub (as mirrors of real ADO work)?**
   If yes → `--allow-gh-pr-creation`. Note: same-repo only; fork PRs
   are explicitly unsupported (`README.md` "Known limitations").
3. **What are the protected branches?** Anything that matches the
   patterns you pass to `--protected-branches` will be force-reset to
   ADO on divergence. Include `release/*` / `hotfix/*` only if those
   are really ADO-authoritative.
4. **Should a GH-closed-unmerged propagate to ADO abandon?** If yes →
   `--allow-gh-close-to-ado`. Default: no (safer; requires explicit
   ADO action).
5. **Who are the reviewers that sync across systems?** Collect their
   ADO GUID + ADO login + GitHub login and feed them to `add-user-mapping`.
   Unmapped reviewers are dropped silently on both sides.

Capture the answers in the per-repo onboarding ticket and re-run
`add-repo-pair` with the matching flags. Changing flags later requires
direct DB update (§5.6) — the CLI has no `update-repo-pair`.

## 5. Day-2 runbooks

These are the small number of manual operations you should expect to
perform. Each is either already in
[09-deployment-and-operations.md](09-deployment-and-operations.md) §9
or is a gap that the CLI doesn't cover.

### 5.1 Ref divergence on a non-protected branch

Symptom: `RefState.divergence_detected = true` for a feature ref.
Source: `sync_engine.py:554-562` — reconciliation intentionally stops
rather than rewriting history. Do this:

```sql
SELECT ref_name, ado_sha, gh_sha, last_error
FROM   ref_states
WHERE  repo_pair_id = :id AND divergence_detected = TRUE;
```

1. Decide which side wins with the owning team.
2. Fix the branch **on Azure DevOps** (authoritative side).
3. Wait one reconcile tick, or restart the service to force one early.
4. The flag clears on the next successful `_reconcile_single_ref`
   (`sync_engine.py:534-552`).

### 5.2 A webhook was lost

1. Wait one tick — the reconciler catches up most state
   ([docs/08-reconciler.md](08-reconciler.md) §3).
2. If urgent, redeliver:
   - GitHub: App → Advanced → Recent Deliveries → Redeliver.
   - ADO: Service hook → History → Resend.
3. Redelivered events are deduped by `(source, delivery_id)` —
   **only safe because the redeliver keeps the same id**
   (`sync_engine.py:record_delivery`).

### 5.3 A mirror got into a bad state

1. Stop the service (`docker compose stop app`).
2. `rm -rf $MIRROR_ROOT/<gh_owner>__<gh_repo>__<ado_repository_id>.git`.
3. Restart. `ensure_repo` (`gitmirror.py:28-33`) rebuilds the bare
   clone on the next `fetch_all`.

No DB state needs to change; `RefState` is overwritten on the next
reconcile.

### 5.4 Disk is filling up with orphaned mirrors

Disabling a pair does not delete its mirror directory
([10-flaws-and-risks.md](10-flaws-and-risks.md) F-28). Periodically:

```bash
docker compose exec app python -m ado_gh_sync list-repo-pairs > /tmp/pairs.json
# Cross-reference the slugs against directories under MIRROR_ROOT,
# delete any mirror whose slug is not in the list.
```

There is no built-in `cleanup-mirrors` subcommand; scripting this
against the output of `list-repo-pairs` is the supported workaround.

### 5.5 Decommission a repo pair

Mothballing is a disable, not a delete. There's no CLI for this; run
in the DB:

```sql
UPDATE repo_pairs SET enabled = FALSE WHERE id = :id;
```

Once disabled, the reconciler skips the pair (`sync_engine.py:445`
filters on `enabled.is_(True)`), and webhook handlers return "No repo
pair configured" because `get_repo_pair_by_github` /
`get_repo_pair_by_ado` also filter on `enabled`. Then:

1. Remove the ADO service-hook subscriptions (all 4).
2. Uninstall the GitHub App from the repo, or leave it if you might
   re-enable later.
3. Optionally drop the mirror directory (§5.4).

**Do not `DELETE FROM repo_pairs`**. If the database is Postgres it
will cascade to every child table (`models.py` uses
`ondelete='CASCADE'`), but if it's SQLite cascades silently don't fire
([docs/02-data-model.md](02-data-model.md) §5), leaving orphans.
`UPDATE … SET enabled = FALSE` is always the safer operation.

### 5.6 Change a repo pair's flags

No CLI for this either. Example — enable GitHub PR creation on an
existing pair:

```sql
UPDATE repo_pairs
SET    allow_github_pr_creation = TRUE,
       updated_at = now()
WHERE  id = :id;
```

The reconciler picks up the change on its next tick (it re-reads the
row each sweep).

### 5.7 Rotate a secret

All secrets are loaded once at process start via
`@lru_cache` on `get_settings` (`config.py:80-82`). Therefore:

1. Update the env / secret-store value.
2. **Restart the container.** The process won't pick up rotated
   GitHub private keys, ADO PATs, webhook secrets, etc. until a
   restart. ([10-flaws-and-risks.md](10-flaws-and-risks.md) F-05).

Rotate in this order, to avoid gaps:

- GitHub App private key: add new key first, deploy, then remove old
  key.
- `GITHUB_WEBHOOK_SECRET`: GitHub App lets you set two secrets; set
  the new one, restart, then delete the old one.
- ADO PAT / bearer: issue new token, deploy, revoke old token.
- `AZDO_WEBHOOK_USERNAME/PASSWORD`: update all N service-hook
  subscriptions first, then flip the env var and restart. (This is a
  small outage if done wrong; each subscription has its own stored
  credentials.)

### 5.8 Upgrade the service

Because there are no migrations
([10-flaws-and-risks.md](10-flaws-and-risks.md) F-26):

1. Read the release's changelog for any `models.py` change.
2. If schema changed, take a Postgres snapshot, then apply the DDL
   manually.
3. `docker compose pull && docker compose up -d` (or your CD
   equivalent).
4. Watch logs for the first reconcile tick to succeed.
5. Run the §2.7 smoke test on **one** low-risk repo pair to confirm
   behaviour.

## 6. Acceptance checklist for handoff

Before DevOps signs off on the rollout, confirm all of the following:

Platform (§1):

- [ ] Service, Postgres, and `MIRROR_ROOT` run on the production
      target with persistent volumes and daily backups.
- [ ] HTTPS ingress terminates and forwards `/webhooks/github`,
      `/webhooks/ado`, `/healthz` to the app on port 8000.
- [ ] `.env` is sourced from the secrets manager; neither ADO nor
      GitHub credentials are in the repo.
- [ ] `init-db` has run and `GET /healthz` returns `{"ok":true}`.
- [ ] `RECONCILE_INTERVAL_SECONDS` is set to a value consistent with
      §3.3 (≥ 900 s for any multi-pair install).
- [ ] Logs flow into the org's aggregator with alerts per §3.5.

Per repo (§2), for each of the 30–40 pairs:

- [ ] GitHub App is installed.
- [ ] `RepoPair` row exists with the right flags.
- [ ] `UserMapping` rows exist for every reviewer.
- [ ] 4 ADO service-hook subscriptions exist.
- [ ] GitHub branch-protection / ruleset matches the pair's
      `protected_branch_patterns`.
- [ ] `§2.7` validation steps pass on a real PR.

Operational readiness (§5):

- [ ] Runbook entries for §5.1–§5.7 are linked from your on-call wiki.
- [ ] An owner is named for weekly disk / `Delivery` / divergent-ref
      review.
- [ ] There's a documented plan for the known gaps
      ([docs/10-flaws-and-risks.md](10-flaws-and-risks.md)): no HA,
      no migrations, no admin UI, no rate-limit-aware client, no
      delivery retention, and no built-in test suite.

Once these boxes are ticked the service is production-usable as a
**single-replica, operator-managed** deployment for ~30–40 pairs. Any
growth past that, or a requirement for HA or zero-touch rollout, is a
code change — not a config change — per
[docs/10-flaws-and-risks.md](10-flaws-and-risks.md) F-27.

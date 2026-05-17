# 01 — Architecture

This document gives a grounded, implementation-accurate picture of how the
service is composed, what runs where, and which invariants the rest of the
codebase depends on.

## 1. One-sentence description

`ado-gh-sync` is a Python FastAPI service that mirrors **branches, tags,
pull requests, comments, reviews, reviewer votes, and statuses** between one
or more pairs of an Azure DevOps repository and a GitHub repository, using
**Azure DevOps as the authoritative system** and repairing drift via a
periodic reconciler in addition to webhooks.

## 2. Process topology

The service is a **single FastAPI application** with a single background
thread.

```mermaid
flowchart LR
    subgraph Process["Python process (uvicorn)"]
        FA[FastAPI app<br/>main.app]
        WH[webhooks.router<br/>POST /webhooks/github<br/>POST /webhooks/ado]
        SE[SyncEngine<br/>sync_engine.py]
        RW[ReconcileWorker<br/>threading.Thread, daemon]
        GH[GitHubClient<br/>clients_github.py]
        AD[AzureDevOpsClient<br/>clients_azure.py]
        GM[GitMirrorManager<br/>gitmirror.py]
    end

    DB[(Database<br/>PostgreSQL or SQLite)]
    MR[(Mirror root<br/>/data/mirrors/*.git)]
    GHUB[(GitHub REST/GraphQL)]
    AZDO[(Azure DevOps REST)]

    FA --> WH
    WH --> SE
    RW --> SE
    SE --> GH
    SE --> AD
    SE --> GM
    SE --> DB
    GM --> MR
    GH --> GHUB
    AD --> AZDO
    GM --> GHUB
    GM --> AZDO
```

**Key facts:**

- The app is started by `uvicorn ado_gh_sync.main:app` — see the Dockerfile
  `CMD` and `main.py:60`.
- On `FastAPI.lifespan` startup (`main.py:50-58`), the engine calls
  `SyncEngine.init_db()` (which creates tables with
  `Base.metadata.create_all`) and starts `ReconcileWorker`.
- `ReconcileWorker` runs `SyncEngine.reconcile_all()` every
  `RECONCILE_INTERVAL_SECONDS` (default 120; `main.py:24-44`,
  `config.py:24`).
- A single process-level `engine = SyncEngine(settings)` is shared by both
  webhook handlers (`main.py:15`, `webhooks.py:17`) — note the duplicate
  instantiation in `webhooks.py:17` (see [flaws](10-flaws-and-risks.md)
  F-04).
- **Settings load at module import** (`main.py:14`, `database.py:24`,
  `webhooks.py:17`), *before* `logging.basicConfig` runs. Any
  `Settings()` failure surfaces as a bare stderr traceback, not a
  structured log line, and the container exits before `lifespan`
  begins — see [10-flaws-and-risks.md](10-flaws-and-risks.md) F-37 and
  [09-deployment-and-operations.md §1.6.4](09-deployment-and-operations.md#164-settings-load-happens-at-module-import-time)
  for the operational consequences.

## 3. Two orthogonal data paths

This is the single most important design concept. Two *different kinds* of
state synchronize through *different mechanisms*.

```mermaid
flowchart TB
    subgraph Git["Git data (refs, commits)"]
        direction LR
        GitADO[ADO Git repo]
        Mirror[Local bare mirror<br/>refs/remotes/ado/*<br/>refs/remotes/gh/*]
        GitGH[GitHub Git repo]
        GitADO <-->|fetch/push| Mirror
        Mirror <-->|fetch/push| GitGH
    end

    subgraph Collab["Collaboration data (PRs, comments, votes, statuses)"]
        direction LR
        ADOAPI[ADO REST API]
        Engine[SyncEngine + models]
        GHAPI[GitHub REST/GraphQL]
        ADOAPI <--> Engine
        Engine <--> GHAPI
    end
```

| Path | Transport | Entry points | Where | Authority on divergence |
|------|-----------|--------------|-------|-------------------------|
| **Git refs** | `git fetch` / `git push` through a local bare mirror | `GitMirrorManager` | `gitmirror.py` | Protected: ADO force-wins. Non-protected: fast-forward auto-sync; true divergence is flagged and *not* auto-rewritten. |
| **Collaboration** | HTTP (REST + GraphQL) | `SyncEngine` methods, `*_Client` classes | `sync_engine.py`, `clients_*.py` | ADO is authoritative for PR state, merge completion. Comments and reviews are mirrored in both directions with marker + echo suppression. |

**Invariant.** If the thing you're editing is a ref SHA, work in
`gitmirror.py`. If it is PR metadata, comments, votes, or statuses, work in
`sync_engine.py`.

## 4. Logical component map

```mermaid
flowchart TB
    subgraph Entrypoints["Entry points"]
        WH[webhooks.py — HTTP webhook endpoints]
        CLI[cli.py — admin commands]
        RW[main.ReconcileWorker]
    end

    subgraph Coordinator["Coordinator"]
        SE[sync_engine.SyncEngine]
    end

    subgraph Clients["External-system clients"]
        GH[clients_github.GitHubClient]
        AD[clients_azure.AzureDevOpsClient]
        GM[gitmirror.GitMirrorManager]
    end

    subgraph Persistence["Persistence"]
        DB[(SQLAlchemy models<br/>RepoPair, UserMapping,<br/>PullRequestMap, ThreadMap,<br/>CommentMap, RefState,<br/>Delivery, EchoOperation)]
        MR[(Bare mirrors on disk)]
    end

    subgraph Helpers["Pure-function helpers"]
        MK[markers.py]
        UT[utils.py]
    end

    WH --> SE
    CLI --> SE
    RW --> SE
    SE --> GH
    SE --> AD
    SE --> GM
    SE --> DB
    SE --> MK
    SE --> UT
    GM --> MR
    GH --> UT
    MK --> UT
```

## 5. High-level event lifecycles

### 5.1 Inbound GitHub webhook

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant FE as FastAPI<br/>/webhooks/github
    participant U as verify_github_signature
    participant SE as SyncEngine.handle_github
    participant DB as Database
    participant AD as Azure DevOps

    GH->>FE: POST /webhooks/github (X-Hub-Signature-256, X-GitHub-Event)
    FE->>U: HMAC-SHA256(secret, body) == signature?
    alt signature invalid
        FE-->>GH: 401
    else OK
        FE->>SE: handle_github(event, delivery_id, payload)
        SE->>DB: record_delivery('gh', delivery_id)
        alt duplicate delivery
            SE-->>FE: return (no-op)
        else new
            SE->>DB: lookup RepoPair by owner/repo
            SE->>DB: consume_echo(…) — is this our own write coming back?
            alt echo matches
                SE-->>FE: swallow (no-op)
            else not an echo
                SE->>AD: REST calls to propagate the change
                SE->>DB: record_echo on ADO side<br/>update PullRequestMap / ThreadMap / CommentMap
            end
        end
        FE-->>GH: 200 {ok: true}
    end
```

### 5.2 Inbound Azure DevOps webhook

```mermaid
sequenceDiagram
    participant AZ as Azure DevOps
    participant FE as FastAPI<br/>/webhooks/ado
    participant SE as SyncEngine.handle_ado
    participant DB as Database
    participant GH as GitHub
    participant GM as GitMirrorManager

    AZ->>FE: POST /webhooks/ado (HTTP Basic + optional shared header)
    FE->>FE: validate basic auth + shared secret
    alt auth invalid
        FE-->>AZ: 401
    else OK
        FE->>SE: handle_ado(delivery_id, payload)
        SE->>DB: record_delivery('ado', delivery_id)
        SE->>DB: match RepoPair by org/project/repository_id
        alt event == git.push
            SE->>GM: reconcile_refs (fetch + push + flag divergence)
        else event == git.pullrequest.*
            SE->>SE: consume_echo('ado','pr', id)
            SE->>GH: create or update PR + threads + statuses
        else event == ms.vss-code.git-pullrequest-comment-event
            SE->>SE: consume_echo on thread / thread_comment
            SE->>SE: refetch PR + reconcile threads
        end
        FE-->>AZ: 200 {ok: true}
    end
```

### 5.3 Periodic reconcile tick

```mermaid
sequenceDiagram
    participant T as Timer (ReconcileWorker)
    participant SE as SyncEngine.reconcile_all
    participant DB as Database
    participant GM as GitMirrorManager
    participant AD as ADO
    participant GH as GitHub

    T->>SE: tick every RECONCILE_INTERVAL_SECONDS
    SE->>DB: delete expired EchoOperations (prune_echoes)
    SE->>DB: select RepoPair where enabled=true
    loop for each pair
        SE->>GM: fetch all refs from ADO and GitHub
        loop for each ref
            SE->>SE: _reconcile_single_ref  (protected vs non-protected)
            SE->>GM: push/force-push/delete as required
            SE->>DB: upsert RefState, record divergence flag
        end
        SE->>AD: list all PRs
        loop for each ADO PR
            SE->>SE: sync_ado_pr_to_github
        end
        alt allow_github_pr_creation
            SE->>GH: list open PRs
            loop for each GH PR
                SE->>SE: sync_github_pr_to_ado
            end
        end
    end
```

## 6. Core design invariants

These are properties the rest of the code relies on. Violating any of these
silently is how this system gets into a bad state.

| # | Invariant | Where it is enforced | Consequences if broken |
|---|-----------|----------------------|------------------------|
| **I1** | Every webhook delivery is processed at most once per source. | `record_delivery` (`sync_engine.py:88-96`) + `Delivery` unique constraint (`models.py:175`). | Duplicate mirror writes; possible double comments. |
| **I2** | Every mirrored body carries a machine-readable marker. | All `render_*` functions in `markers.py` go through `append_marker`. | Loop. The inbound handler can't tell it's our own echo and will try to re-mirror. |
| **I3** | Every write across systems records an `EchoOperation` for the categories without a body. | `record_echo` after every `github.*`/`azure.*` mutation in `sync_engine.py`. | Loop for statuses, resolves, state transitions. |
| **I4** | Protected branches flow ADO → GitHub only. | `_reconcile_single_ref` (`sync_engine.py:534-543`). | Silent history rewrites on the authoritative side. |
| **I5** | Non-protected branches never get force-pushed by the service. | `_reconcile_single_ref` (`sync_engine.py:554-562`). | Lost commits on feature branches. |
| **I6** | GitHub is *not* the merge authority. | Guard at `sync_github_pr_to_ado` (`sync_engine.py:1024-1028`) — logs a warning if a GH merge bypassed ADO. | GitHub merges can escape the audit path. |
| **I7** | Fork-based GitHub PRs are rejected. | `sync_engine.py:933-934`. | Unexpected behavior; mirror attempts against a repo we cannot push to. |
| **I8** | Reconciliation must be able to reach the same final state as the webhook path. | Contract between `reconcile_repo_pair` and the per-event `sync_*` methods. | Webhooks miss → permanent drift. |

## 7. What lives outside this repo

The service deliberately has **no**:

- message queue, job runner, or retry worker,
- cache beyond the in-process `GitHubClient._installation_tokens` dict,
- UI,
- Alembic or any migration tool (schema is created with
  `Base.metadata.create_all`; see `sync_engine.py:81-83`),
- broad test coverage. A small `unittest`-based regression suite under
  `tests/` pins `Settings.protected_branch_patterns` env parsing
  (the failure mode that originally crashed the container at import
  time) — but the sync engine, marker/echo logic, REST clients,
  reconciler convergence, and webhook flows are all uncovered. See
  [10-flaws-and-risks.md](10-flaws-and-risks.md) F-25.

See [10-flaws-and-risks.md](10-flaws-and-risks.md) for the hardening
implications.

## 8. Minimum viable mental model

If you take nothing else from this doc, take these four points:

1. **Two pipes**: Git refs through a bare mirror, everything else through
   REST APIs. They never mix.
2. **ADO wins**: every divergence decision defaults toward Azure DevOps.
3. **Marker + echo**: every outbound write is tagged so the returning
   webhook can recognize itself and stop.
4. **Reconciler is required**: webhooks alone are never enough; if you
   introduce a new sync path, make sure the reconciler would reach the same
   state.

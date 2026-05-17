# 08 — Periodic Reconciler

The service does **not** treat webhooks as reliable. Webhooks can be lost,
arrive out of order, or fire against an unavailable service. A background
reconciler sweeps every repo pair on a timer and converges state.

This document describes what the reconciler does, why, and how it
interacts with the webhook path.

## 1. Component map

```mermaid
flowchart LR
    subgraph Runtime["FastAPI process"]
        LS[lifespan handler]
        RW[ReconcileWorker<br/>threading.Thread, daemon=True]
        ENG[SyncEngine]
    end
    LS -->|on startup| RW
    RW -->|every interval_seconds| ENG
```

- `ReconcileWorker` is defined at `main.py:24-44`.
- It's started from the FastAPI `lifespan` context manager
  (`main.py:50-58`) unless `DISABLE_RECONCILE_WORKER` is truthy
  (`1`, `true`, `yes` — case insensitive).
- The worker uses a `threading.Event` stop flag and `stop_event.wait(…)`
  as the pacing primitive — this is a daemon thread, so process shutdown
  kills it, but `lifespan` also calls `worker.stop()` on graceful shutdown.

## 2. Cadence and shutdown

- Interval: `RECONCILE_INTERVAL_SECONDS` (default **120 s**, from
  `config.py:24`).
- Each tick is: `sync_engine.reconcile_all()`, catch any exception, log,
  then `stop_event.wait(interval)`.
- Shutdown: `lifespan` calls `worker.stop()` which sets the event and
  joins the thread with `timeout=max(5, interval)`.

**Gotcha.** On shutdown, the join can wait up to the full interval. If
the reconciler is mid-way through a big sweep, it will actually finish
the current `reconcile_all()` call before the wait unblocks.

## 3. `reconcile_all` and `reconcile_repo_pair`

### 3.1 `reconcile_all` (`sync_engine.py:442-450`)

```mermaid
flowchart TD
    T[tick] --> S[session_scope]
    S --> PE[prune_echoes]
    PE --> Pairs[select RepoPair where enabled=True]
    Pairs --> Loop{for each pair}
    Loop -->|try| RP[reconcile_repo_pair]
    Loop -->|except| Log[log + continue with next pair]
    RP --> Loop
    Log --> Loop
```

**Transaction boundary.** `reconcile_all` opens one `session_scope()` for
the whole sweep (`sync_engine.py:443`). This means a single exception
anywhere inside `reconcile_repo_pair` that escapes the `try/except`
blocks will roll back **all** DB writes from the tick.

In practice the top-level `try/except` in `reconcile_all` catches
per-pair exceptions (449-450), and `reconcile_repo_pair` catches
per-PR exceptions (459-460, 468-469), so the session usually commits in
full. But it is not impossible for an exception outside those guards to
roll back a whole tick's worth of state.

### 3.2 `reconcile_repo_pair` (`sync_engine.py:452-469`)

```mermaid
flowchart TD
    Start --> R1[reconcile_refs — full ref sweep]
    R1 --> PR1[list ADO PRs, status=all]
    PR1 --> Loop1{for each ADO PR}
    Loop1 --> Sync1[sync_ado_pr_to_github<br/>— recreates if missing, updates otherwise]
    Loop1 -->|next| Loop1
    Sync1 --> Loop1

    Loop1 -->|done| Flag{pair.allow_github_pr_creation?}
    Flag -->|no| End
    Flag -->|yes| PR2[list open GitHub PRs]
    PR2 --> Loop2{for each GH PR}
    Loop2 --> Sync2[sync_github_pr_to_ado<br/>— creates ADO PR if missing]
    Loop2 -->|next| Loop2
    Sync2 --> End
```

**Coverage claim.** Between `reconcile_refs` and per-PR re-sync, every
piece of state covered by the webhook path is also covered by this
method. That claim is worth scrutinizing:

- **Ref state** → covered by `reconcile_refs`.
- **PR create/update** → covered by `sync_ado_pr_to_github` and
  `sync_github_pr_to_ado`.
- **Threads** → covered because `sync_ado_pr_to_github` calls
  `sync_ado_threads_to_github` (646) and `sync_github_pr_to_ado` does
  *not* reciprocally mirror GitHub-origin threads. **This is an asymmetry
  worth noting**: threads created on GitHub that never trigger a webhook
  will *not* be picked up by the reconciler — the reconciler only
  recreates the *PR* from GitHub and trusts the ADO side to already have
  the threads. See [10-flaws-and-risks.md](10-flaws-and-risks.md).
- **Statuses** → covered by `sync_ado_statuses_to_github` (call site
  647) and `sync_github_statuses_to_ado` (648) invoked inside
  `sync_ado_pr_to_github`.
- **Merge completion** → covered by the `status_name == 'completed'`
  branch in `sync_ado_pr_to_github` (651-673).

**Scope note.** `reconcile_repo_pair` lists **all** ADO PRs
(`status='all'`) and **open** GitHub PRs. Closed GitHub PRs are not
revisited — once a PR is closed on GitHub, it will not be re-synced from
GH unless a webhook reopens it. This is probably fine because ADO is
authoritative and will pull the correct state via ADO→GH sync anyway.

## 4. Interaction with the webhook path

### 4.1 Shared state

Both paths call the **same `SyncEngine` methods**, so webhook and
reconciler produce identical outcomes. The reconciler simply arrives at
them on a timer rather than an event.

### 4.2 Concurrency

There is **no explicit lock** between the webhook path and the reconciler
— they run in different threads of the same process (FastAPI request
thread pool vs. `reconcile-worker` daemon thread).

- SQLAlchemy sessions are thread-local via `sessionmaker`.
- Conflict resolution is at the DB level: unique constraints ensure only
  one `PullRequestMap` / `ThreadMap` / `Delivery` row per identity;
  concurrent writers see an `IntegrityError` on conflict.
- Git operations in `GitMirrorManager` shell out to `git` without any
  cross-process locking on the mirror directory. Two concurrent
  `fetch_all` calls against the same mirror could race on `FETCH_HEAD`
  but Git itself usually handles this.

**Gotcha.** Two concurrent `_reconcile_single_ref` calls for the same
ref from two different callers (webhook + reconcile tick) could issue
duplicate or out-of-order `push`es. The worst case is typically benign
(push rejected or applied twice), but see
[10-flaws-and-risks.md](10-flaws-and-risks.md) §Concurrency.

### 4.3 Echo prune timing

`reconcile_all` calls `prune_echoes(session)` at the top of every tick
(`sync_engine.py:444`). `consume_echo` also prunes on every call
(`sync_engine.py:125`). Between these two, the echo table stays bounded.

## 5. Disabling the reconciler

Set `DISABLE_RECONCILE_WORKER=1` (or `true` / `yes`) in the environment.
The worker is not started at lifespan startup
(`main.py:53-54`) but the webhook path still works as normal.

Use cases:

- Debugging a single webhook flow without noise.
- Running the service in a test harness where the DB is fresh per test.
- Running as a pure webhook ingress without the repair layer (not
  recommended for production).

## 6. Cost and scaling notes

A reconciler tick costs, per pair:

| Step | REST calls |
|------|------------|
| `fetch_all` | 2 `git fetch` processes (ADO + GitHub) |
| ADO PR list | 1 `GET pullRequests?searchCriteria.status=all&$top=1000` |
| For each ADO PR | 1 `get_pull` on ADO, multiple mirror calls on GitHub, 1 `list_threads`, 1 `list_pr_statuses`, plus N per-thread/comment/status calls |
| GitHub PR list | paginated `GET /pulls?state=open` until short page |
| For each GitHub PR | another full `sync_github_pr_to_ado` |

For an active repo pair with dozens of open PRs and busy comment
histories, a tick can involve hundreds of API calls. At the default
120 s interval this approaches or crosses into GitHub rate-limit
territory (authenticated installations: 5,000 req/hr per installation).

See [10-flaws-and-risks.md](10-flaws-and-risks.md) §Reconciler cost.

## 7. Observability

The only built-in signal is logging:

- `"Periodic reconciliation failed"` (with traceback) on unhandled
  exception in the tick.
- `"Reconcile failed for %s: %s\n%s"` per failing repo pair.
- `"Failed syncing Azure PR %s to GitHub: %s"` per failing ADO PR.
- `"Failed syncing GitHub PR %s to Azure DevOps: %s"` per failing GH PR.

There are no counters, no metrics, no tracing. Adding OpenTelemetry is
called out as a hardening follow-up in the README.

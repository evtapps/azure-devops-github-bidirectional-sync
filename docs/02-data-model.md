# 02 — Data Model

All persistent state lives in **eight SQLAlchemy ORM tables** defined in
`src/ado_gh_sync/models.py` and accessed through the session factory in
`src/ado_gh_sync/database.py`. Schema is created by
`Base.metadata.create_all(ENGINE)` at startup
(`sync_engine.py:81-83`, invoked from `main.py:52`).

There are **no migrations**. Schema evolution requires either a hand-edited
migration or dropping/recreating tables; see
[10-flaws-and-risks.md](10-flaws-and-risks.md).

## 1. Entity-relationship diagram

```mermaid
erDiagram
    RepoPair ||--o{ UserMapping : "identity mappings"
    RepoPair ||--o{ PullRequestMap : "mirrored PRs"
    RepoPair ||--o{ RefState : "ref states"
    RepoPair ||--o{ EchoOperation : "per-pair echoes"
    PullRequestMap ||--o{ ThreadMap : "threads in the PR"
    ThreadMap ||--o{ CommentMap : "comments in the thread"

    RepoPair {
        int id PK
        string name
        string gh_owner
        string gh_repo
        int gh_installation_id
        string ado_organization
        string ado_project
        string ado_repository_id
        string ado_repository_name
        string default_branch
        json protected_branch_patterns_json
        bool allow_github_feature_branch_pushes
        bool allow_github_pr_creation
        bool allow_github_close_to_ado
        bool allow_github_merge_to_ado
        bool enabled
        json metadata_json
    }
    UserMapping {
        int id PK
        int repo_pair_id FK
        string ado_user_id
        string ado_unique_name
        string ado_display_name
        int gh_user_id
        string gh_login
        string gh_display_name
        bool enabled
    }
    PullRequestMap {
        int id PK
        int repo_pair_id FK
        int ado_pull_request_id
        int gh_pull_number
        string origin
        string source_ref
        string target_ref
        string ado_status
        string gh_state
        string last_synced_head_sha
        string last_note
        string completed_merge_strategy
        json metadata_json
    }
    ThreadMap {
        int id PK
        int repo_pair_id FK
        int pull_request_map_id FK
        int ado_thread_id
        string ado_thread_kind  "general or file"
        int gh_issue_comment_id
        int gh_review_comment_id
        string gh_review_thread_node_id
        int gh_review_id
        json metadata_json
    }
    CommentMap {
        int id PK
        int repo_pair_id FK
        int thread_map_id FK
        int ado_comment_id
        int gh_comment_id
        string gh_comment_type "issue or review"
        bool is_root
        int parent_ado_comment_id
        int parent_gh_comment_id
        json metadata_json
    }
    RefState {
        int id PK
        int repo_pair_id FK
        string ref_name
        string ado_sha
        string gh_sha
        bool divergence_detected
        text last_error
    }
    Delivery {
        int id PK
        string source  "gh or ado"
        string delivery_id
        string event_type
        datetime processed_at
    }
    EchoOperation {
        int id PK
        string source_system
        string target_system
        string category
        string resource_key
        int repo_pair_id FK nullable
        datetime expires_at
        datetime created_at
    }
```

## 2. Table-by-table detail

### 2.1 `RepoPair` — unit of configuration

**Purpose.** One row per mirrored repository pair. Owns all per-pair policy:
auth, protected branches, and which sync directions are allowed.

**Location.** `models.py:12-46`.

**Unique constraints.**

- `(gh_owner, gh_repo)` — a GitHub repo participates in at most one pair.
- `(ado_organization, ado_project, ado_repository_id)` — same for ADO.

**Policy flags.** These determine the direction of sync and are checked
throughout `sync_engine.py`.

| Flag | Default | Effect |
|------|--------:|--------|
| `allow_github_feature_branch_pushes` | `True` | Allow GH → ADO fast-forward on non-protected refs (`sync_engine.py:506`, `:549`). |
| `allow_github_pr_creation` | `True` | Reconciler will create ADO PRs from GitHub PRs (`sync_engine.py:462`). The live webhook path still enforces this at `sync_engine.py:947-948`. |
| `allow_github_close_to_ado` | `False` | A GitHub "closed without merge" propagates to ADO abandon (`sync_engine.py:1030-1038`). |
| `allow_github_merge_to_ado` | `False` | Currently only inspected to log a warning when GH merges happen despite ADO being authoritative (`sync_engine.py:1024-1028`). |

**Gotcha.** `gh_installation_id` is resolved lazily on first use
(`sync_engine.py:152-159`). If a GitHub App is re-installed, the cached ID
will be stale until you clear it manually.

**Gotcha.** `protected_branch_patterns_json` falls back to the global
`settings.protected_branch_patterns` when empty (`sync_engine.py:161-162`),
so an empty list silently uses defaults rather than "nothing is protected."

### 2.2 `UserMapping` — ADO ↔ GitHub identity bridge

**Purpose.** Maps an ADO identity to a GitHub identity within the scope of a
single `RepoPair`. Used to request reviewers on the other side and to map
vote / review transitions.

**Location.** `models.py:48-70`.

**Unique constraints.**

- `(repo_pair_id, ado_user_id)`
- `(repo_pair_id, gh_login)`

**Lookup paths.**

- By GitHub login: `find_user_mapping_by_gh` (`sync_engine.py:164-171`).
- By ADO user id *or* unique name (OR): `find_user_mapping_by_ado`
  (`sync_engine.py:173-194`).

**Gotcha.** The uniqueness is scoped *per pair*. The same human across two
pairs requires two rows.

### 2.3 `PullRequestMap` — PR ↔ PR bridge

**Purpose.** One row per cross-system PR. Holds the IDs on both sides, the
source/target refs, and the last-observed state for reconciler diffs.

**Location.** `models.py:73-100`.

**Unique constraints.**

- `(repo_pair_id, ado_pull_request_id)`
- `(repo_pair_id, gh_pull_number)`

**`origin`** is `'ado'` or `'gh'`, set at creation and not updated (see
`get_or_create_pr_map` `sync_engine.py:221-227`: origin only backfills if
currently null, preserving the first-seen origin).

**Non-obvious fields.**

- `last_synced_head_sha` — the last HEAD SHA we saw on the PR. The
  status-sync path (`sync_github_statuses_for_payload`
  `sync_engine.py:1516-1526`) matches inbound `status` / `check_run`
  webhooks to PRs by *exact match* on this field. If the PR's head advances
  between the status firing and the PR update, statuses on the older SHA
  will silently not propagate.
- `completed_merge_strategy` — set from ADO's
  `completionOptions.mergeStrategy` (`sync_engine.py:623`), drives the
  close-vs-infer decision at merge time.

### 2.4 `ThreadMap` — ADO thread ↔ GitHub comment/review-thread bridge

**Purpose.** One row per ADO thread. Because GitHub has four different
comment-like concepts (issue comment, review comment, review thread,
review), this table carries **four optional GitHub identifiers** and a
`kind`.

**Location.** `models.py:103-126`.

**Mapping matrix.**

| ADO thread kind | GitHub representation | Populated columns |
|------------------|-----------------------|-------------------|
| **general** (no `threadContext`) | Issue comment ("transcript") | `gh_issue_comment_id` |
| **general** (created from a GH review summary) | — (echo-only) | `gh_review_id` |
| **file** (has `threadContext`) — native mapping | Review comment + review thread | `gh_review_comment_id`, `gh_review_thread_node_id` |
| **file** — fallback when diff context is stale | Issue comment | `gh_issue_comment_id` |

**Unique constraint.** `(repo_pair_id, ado_thread_id)` — at most one row
per ADO thread.

**Gotcha.** `metadata_json` carries origin markers used by the engine:

- `gh_origin_root` — the thread was *created* from a GitHub review comment,
  so ADO-side updates should not push the root body back to GitHub
  (`sync_engine.py:765, 818-819, 1329`).
- `gh_origin_root_issue_comment_id` — stores the GitHub issue-comment ID
  that created a general thread (`sync_engine.py:1117`).

Without these hints, `sync_ado_thread_to_github` would overwrite a user-
written root with a marker-tagged mirror body.

### 2.5 `CommentMap` — individual comment ↔ comment bridge

**Purpose.** One row per mirrored comment inside a thread.

**Location.** `models.py:129-152`.

**Unique constraints.**

- `(repo_pair_id, ado_comment_id)`
- `(repo_pair_id, gh_comment_id, gh_comment_type)` — because the same
  numeric id can exist for both an issue comment and a review comment.

**Field semantics.**

| Field | Values | Meaning |
|-------|--------|---------|
| `gh_comment_type` | `'issue'` \| `'review'` | Which GitHub comment endpoint owns this id. |
| `is_root` | bool | True for the root comment of the thread (used to pick which body to update on review-summary / general-thread mirrors). |
| `parent_ado_comment_id` / `parent_gh_comment_id` | nullable | Used to reconstruct reply trees when mirroring. Note GitHub can only represent one level of review-comment nesting; deeper ADO trees are flattened when mirrored back. See [04-sync-engine.md](04-sync-engine.md) §Threads. |
| `metadata_json['gh_origin']` | bool | True if this comment was created on GitHub first, so ADO-side updates should not push edits back to GitHub (`sync_engine.py:842, 871, 1271, 1341`). |

### 2.6 `RefState` — observed SHAs per ref

**Purpose.** Per-ref ledger of last-observed SHAs on both sides, plus the
divergence flag.

**Location.** `models.py:155-169`. Written from
`upsert_ref_state` (`sync_engine.py:298-319`) and updated by
`_reconcile_single_ref` (`sync_engine.py:495-563`).

**Semantics of `divergence_detected`.**

- `False` (and both SHAs equal): refs match.
- `False` (one side null): the other side has been or will be synced
  according to protected-branch rules.
- `True`: **only set for non-protected refs with diverging history**. The
  reconciler stops and leaves it for human intervention; protected refs
  never end up in this state because ADO force-wins.

### 2.7 `Delivery` — webhook idempotency ledger

**Purpose.** Ensure each `(source, delivery_id)` is handled once.

**Location.** `models.py:172-182`.

**Behavior.** `record_delivery` (`sync_engine.py:88-96`) returns `False` on
duplicate. Both webhook handlers bail out in that case.

**Retention.** Rows are never pruned. This grows unbounded over time.
See [10-flaws-and-risks.md](10-flaws-and-risks.md).

### 2.8 `EchoOperation` — short-TTL loop-suppression table

**Purpose.** Before writing to system B, record an entry saying "we are
about to write `<category>:<resource_key>` to B." When B's webhook reports
that write back, the inbound handler consumes the entry and returns.

**Location.** `models.py:185-195`. Helpers: `record_echo`, `consume_echo`,
`prune_echoes` (`sync_engine.py:98-137`).

**Categories used in the code.**

| Category | Resource key format | Purpose |
|----------|---------------------|---------|
| `pr` | `str(pr_id)` | Suppress PR creation / update echoes. |
| `issue_comment` | `str(gh_comment_id)` | Suppress issue-comment echoes. |
| `review_comment` | `str(gh_review_comment_id)` | Suppress review-comment echoes. |
| `review_thread` | `str(gh_review_thread_node_id)` | Suppress thread-resolve echoes. |
| `thread` | `str(ado_thread_id)` | Suppress ADO thread echoes. |
| `thread_comment` | `f'{thread_id}:{comment_id}'` | Suppress ADO thread-comment echoes. |

**TTL.** Default 600 seconds (`sync_engine.py:110`). Expired rows are
deleted every time `consume_echo` or `prune_echoes` is called
(`sync_engine.py:98-99`).

**Gotcha.** Echoes are not tied to a specific delivery id, so a second
user-initiated event that happens to match the category+key within the TTL
will be mistakenly swallowed. See
[10-flaws-and-risks.md](10-flaws-and-risks.md) §Echo collisions.

### 2.9 `StatusMirror` — persistent dedup for ADO → GitHub commit statuses

**Purpose.** Without dedup, the reconciler re-POSTs identical commit
statuses to GitHub every cycle, accumulating against GitHub's hard cap of
**1000 statuses per (SHA, context)** until subsequent POSTs 422-fail with
`"maximum number of statuses"`. `StatusMirror` records the last successful
`(state, description, target_url)` per natural key, and the closure in
`sync_ado_statuses_to_github` skips the POST when nothing has changed.

**Natural key.** `(repo_pair_id, gh_owner, gh_repo, sha, context)`. Unique
constraint `uq_status_mirrors_target`.

**`exhausted_at`.** Terminal flag set when GitHub returns the 422 cap
error. Future POSTs for that `(sha, context)` are skipped without an API
call. GitHub exposes no per-status delete and no per-context counter reset;
recovery requires advancing the head SHA on the affected PR. A one-shot
startup summary (`_log_exhausted_statuses_startup_summary`) prints the
exhausted set so operators can spot stuck PRs.

**Cascade.** `repo_pair_id` is `ondelete='CASCADE'` — disabling a `RepoPair`
clears the mirror.

### 2.10 `AdoPrStatusMirror` — persistent dedup for GitHub → ADO PR statuses

**Purpose.** Symmetric to `StatusMirror` for the reverse direction. ADO
enforces a hard cap of **10000 statuses per pull request review** (PR-wide,
across all `(sha, context)` tuples — *not* per `(sha, context)` like
GitHub). Without dedup, every reconcile cycle and every collaboration
webhook re-POSTed every GitHub combined-status and check_run, blowing past
the cap on long-lived PRs.

**Natural key.** `(repo_pair_id, ado_pull_request_id, sha, context_genre,
context_name)`. Unique constraint `uq_ado_pr_status_mirrors_target`.
`context_genre` is always `'github-sync'` in current code (carried as a
column rather than implied for future-proofing and parallelism with
`StatusMirror`).

**No per-row exhaustion column.** Because ADO's cap is PR-wide rather than
per-(sha, context), the terminal flag lives on `PullRequestMap.metadata_json`
under key `ado_statuses_exhausted_at` (ISO 8601 timestamp). When set,
`sync_github_statuses_to_ado` short-circuits at the top of the method
before any HTTP fetch. ADO exposes no per-status delete and no per-PR cap
reset; the flag is permanent for the PR's lifetime. A startup summary
(`_log_exhausted_ado_pr_statuses_startup_summary`) prints exhausted PRs.

**Cascade.** `repo_pair_id` is `ondelete='CASCADE'` — disabling a `RepoPair`
clears the mirror.

## 3. Session lifecycle

- The factory is `SessionLocal` in `database.py:25` with
  `autoflush=False, autocommit=False, expire_on_commit=False`.
- The canonical pattern is `with session_scope() as session:` which commits
  on success and rolls back on exception (`database.py:28-38`).
- Almost every public `SyncEngine` method takes a `Session` so the caller
  controls the transaction boundary. The two exceptions —
  `handle_github`, `handle_ado`, `reconcile_all` — open their own
  `session_scope`.

**Invariant.** Each webhook handling is one transaction. Partial failure
rolls back state on both this table and the in-flight changes. The external
REST calls, of course, do *not* roll back.

## 4. Cross-table read/write summary

| Operation | Reads | Writes |
|-----------|-------|--------|
| Webhook received | `Delivery`, `EchoOperation`, `RepoPair` | `Delivery` (+1), conditionally `EchoOperation` (−1) |
| `sync_ado_pr_to_github` | `PullRequestMap`, `UserMapping` | `PullRequestMap` (upsert), `EchoOperation` (+n), `ThreadMap`, `CommentMap` |
| `sync_github_pr_to_ado` | `PullRequestMap`, `UserMapping` | same shape, writes into ADO, records echoes with `source_system='gh'` |
| `reconcile_refs` | `RefState` (implicit), fetches refs from both sides | `RefState` (upsert) |

## 5. Referential integrity behavior

- `UserMapping`, `PullRequestMap`, `ThreadMap`, `CommentMap`, and
  `RefState` all declare `ondelete='CASCADE'` on `repo_pair_id`.
- `ThreadMap` cascades on `pull_request_map_id`.
- `CommentMap` cascades on `thread_map_id`.
- `EchoOperation.repo_pair_id` is **nullable** (`models.py:193`). Current
  code always passes the pair id, but nothing forbids orphan echoes.

**Gotcha.** On SQLite, foreign key enforcement is off by default. The
schema is created, but `DELETE FROM repo_pairs` will *not* cascade on
SQLite unless you issue `PRAGMA foreign_keys = ON` per connection. This is
not done by `database.py` — see [10-flaws-and-risks.md](10-flaws-and-risks.md).

## 6. Where each table is touched (quick reference)

```
RepoPair            →  sync_engine.get_repo_pair_by_github / by_ado
                       cli.add-repo-pair / list-repo-pairs
UserMapping         →  sync_engine.find_user_mapping_by_*
                       cli.add-user-mapping
PullRequestMap      →  sync_engine.get_or_create_pr_map / find_pr_map_by_*
                       sync_engine.sync_ado_pr_to_github / sync_github_pr_to_ado
ThreadMap           →  sync_engine.get_or_create_thread_map
                       sync_engine.sync_ado_thread_to_github and its callees
                       sync_engine.sync_github_issue_comment_to_ado
                       sync_engine.sync_github_review_comment_to_ado
                       sync_engine.sync_github_review_to_ado
                       sync_engine.sync_github_review_thread_to_ado
CommentMap          →  sync_engine.get_comment_map_by_*
RefState            →  sync_engine.upsert_ref_state
                       sync_engine._reconcile_single_ref
Delivery            →  sync_engine.record_delivery
EchoOperation       →  sync_engine.record_echo / consume_echo / prune_echoes
```

# 04 — SyncEngine

`SyncEngine` (in `src/ado_gh_sync/sync_engine.py`, ~1550 lines) is the
coordinator. Every cross-system action — creating a mirrored PR, updating
a comment, recording a vote, closing a PR after merge — ends up in one of
its methods.

This document breaks the engine down by responsibility area and walks
through the non-obvious decision points. Line numbers refer to
`sync_engine.py` unless noted otherwise.

## 1. Construction and shared clients

```
SyncEngine.__init__ (74-79)
├── self.github = GitHubClient(settings)
├── self.azure  = AzureDevOpsClient(settings)
└── self.git    = GitMirrorManager(settings)
```

Two `SyncEngine` instances exist in a running process:

- `main.engine` (`main.py:15`) — used by the reconciler.
- `webhooks.engine` (`webhooks.py:17`) — used by webhook handlers.

They share the database but not the `GitHubClient._installation_tokens`
cache. This is a minor inefficiency (two cached tokens) but not a
correctness issue. See [10-flaws-and-risks.md](10-flaws-and-risks.md).

## 2. Public surface by area

| Area | Entry methods | Purpose |
|------|---------------|---------|
| **Webhook dispatch** | `handle_github`, `handle_ado` | Parse, deduplicate, and route an inbound event. |
| **Reconciliation** | `reconcile_all`, `reconcile_repo_pair`, `reconcile_refs`, `_reconcile_single_ref` | Sweep state on a timer. |
| **ADO → GitHub PR lifecycle** | `sync_ado_pr_to_github`, `sync_ado_threads_to_github`, `sync_ado_thread_to_github`, `_sync_ado_general_thread_to_github`, `_sync_ado_file_thread_to_github`, `sync_ado_statuses_to_github` | Create/update mirrored PR on GitHub + its threads + statuses. |
| **GitHub → ADO PR lifecycle** | `sync_github_pr_to_ado`, `sync_github_issue_comment_to_ado`, `_apply_github_command_to_ado_thread`, `sync_github_review_comment_to_ado`, `sync_github_review_to_ado`, `sync_github_review_thread_to_ado`, `sync_github_statuses_to_ado`, `sync_github_statuses_for_payload` | Create/update ADO PR + threads + reviewer votes + PR statuses. |
| **DB helpers** | `record_delivery`, `get_or_create_pr_map`, `get_or_create_thread_map`, `upsert_ref_state`, `find_*`, `get_comment_map_by_*` | Guard uniqueness, upsert mirrors. |
| **Loop prevention** | `record_echo`, `consume_echo`, `prune_echoes` | Short-TTL suppression ledger. |

## 3. Webhook dispatch (`handle_github`, `handle_ado`)

### 3.1 `handle_github` (324-390)

```mermaid
flowchart TD
    In[POST /webhooks/github parsed] --> RD[record_delivery 'gh', delivery_id]
    RD -->|duplicate| Ret1([return — already processed])
    RD -->|new| RP[lookup RepoPair by owner/repo]
    RP -->|no pair| Ret2([log + ignore])
    RP -->|pair found| Switch{event_name?}

    Switch -->|push, create, delete| RR[reconcile_refs]
    Switch -->|pull_request| EPR[consume_echo 'gh','pr',#number ?]
    EPR -->|hit| Ret3([swallow echo])
    EPR -->|miss| PF[fetch PR, sync_github_pr_to_ado]

    Switch -->|issue_comment where issue.pull_request| EIC[consume_echo 'gh','issue_comment',id ?]
    EIC -->|hit| Ret4([swallow])
    EIC -->|miss| SIC[sync_github_issue_comment_to_ado]

    Switch -->|pull_request_review_comment| ERC[consume_echo 'gh','review_comment',id ?]
    ERC -->|hit| Ret5([swallow])
    ERC -->|miss| SRC[sync_github_review_comment_to_ado]

    Switch -->|pull_request_review| ER[consume_echo 'gh','review',id ?]
    ER -->|hit| Ret6([swallow])
    ER -->|miss| SR[sync_github_review_to_ado]

    Switch -->|pull_request_review_thread| ERT[consume_echo 'gh','review_thread',id ?]
    ERT -->|hit| Ret7([swallow])
    ERT -->|miss| SRT[sync_github_review_thread_to_ado]

    Switch -->|status, check_run| SST[sync_github_statuses_for_payload]
```

**Notes.**
- Issue comments are only routed if `issue.pull_request` is present — the
  service ignores comments on non-PR issues. See 356.
- Push / create / delete collapse into a single `reconcile_refs` sweep
  rather than a single-ref update. See
  [10-flaws-and-risks.md](10-flaws-and-risks.md).

### 3.2 `handle_ado` (392-437)

ADO webhooks are parsed with `_ado_organization_from_payload`,
`_ado_project_from_payload`, `_ado_repository_id_from_payload`
(1531-1556). These are deliberately defensive because ADO's service-hook
payloads put the same information in different shapes depending on the
event.

```mermaid
flowchart TD
    In[POST /webhooks/ado parsed] --> RD[record_delivery 'ado', id]
    RD -->|dup| Ret1([return])
    RD -->|new| Ctx[extract org, project, repository_id]
    Ctx --> RP[lookup RepoPair]
    RP -->|none| Ret2([ignore])
    RP --> Switch{eventType?}

    Switch -->|git.push| RR[reconcile_refs]

    Switch -->|git.pullrequest.created / updated| EPR[consume_echo 'ado','pr',pr_id ?]
    EPR -->|hit| Ret3([swallow])
    EPR -->|miss| Fetch[fetch ADO PR, sync_ado_pr_to_github]

    Switch -->|ms.vss-code.git-pullrequest-comment-event| ET[consume_echo 'ado','thread', thread_id ?]
    ET -->|hit| Ret4([swallow])
    ET -->|miss| ETC[consume_echo 'ado','thread_comment', thread:comment ?]
    ETC -->|hit| Ret5([swallow])
    ETC -->|miss| Refetch[fetch ADO PR, sync_ado_pr_to_github]
```

**Gotcha.** ADO comment webhooks cause a full PR re-sync
(`sync_ado_pr_to_github`) rather than a narrow single-thread update. This
is simple and correct but expensive — every comment on a chatty PR
triggers N API calls. See [10-flaws-and-risks.md](10-flaws-and-risks.md).

## 4. ADO → GitHub PR lifecycle

### 4.1 `sync_ado_pr_to_github` (572-681)

```mermaid
sequenceDiagram
    participant ENG as SyncEngine
    participant GM as GitMirror
    participant GH as GitHub
    participant AD as Azure DevOps
    participant DB as DB

    ENG->>GM: reconcile_refs(pair)
    ENG->>DB: find_pr_map_by_ado(ado_pr_id)
    alt no PR map yet
        ENG->>GH: create_pull(title, head=src branch, base=target branch,<br/>body=render_pr_body_from_ado)
        ENG->>DB: get_or_create_pr_map(origin='ado')
        ENG->>DB: record_echo(source='ado', target='gh', cat='pr', key=gh_num)
    else PR map exists
        ENG->>GH: get_pull(mapping.gh_pull_number)
        ENG->>GH: update_pull(title, body, base, state)
        ENG->>DB: record_echo(...)
    end

    ENG->>DB: persist ado_status, last_synced_head_sha, completed_merge_strategy
    ENG->>GH: get_pull  (refresh)

    ENG->>ENG: for each ADO reviewer → map → gh_reviewers
    alt gh_reviewers non-empty
        ENG->>GH: request_reviewers
    end

    ENG->>ENG: sync_ado_threads_to_github
    ENG->>ENG: sync_ado_statuses_to_github
    ENG->>ENG: sync_github_statuses_to_ado (round-trip)

    alt ADO status == 'completed'
        ENG->>GM: reconcile_refs  (second pass to pick up merged target branch)
        alt merge strategy in {squash, rebase, rebaseMerge}
            ENG->>GH: issue_comment('ADO completed via <strategy>')
            ENG->>GH: update_pull(state='closed')
        else noFastForward
            ENG->>ENG: (let GitHub infer "merged" from the mirrored SHA)
        end
    else ADO status == 'abandoned'
        ENG->>GH: update_pull(state='closed')
    else ADO status == 'active' and GH closed unmerged
        ENG->>GH: update_pull(state='open')
    end
```

**Non-obvious details:**

- **`desired_state` determination (607-609).** The engine will *reopen* a
  GitHub PR if ADO is still `active` but GitHub was closed unmerged. This
  is the "ADO wins" rule applied to PR state.
- **Merge completion path (651-673).** When ADO merge strategy is
  `noFastForward`, the service does nothing to the GitHub PR state and
  trusts GitHub's own "merged indirectly" detection (which works when the
  exact merge commit lands on `base`). For `squash`/`rebase`/`rebaseMerge`,
  GitHub *cannot* detect the merge, so the service posts a completion
  note and explicitly closes the PR.
- **`sync_github_statuses_to_ado` is called inside this method.** This
  makes the ADO→GitHub path also round-trip any GH statuses back to ADO
  opportunistically — ensures idempotent final state on both sides after
  a single tick.

### 4.2 Thread sync: ADO → GitHub

Entry points: `sync_ado_threads_to_github` → per-thread
`sync_ado_thread_to_github` (703-723). The kind is detected by
`_ado_thread_kind` — `"file"` iff a `threadContext.filePath` is present
(689-690).

#### General threads (725-743)

One ADO general thread → one GitHub **issue comment** ("transcript
comment") that is re-rendered every time the ADO thread changes:

```mermaid
flowchart TD
    A[ADO general thread] --> B{thread_map.gh_issue_comment_id?}
    B -->|none| C[create_issue_comment body=render_ado_general_thread_transcript<br/>record_echo 'issue_comment']
    C --> D[store gh_issue_comment_id on ThreadMap]
    B -->|present| E[update_issue_comment with fresh transcript<br/>record_echo 'issue_comment']
```

**Special case.** If the ADO thread was originally created by *us* in
response to a GitHub **review summary** (i.e., `thread_map.gh_review_id`
is set), the engine returns early (717-718). This prevents writing a
duplicate transcript comment for something GitHub already represents
natively as a review.

#### File threads (745-881)

This is the most complex path in the codebase:

```mermaid
flowchart TD
    S[ADO file thread] --> R[root = first non-deleted comment]
    R --> H[pr_head_sha = lastMergeSourceCommit or lastMergeCommit or last_synced_head_sha]
    H --> Ctx[file_path + line + side from threadContext]

    Ctx --> C1{gh_review_comment_id already?}
    C1 -->|no| Try[try create_review_comment commit, path, line, side]
    Try -->|success| Found[find_review_thread_by_root_comment via GraphQL]
    Found --> StoreIds[store gh_review_comment_id, gh_review_thread_node_id]
    Try -->|exception| Fallback[create or update issue_comment with render_file_thread_fallback_comment]
    Fallback --> Stop1([done — fallback mode])

    C1 -->|yes but gh_origin_root| SkipRoot[skip root body update<br/>  replies only]
    C1 -->|yes| UpdRoot[update_review_comment with marker-rendered body<br/>resolve node_id if missing]

    SkipRoot --> Replies[for each non-root ADO comment]
    UpdRoot --> Replies
    Replies --> CReply{comment_map for this ADO reply?}
    CReply -->|no| Create[create_review_comment in_reply_to=gh_review_comment_id<br/>insert CommentMap]
    CReply -->|yes, not gh_origin| UpReply[update_review_comment]
    CReply -->|yes, isDeleted and not gh_origin| DeleteReply[delete_review_comment]
    Create --> Res
    UpReply --> Res
    DeleteReply --> Res
    Res[resolve_review_thread if node_id present<br/>using ado_status_name_to_thread_resolution]
```

**Invariants and gotchas:**

- **Fallback to issue comment** (795-807) happens on *any* exception from
  `create_review_comment`. This is broad — it will fall back on a
  transient 5xx too, leaving the thread in fallback mode unless fixed in
  a subsequent reconcile.
- **Reply flattening.** GitHub review-comment replies cannot nest deeper
  than one level. Every ADO reply is posted with
  `in_reply_to=gh_review_comment_id` (the *root*), regardless of the
  nesting in ADO. `parent_ado_comment_id` preserves the ADO-side tree in
  `CommentMap`, but it is not used to reconstruct a deeper GitHub tree.
- **`gh_origin_root` gate** (818-819) is critical. If the thread was
  *seeded* from a GitHub review comment, the service must not push a
  re-rendered marker body back over what the user actually wrote on
  GitHub.
- **Thread resolution state.** `ado_status_name_to_thread_resolution`
  (`utils.py:191-197`) maps ADO thread statuses `fixed`, `closed`,
  `bydesign`, `wontfix` (and their numeric equivalents) to "resolved" on
  GitHub. Any other state is "unresolved."

### 4.3 Status sync: ADO → GitHub

`sync_ado_statuses_to_github`. Two things are mirrored:

1. **Reviewer votes** → GitHub commit statuses with context
   `ado-review/<sanitized-reviewer>`. The vote mapping is in
   `utils.map_ado_vote_to_github_status`.
2. **Native ADO PR statuses** → GitHub commit statuses with context
   `ado-status/<genre>/<name>`. Statuses with `genre == 'github-sync'` are
   skipped — those were put there by the reverse direction and mirroring
   them back would loop.

**Invariant.** Any context starting with `ado-review/` or `ado-status/` on
the GitHub side is owned by this service. The reverse direction explicitly
skips those contexts when posting back to ADO.

**Persistent dedup.** Every POST goes through an inner `_post_with_dedup`
closure that checks `StatusMirror` (`models.py`, keyed on `(repo_pair_id,
gh_owner, gh_repo, sha, context)`). If `last_state`, `last_description`, and
`last_target_url` are unchanged since the last successful write, the POST is
skipped — no HTTP call, no DB write. After a successful POST the mirror is
upserted (savepoint + `IntegrityError` fallback for replica races) and a
short-TTL `EchoOperation` is recorded so the GitHub `status` webhook
bounceback is dropped.

**Terminal exhaustion.** GitHub enforces a hard cap of **1000 statuses per
`(SHA, context)`** and returns 422 `"maximum number of statuses"` once
reached. The closure catches that error and sets `StatusMirror.exhausted_at`,
which permanently suppresses future POSTs to that `(sha, context)`. GitHub
exposes no per-status delete and no per-context counter reset; recovery
requires advancing the head SHA. `_log_exhausted_statuses_startup_summary`
prints a one-shot operator-visible summary of exhausted rows on the first
`reconcile_all` per process.

**Context-based collapse.** ADO's `GET /pullRequests/{id}/statuses` returns
the full *history* (one row per CI transition, not one row per
`(genre, name)`). Walking history and posting each row trips the per-write
dedup as "different from the previous row" and burns through the cap quickly.
The path collapses to one row per sanitized GH context up front by
`max(status['id'])` (per-PR monotonic integer assigned at POST time) before
the post loop runs.

## 5. GitHub → ADO PR lifecycle

### 5.1 `sync_github_pr_to_ado` (932-1048)

```mermaid
sequenceDiagram
    participant ENG as SyncEngine
    participant GM as GitMirror
    participant AD as Azure DevOps
    participant GH as GitHub
    participant DB as DB

    ENG->>ENG: reject if head.repo.full_name ≠ pair  (fork guard)
    ENG->>GM: reconcile_refs(pair)
    ENG->>DB: find_pr_map_by_gh(number)

    alt no map
        ENG->>ENG: enforce allow_github_pr_creation + source ref pushable
        ENG->>AD: create_pull_request(title, desc, src/tgt refs, reviewers)
        ENG->>DB: get_or_create_pr_map(origin='gh')
        ENG->>DB: record_echo('gh','ado','pr', ado_pr_id)
    else map exists
        ENG->>AD: get_pull_request
        alt ado still 'active'
            ENG->>AD: update_pull_request(title, description, [targetRefName])
            ENG->>DB: record_echo(...)
        end
    end

    ENG->>DB: persist source_ref, target_ref, gh_state, last_synced_head_sha

    loop each requested_reviewer with mapping
        ENG->>AD: add_or_update_reviewer(vote=0)
    end

    alt gh.merged == True AND NOT allow_github_merge_to_ado
        ENG->>ENG: log warning (should not happen under correct protection)
    else gh.state == 'closed' AND NOT merged
        alt allow_github_close_to_ado
            ENG->>AD: update_pull_request(status='abandoned')
        else
            ENG->>AD: get_pull_request  (still active?)
            alt ADO still active
                ENG->>GH: update_pull(state='open')  (reopen mirror)
            end
        end
    end

    ENG->>ENG: sync_github_statuses_to_ado
```

**Non-obvious details:**

- **Fork guard** (933-934) uses GitHub's `head.repo.full_name` and
  accepts either `None` (same-repo PR with missing field) or an exact
  match. Any other value raises `RuntimeError`, which is surfaced as a
  500 to the webhook source.
- **Target-ref retarget** (989-990) is mirrored to ADO only if the target
  ref changed vs. the stored map. Source ref changes are *not* retargeted
  in ADO — they would require destroying and recreating the PR.
- **Closed-unmerged reopen** (1040-1045) — if GH is closed but ADO is
  still active, the engine *reopens* the GH PR. This is the symmetric
  counterpart of the same rule in `sync_ado_pr_to_github` and makes
  `active-on-ADO` the fixed point.

### 5.2 Thread sync: GitHub → ADO

Three separate entry points handle the three GitHub comment surfaces:

| Webhook | Handler | ADO side |
|---------|---------|----------|
| `issue_comment` on a PR | `sync_github_issue_comment_to_ado` (1050-1143) | Creates an ADO **general thread** with a single root comment. Subsequent edits of the same issue comment update the root. |
| `pull_request_review_comment` (line-tied) | `sync_github_review_comment_to_ado` (1197-1346) | Creates an ADO **file thread** with `threadContext` + `pullRequestThreadContext`; on any exception, falls back to a thread without context. |
| `pull_request_review` (review submit) | `sync_github_review_to_ado` (1371-1453) | Creates an ADO general thread with the review body (if any) and updates the reviewer's vote (approve/changes_requested → ±10). |
| `pull_request_review_thread` (resolve/unresolve) | `sync_github_review_thread_to_ado` (1455-1474) | Looks up the ThreadMap by `gh_review_thread_node_id` and flips ADO thread status between `ACTIVE` (1) and `FIXED` (2). |

**Universal pre-checks** in every path:

1. `extract_marker(comment.body)` → if a marker is present, the content
   originated from us; return (1055-1057, 1201-1202). This is the
   marker half of loop prevention.
2. `if user.login == github_bot_login: return` (1058-1059, 1203-1204) —
   the explicit GitHub App login check backs up the marker test.

**Slash commands** — the `/ado-thread-*` commands are parsed with
`markers.parse_ado_thread_command` (`markers.py:196-221`) and handled by
`_apply_github_command_to_ado_thread` (1145-1195):

- `/ado-thread-reply <id> body…` → create ADO thread comment, parented on
  the ADO root.
- `/ado-thread-resolve <id>` → set thread status to `FIXED` for file
  threads (value 2) or `CLOSED` for general threads (value 4).
  `_ado_thread_kind` decides.
- `/ado-thread-reopen <id>` → set thread status to `ACTIVE` (value 1).

**Key constants in play** (50-55):
```
ADO_THREAD_STATUS_ACTIVE   = 1
ADO_THREAD_STATUS_FIXED    = 2
ADO_THREAD_STATUS_WONTFIX  = 3
ADO_THREAD_STATUS_CLOSED   = 4
ADO_THREAD_STATUS_BYDESIGN = 5
ADO_THREAD_STATUS_PENDING  = 6
```

### 5.3 Review comments and iterations

A GitHub review comment on line L of file F must be translated into an
ADO thread whose `threadContext` points at the same diff position. ADO
additionally expects a `pullRequestThreadContext.changeTrackingId` so
that comments survive rebases.

`_find_ado_change_tracking_id_for_path` (1348-1369):

```
latest_id   = max(iteration.id for iteration in iterations)
previous_id = max(id for id in iterations if id < latest_id, default=1)
changes     = get_iteration_changes(latest_id, compare_to=previous_id)
for change in changes:
    if change.item.path == normalized_path:
        return AdoIterationMatch(change.changeTrackingId, previous_id, latest_id)
return AdoIterationMatch(None, previous_id, latest_id)  # no match
```

If no iterations exist, no context is attached. If iterations exist but
the path isn't in the changes list, the context is attached without a
`changeTrackingId`. **Gotcha.** The exception-catch wrapping the ADO
`create_thread` call (1306-1325) will fall back to posting the thread
without `threadContext` — meaning if ADO rejects a malformed context, the
comment does land, but disconnected from the diff.

### 5.4 Status / check-run sync: GitHub → ADO

Two triggers:

1. Inline during `sync_github_pr_to_ado` and `sync_ado_pr_to_github`.
2. On `status` or `check_run` webhook via `sync_github_statuses_for_payload`
   — matches PRs where `last_synced_head_sha` equals the status's SHA, then
   re-runs `sync_github_statuses_to_ado` for each.

`sync_github_statuses_to_ado`:

- Short-circuits at the top of the method if
  `PullRequestMap.metadata_json['ado_statuses_exhausted_at']` is set —
  permanent PR-wide guard, see "Terminal exhaustion" below. The check lives
  inside the per-PR method (not at the fan-out site) so when one head SHA
  maps to multiple PRs sharing the SHA, an exhausted PR doesn't stop the
  healthy ones.
- Fetches the combined GitHub status for the PR head (`/commits/{sha}/status`
  is already collapsed to one row per context).
- Skips contexts beginning with `ado-status/` or `ado-review/` (our own
  mirrors).
- Posts each remaining status to ADO as `genre='github-sync'`,
  `name=<sanitized context>`. The ADO→GitHub path similarly skips any ADO
  status with `genre='github-sync'` — preventing a loop.
- Lists check runs, **collapses to one row per sanitized name by max(`id`)**
  (re-runs of a workflow share name but get distinct ids — without collapse
  every historical run gets POSTed), then posts one ADO status per
  surviving check_run.

**Invariant.** `genre='github-sync'` is the loop-prevention identifier
for statuses. Every status created by the service uses this genre; every
inbound status mirror explicitly ignores it.

**Persistent dedup.** Every POST goes through an inner `_post_with_dedup`
closure that checks `AdoPrStatusMirror` (`models.py`, keyed on
`(repo_pair_id, ado_pull_request_id, sha, context_genre, context_name)`). If
`last_state`, `last_description`, and `last_target_url` are unchanged, the
POST is skipped — no HTTP call, no DB write. After a successful POST the
mirror is upserted using the same savepoint + IntegrityError pattern as the
GH-side `StatusMirror`. **No `EchoOperation` is recorded** here: ADO emits
no symmetric webhook on status POSTs (status changes are folded into
`git.pullrequest.updated`, which we need for other reasons), so an echo
under `category='status'` would have no symmetric consumer and would just
bloat `echo_operations`. A regression test (`test_no_echo_recorded_after_
successful_post`) pins this invariant.

**Terminal exhaustion.** ADO enforces a hard cap of **10000 statuses per
pull request review** (PR-wide, across all `(sha, context)` tuples — *not*
per `(sha, context)` like GitHub). When exceeded, ADO returns 500 with
`typeKey: "CodeReviewTooManyStatusRecords"`. The closure substring-matches
on the typeKey (the most stable surface across API versions and
localizations), sets `PullRequestMap.metadata_json['ado_statuses_exhausted_at']`,
logs once via a 1-hour throttle, and aborts the remaining loop. ADO exposes
no per-status delete and no per-PR cap reset; the flag is permanent for
the PR's lifetime. `_log_exhausted_ado_pr_statuses_startup_summary` (paired
with the GH-side summary) prints a one-shot operator-visible list of
exhausted PRs on the first `reconcile_all` per process.

## 6. Reconciliation (summary)

See [08-reconciler.md](08-reconciler.md) for details. The key points here
are the two public entry points:

- `reconcile_all` — iterates all enabled `RepoPair`s and runs
  `reconcile_repo_pair`.
- `reconcile_repo_pair`:
  1. `reconcile_refs` (full ref sweep)
  2. For every ADO PR (all statuses) → `sync_ado_pr_to_github`
  3. For every GitHub PR (open only, and only if
     `allow_github_pr_creation`) → `sync_github_pr_to_ado`

## 7. Failure handling

- Webhook handler top-level errors bubble up into `webhooks.py` and are
  turned into a 500 (`webhooks.py:49-51`, `:75-77`).
- `reconcile_all` wraps each pair in `try/except` and logs
  (`sync_engine.py:449-450`).
- `reconcile_repo_pair` does the same per-PR
  (`sync_engine.py:459-460, :468-469`).
- `_reconcile_single_ref` wraps each ref and writes `last_error` into
  `RefState` when something fails (`sync_engine.py:481-493`).
- Inside `_sync_ado_file_thread_to_github`, a `try/except` around
  `create_review_comment` falls back to an issue-comment transcript
  (795-807). The triggering exception is logged at `warning`.

**Gotcha.** Most `except Exception` blocks continue silently after a
log. A bad PR can effectively skip sync for minutes until the next
reconciler tick — there is no retry queue.

## 8. Diagrammatic cheat sheet

```mermaid
flowchart LR
    subgraph In[Inbound webhook or reconcile]
        WH[handle_github / handle_ado / reconcile_*]
    end
    subgraph ADO[ADO → GitHub]
        A1[sync_ado_pr_to_github]
        A2[sync_ado_threads_to_github]
        A3[sync_ado_statuses_to_github]
    end
    subgraph GH[GitHub → ADO]
        G1[sync_github_pr_to_ado]
        G2[sync_github_issue_comment_to_ado]
        G3[sync_github_review_comment_to_ado]
        G4[sync_github_review_to_ado]
        G5[sync_github_review_thread_to_ado]
        G6[sync_github_statuses_to_ado]
    end
    subgraph Git[Git]
        R[reconcile_refs]
    end
    WH --> A1
    WH --> G1
    WH --> G2
    WH --> G3
    WH --> G4
    WH --> G5
    WH --> R
    A1 --> A2
    A1 --> A3
    A1 --> G6
    A1 --> R
    G1 --> R
    G1 --> G6
```

# 07 — API Clients

Two thin HTTP clients shield the rest of the service from API quirks:

- `clients_github.GitHubClient` — REST + GraphQL against GitHub.
- `clients_azure.AzureDevOpsClient` — REST against Azure DevOps.

Both are `requests.Session`-based, synchronous, and share the same
minimalist pattern: auth headers + JSON in/out + `RuntimeError` on
unexpected status.

## 1. GitHubClient

Source: `src/ado_gh_sync/clients_github.py`.

### 1.1 Authentication flow

```mermaid
sequenceDiagram
    participant SE as Caller
    participant GC as GitHubClient
    participant Auth as /app/installations/{id}/access_tokens
    participant API as api.github.com

    SE->>GC: any method with installation_id
    GC->>GC: token cached and valid (>60s remaining)?
    alt cache hit
        GC->>API: Authorization: Bearer <token>
    else miss
        GC->>GC: _app_jwt (RS256, 9-min TTL, iss=App ID)
        GC->>Auth: POST with Authorization: Bearer <JWT>
        Auth-->>GC: {"token": "ghs_…", "expires_at": "…Z"}
        GC->>GC: store InstallationToken with expires_at_epoch
        GC->>API: Authorization: Bearer <token>
    end
```

Key implementation points (`clients_github.py`):

- `_app_jwt` (31-40): 9-minute TTL with `iat - 60s` to absorb clock skew.
  Algorithm is RS256 (`PyJWT[crypto]`).
- `get_installation_token` (97-118): caches per installation id in
  `self._installation_tokens`. `InstallationToken.is_valid` requires **60
  seconds** of remaining lifetime (line 22). If parsing `expires_at`
  fails, falls back to `now + 300s`.
- `get_installation_id` (93-95): `GET /repos/{owner}/{repo}/installation`
  — used once per `RepoPair` and cached to `pair.gh_installation_id`
  (`sync_engine.py:152-159`).

**Gotcha.** The cache is an in-memory dict per `GitHubClient` instance.
There are **two instances** in the running process (`main.py:15` and
`webhooks.py:17`), so tokens are minted twice. See
[10-flaws-and-risks.md](10-flaws-and-risks.md).

### 1.2 Request helpers

- `_base_headers(installation_id=None)` (42-53): sets
  `Accept: application/vnd.github+json`,
  `X-GitHub-Api-Version: 2022-11-28`, and either the App JWT (if no
  installation id) or the installation token.
- `_request(method, path, …)` (55-76): timeout 60 s; raises
  `RuntimeError` with status + response text when the status code is not
  in the `expected` tuple.
- `graphql(installation_id, query, variables)` (78-91): same auth; also
  raises if `payload["errors"]` is non-empty.

### 1.3 Endpoints exposed

REST:

| Method | GitHub endpoint | Purpose | Line |
|--------|-----------------|---------|------|
| `get_installation_id` | `GET /repos/{owner}/{repo}/installation` | Resolve App installation | 93 |
| `get_installation_token` | `POST /app/installations/{id}/access_tokens` | Mint installation token | 97 |
| `get_pull` | `GET /repos/{o}/{r}/pulls/{n}` | Fetch PR | 120 |
| `list_pulls` | `GET /repos/{o}/{r}/pulls` | Paginated PR list | 123 |
| `create_pull` | `POST /repos/{o}/{r}/pulls` | Create PR | 150 |
| `update_pull` | `PATCH /repos/{o}/{r}/pulls/{n}` | Update PR | 165 |
| `request_reviewers` | `POST /repos/{o}/{r}/pulls/{n}/requested_reviewers` | Add reviewers | 169 |
| `list_issue_comments` | `GET /repos/{o}/{r}/issues/{n}/comments` | Paginated | 187 |
| `create_issue_comment` | `POST /repos/{o}/{r}/issues/{n}/comments` | Create | 205 |
| `update_issue_comment` | `PATCH /repos/{o}/{r}/issues/comments/{id}` | Update | 214 |
| `delete_issue_comment` | `DELETE /repos/{o}/{r}/issues/comments/{id}` | Delete | 223 |
| `list_reviews` | `GET /repos/{o}/{r}/pulls/{n}/reviews` | Paginated | 226 |
| `list_review_comments` | `GET /repos/{o}/{r}/pulls/{n}/comments` | Paginated | 244 |
| `create_review_comment` | `POST /repos/{o}/{r}/pulls/{n}/comments` | Create line or reply | 262 |
| `update_review_comment` | `PATCH /repos/{o}/{r}/pulls/comments/{id}` | Update | 294 |
| `delete_review_comment` | `DELETE /repos/{o}/{r}/pulls/comments/{id}` | Delete | 303 |
| `create_review` | `POST /repos/{o}/{r}/pulls/{n}/reviews` | Submit review | 306 |
| `create_commit_status` | `POST /repos/{o}/{r}/statuses/{sha}` | Create status | 332 |
| `get_combined_status` | `GET /repos/{o}/{r}/commits/{ref}/status` | Read statuses | 357 |
| `list_check_runs` | `GET /repos/{o}/{r}/commits/{ref}/check-runs` | Paginated | 360 |

GraphQL:

| Method | Operation | Purpose | Line |
|--------|-----------|---------|------|
| `find_review_thread_by_root_comment` | `query pullRequest.reviewThreads` | Resolve root-comment id → thread node id | 379 |
| `resolve_review_thread` | `mutation resolveReviewThread` / `unresolveReviewThread` | Flip `isResolved` | 426 |

**Pagination.** All `list_*` endpoints paginate with `per_page=100` and
break when a short page is returned. Worst-case complexity is linear in
the number of items — no hard cap. Long comment histories will produce a
commensurate number of API calls per sync.

**`create_review_comment`** (`clients_github.py:262-292`):

- Reply mode: pass `in_reply_to` only. The endpoint ignores line / side.
- Line mode: pass `commit_id`, `path`, `line`, `side`, and optionally
  `start_line` + `start_side` for a multi-line comment.

### 1.4 Error semantics

Any non-`expected` status is a `RuntimeError` with the shape
`GitHub API <METHOD> <path> failed: <status> <response text>`
(line 75). This is the string that ends up in 500 webhook responses if
not caught upstream.

## 2. AzureDevOpsClient

Source: `src/ado_gh_sync/clients_azure.py`.

### 2.1 Authentication

Two supported modes (`clients_azure.py:16-29`):

```mermaid
flowchart TD
    A[Settings] --> B{AZDO_BEARER_TOKEN?}
    B -->|yes| C[Authorization: Bearer <token>]
    B -->|no| D{AZDO_PAT?}
    D -->|yes| E[Authorization: Basic base64:PAT]
    D -->|no| F[RuntimeError 'Neither AZDO_BEARER_TOKEN nor AZDO_PAT is configured']
```

Headers always include `User-Agent: ado-gh-sync`,
`Accept: application/json`, and `Content-Type: application/json`.

**Gotcha.** This is a *different* token than the Git-protocol token used
by `GitMirrorManager._ado_git_env`. Either may be bearer or PAT, but
they're consumed in different places. Misconfiguration is possible: you
can have one mode working and the other broken. The service will succeed
at one and fail at the other on the first use.

### 2.2 Request pipeline

`_request(method, organization, project, path, …)` (31-56):

- URL: `{AZDO_API_BASE_URL}/{organization}/{project}/_apis/{path}`
- `api-version` default: `7.1`, overridable per call.
- Timeout: 60 s.
- Raises `RuntimeError` with status + response text on unexpected codes.

### 2.3 Endpoints exposed

| Method | ADO endpoint | Purpose | Line |
|--------|--------------|---------|------|
| `get_pull_request` | `GET git/repositories/{id}/pullRequests/{pr}` | Fetch PR | 58 |
| `list_pull_requests` | `GET git/repositories/{id}/pullRequests` | List by search criteria | 67 |
| `create_pull_request` | `POST git/repositories/{id}/pullRequests` | Create PR | 95 |
| `update_pull_request` | `PATCH git/repositories/{id}/pullRequests/{pr}` | Update | 128 |
| `list_reviewers` | `GET .../reviewers` | List | 146 |
| `add_or_update_reviewer` | `PUT .../reviewers/{reviewer_id}` | Upsert vote | 156 |
| `list_threads` | `GET .../threads` | List threads | 181 |
| `get_thread` | `GET .../threads/{id}` | Fetch one | 191 |
| `create_thread` | `POST .../threads` | Create | 200 |
| `update_thread` | `PATCH .../threads/{id}` | Update (status) | 217 |
| `create_thread_comment` | `POST .../threads/{id}/comments` | Add comment | 235 |
| `update_thread_comment` | `PATCH .../threads/{id}/comments/{c}` | Edit | 259 |
| `delete_thread_comment` | `DELETE .../threads/{id}/comments/{c}` | Delete | 280 |
| `list_iterations` | `GET .../iterations` | PR iterations | 297 |
| `get_iteration_changes` | `GET .../iterations/{it}/changes` | Iteration diff | 307 |
| `list_pr_statuses` | `GET .../statuses` | List PR statuses | 329 |
| `create_pr_status` | `POST .../statuses` | Create PR status | 339 |

### 2.4 Iteration API — used for file-thread context

Azure DevOps models the diff for a PR as a sequence of **iterations**.
Each iteration describes a push into the source branch. To attach a
comment to a specific line that survives rebasing, ADO wants:

- `threadContext.filePath`, `rightFileStart.line` (or `leftFileStart.line`)
- `pullRequestThreadContext.changeTrackingId`
- optional `iterationContext.{firstComparingIteration, secondComparingIteration}`

`SyncEngine._find_ado_change_tracking_id_for_path`
(`sync_engine.py:1348-1369`) takes the latest iteration, compares against
the previous, and looks for the file path in the resulting change list.
See [04-sync-engine.md](04-sync-engine.md) §Review comments and iterations.

## 3. What is deliberately missing

Neither client implements:

- **Retries** or backoff on transient errors (5xx, 429 rate limit).
- **Rate-limit observance.** GitHub returns `X-RateLimit-*` headers;
  nothing in the client inspects them.
- **Circuit breaker / bulkhead.**
- **Pagination caps.** `list_pulls` and friends will happily page
  forever.
- **Connection pooling beyond what `requests.Session` does by default.**

These are appropriate to add for production hardening but are
intentionally out of scope for the reference implementation. See
[10-flaws-and-risks.md](10-flaws-and-risks.md).

## 4. Cross-client interaction

Two clients + one `GitMirrorManager` form the outbound surface. The
table below shows which client is touched by each major sync method:

| Sync method | GitHubClient | AzureDevOpsClient | GitMirrorManager |
|-------------|:------------:|:-----------------:|:----------------:|
| `sync_ado_pr_to_github` | ✔ | ✔ (read only, via refetch) | ✔ (fetch + push) |
| `sync_github_pr_to_ado` | ✔ (read) | ✔ | ✔ |
| `sync_ado_threads_to_github` | ✔ | ✔ (list/get threads) | — |
| `sync_ado_statuses_to_github` | ✔ (write statuses) | ✔ (list statuses) | — |
| `sync_github_statuses_to_ado` | ✔ (read) | ✔ (write PR statuses) | — |
| `sync_github_review_comment_to_ado` | — | ✔ (create/update thread + comment + list iterations) | — |
| `sync_github_issue_comment_to_ado` | — | ✔ | — |
| `reconcile_refs` | — (only the Git mirror uses the token) | — | ✔ |

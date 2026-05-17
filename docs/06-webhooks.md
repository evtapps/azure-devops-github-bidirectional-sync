# 06 — Webhooks

Webhooks are the *primary* trigger for sync work. The reconciler
([08-reconciler.md](08-reconciler.md)) is the safety net that repairs
anything the webhooks miss.

Both endpoints live in `src/ado_gh_sync/webhooks.py`. They are thin
adapters: verify authenticity, verify delivery metadata, then hand off to
`SyncEngine.handle_github` / `SyncEngine.handle_ado`.

## 1. Endpoints

| Endpoint | Method | Source | Auth |
|----------|--------|--------|------|
| `/webhooks/github` | POST | GitHub App deliveries | HMAC-SHA256 signature (`X-Hub-Signature-256`) |
| `/webhooks/ado` | POST | ADO service hooks | HTTP Basic + optional shared-secret header |
| `/healthz` | GET | Load balancers | None |

Router: `webhooks.router` (`webhooks.py:16`) included in the FastAPI app
at `main.py:61`.

## 2. GitHub webhook

### 2.1 Signature verification

```mermaid
sequenceDiagram
    participant GH as GitHub
    participant EP as POST /webhooks/github
    participant VS as verify_github_signature
    participant SE as SyncEngine.handle_github

    GH->>EP: body + X-Hub-Signature-256: sha256=<hex>
    EP->>VS: secret, raw body bytes, signature header
    VS->>VS: expected = hmac_sha256(secret, body).hexdigest()
    VS->>VS: hmac.compare_digest(expected, supplied hex)
    alt mismatch or missing
        VS-->>EP: False
        EP-->>GH: 401 Invalid GitHub webhook signature
    else match
        VS-->>EP: True
        EP->>SE: handle_github(event, delivery_id, payload)
        SE-->>EP: (void)
        EP-->>GH: 200 {"ok": true}
    end
```

Source: `webhooks.py:31-52`, `utils.verify_github_signature`
(`utils.py:106-113`).

**Invariant.** If `GITHUB_WEBHOOK_SECRET` is not configured, the service
raises 500 rather than silently accepting unsigned payloads
(`webhooks.py:39-40`). The fail-closed behavior is deliberate.

**Gotcha.** Signature verification happens on the raw body bytes. FastAPI
reads the body once into `raw_body` (`webhooks.py:34`) and then parses it
again with `await request.json()` (`webhooks.py:46`). The parsing is
lenient on whitespace but the signature check is on the exact bytes —
that's correct and intended.

### 2.2 Required request headers

Validated at `webhooks.py:35-44`:

| Header | Purpose |
|--------|---------|
| `X-Hub-Signature-256` | HMAC SHA-256 of the body with `GITHUB_WEBHOOK_SECRET`. Must start with `sha256=`. |
| `X-GitHub-Event` | Event name (e.g. `pull_request`, `push`). |
| `X-GitHub-Delivery` | Unique delivery id — used as the idempotency key. |

Missing `X-GitHub-Event` or `X-GitHub-Delivery` → 400.

### 2.3 Events the engine actually handles

From `SyncEngine.handle_github` (`sync_engine.py:324-390`):

| `X-GitHub-Event` | Routing behavior |
|------------------|------------------|
| `push`, `create`, `delete` | `reconcile_refs(session, pair)` — a full per-pair sweep. |
| `pull_request` | Refetch PR + `sync_github_pr_to_ado`. Echo-guarded. |
| `issue_comment` (only if `issue.pull_request`) | `sync_github_issue_comment_to_ado`. Echo-guarded. |
| `pull_request_review_comment` | `sync_github_review_comment_to_ado`. Echo-guarded. |
| `pull_request_review` | `sync_github_review_to_ado`. Echo-guarded. |
| `pull_request_review_thread` | `sync_github_review_thread_to_ado`. Echo-guarded. |
| `status`, `check_run` | `sync_github_statuses_for_payload`. |

Any other event is logged (`Handling GitHub event=… action=… repo=…`,
`sync_engine.py:341`) and then falls off the bottom of the dispatch — i.e.
becomes a no-op.

### 2.4 GitHub App subscription requirements

Matching the README, to cover the events above the App must subscribe to:

- Push, Create, Delete
- Pull request
- Pull request review
- Pull request review comment
- Pull request review thread
- Issue comment
- Status
- Check run

Permissions required:

- Pull requests: **read/write**
- Contents: **read/write** (ref push/pull on repo)
- Issues: **read/write**
- Metadata: **read**
- Checks: **read**
- Commit statuses: **read/write**

## 3. Azure DevOps webhook

### 3.1 Authentication

ADO service hooks support HTTP Basic auth directly in the service-hook
config. The service validates credentials on every call
(`webhooks.py:55-66`):

```mermaid
sequenceDiagram
    participant AZ as Azure DevOps
    participant EP as POST /webhooks/ado
    participant SE as SyncEngine.handle_ado

    AZ->>EP: Authorization: Basic <base64(user:pass)><br/>optional shared secret header
    EP->>EP: decode basic creds
    alt user != AZDO_WEBHOOK_USERNAME or pass != AZDO_WEBHOOK_PASSWORD
        EP-->>AZ: 401 Invalid Azure DevOps webhook credentials
    else OK
        alt shared-secret header configured and wrong
            EP-->>AZ: 401 Invalid Azure DevOps shared secret header
        else OK
            EP->>EP: delivery_id = payload.id or payload.eventId
            alt no delivery_id
                EP-->>AZ: 400 missing id
            else OK
                EP->>SE: handle_ado(delivery_id, payload)
                EP-->>AZ: 200 {ok: true}
            end
        end
    end
```

**Gotcha.** The basic-auth comparison uses plain Python `!=` on strings
(`webhooks.py:59`). This is a **timing-oracle**: there is no
`hmac.compare_digest` equivalent on the ADO path, unlike the GitHub path.
See [10-flaws-and-risks.md](10-flaws-and-risks.md) §Timing side-channel.

**Gotcha.** If either `AZDO_WEBHOOK_USERNAME` or `AZDO_WEBHOOK_PASSWORD`
is unset, the comparison is done against an empty string. Anyone who can
reach the endpoint with an empty username + empty password would succeed.
See [10-flaws-and-risks.md](10-flaws-and-risks.md) §Auth bypass if
creds unset.

### 3.2 Required setup

Service-hook consumer URL: `https://<host>/webhooks/ado` with:

- **Username** = `AZDO_WEBHOOK_USERNAME`
- **Password** = `AZDO_WEBHOOK_PASSWORD`
- (optional) custom header `AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME =
  AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE`

Subscribe to at least:

- `git.push`
- `git.pullrequest.created`
- `git.pullrequest.updated`
- `ms.vss-code.git-pullrequest-comment-event`

### 3.3 Event dispatch

From `SyncEngine.handle_ado` (`sync_engine.py:392-437`):

| `eventType` | Routing |
|-------------|---------|
| `git.push` | `reconcile_refs`. |
| `git.pullrequest.created`, `git.pullrequest.updated` | Refetch + `sync_ado_pr_to_github`. Echo-guarded. |
| `ms.vss-code.git-pullrequest-comment-event` | Echo-guard on `thread` and `thread_comment`; else refetch PR and `sync_ado_pr_to_github`. |

Other events are ignored.

### 3.4 Organization / project / repository extraction

ADO service hooks put the same context in multiple payload shapes. The
engine tries them in order:

**Organization** (`sync_engine.py:1547-1556`):
1. `resourceContainers.collection.baseUrl` tail component
2. `resourceContainers.account.baseUrl` tail component
3. `resource.repository.url` or `resource.pullRequest.repository.url`,
   parsed after `dev.azure.com/`.

**Project** (`sync_engine.py:1538-1545`):
1. `resource.repository.project.name`
2. `resource.pullRequest.repository.project.name`
3. `resourceContainers.project.baseUrl` tail component.

**Repository ID** (`sync_engine.py:1531-1536`):
1. `resource.repository.id`
2. `resource.pullRequest.repository.id`
3. `resource.resource.repository.id`.

If any of the three is missing, the handler logs and returns
(`sync_engine.py:403-405`).

## 4. Shared webhook invariants

Both endpoints share three rules, encoded in code:

| Rule | GitHub path | ADO path |
|------|-------------|----------|
| Auth before work | `verify_github_signature` before parsing body | `_extract_basic_credentials` before parsing payload |
| Idempotency via unique delivery id | `X-GitHub-Delivery` recorded via `record_delivery('gh', id, event)` | `payload.id` (fallback `payload.eventId`) recorded via `record_delivery('ado', id, eventType)` |
| Repo-pair must exist and be enabled | `get_repo_pair_by_github(owner, repo, enabled=True)` | `get_repo_pair_by_ado(org, project, repo_id, enabled=True)` |

**Invariant I1 (from [01-architecture.md](01-architecture.md)).** A
delivery id is processed at most once. Both handlers call
`record_delivery` (`sync_engine.py:326-327, :395-396`) which returns
`False` on duplicate. On duplicate, the handler logs and returns without
mutating anything else.

## 5. Error path

Any exception raised inside `handle_github` / `handle_ado` is caught by
the route handler (`webhooks.py:49-51, :75-77`) and turned into a 500.

- The exception message is returned verbatim in the response body. That
  message can include raw API payload snippets (via
  `AzureDevOpsClient._request` or `GitHubClient._request` `RuntimeError`
  strings, which include response text). See
  [10-flaws-and-risks.md](10-flaws-and-risks.md) §PII leakage.
- There is **no retry** on the service side. GitHub and ADO will retry
  deliveries that receive non-2xx.

## 6. Delivery ↔ exception matrix

| Scenario | HTTP response | Downstream effect |
|----------|---------------|-------------------|
| Good delivery, fully processed | 200 | Delivery row inserted. |
| Duplicate delivery id | 200 | No-op; returns early. |
| Bad signature / auth | 401 | GitHub retries later; ADO retries per service-hook policy. |
| Missing required headers / payload keys | 400 | Source does not retry (by GitHub's rules); ADO may or may not retry. |
| Exception in `handle_*` | 500 | Source retries; `Delivery` row *is* still inserted before the exception (`record_delivery` is the first write), so the retry will see it as a duplicate and no-op. |

**Gotcha.** Because `Delivery` is recorded *before* any work, an
exception mid-processing means the retry is dropped as a duplicate. The
reconciler is the only path that will eventually reach the correct state.
See [10-flaws-and-risks.md](10-flaws-and-risks.md) §Delivery ledger vs.
partial processing.

## 7. Local testing

For exploratory testing:

```bash
# Disable the reconciler so the only thing moving state is your webhook POST
DISABLE_RECONCILE_WORKER=1 uvicorn ado_gh_sync.main:app --app-dir src --reload

# Sign a payload the way GitHub would:
python -c '
import hmac, hashlib, sys
secret = b"replace-me"
body = sys.stdin.buffer.read()
print("sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest())
' < payload.json

# POST it
curl -X POST http://localhost:8000/webhooks/github \
     -H "X-GitHub-Event: pull_request" \
     -H "X-GitHub-Delivery: local-test-$(date +%s)" \
     -H "X-Hub-Signature-256: <paste sig>" \
     -H "Content-Type: application/json" \
     --data-binary @payload.json
```

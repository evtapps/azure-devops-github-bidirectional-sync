# 10 — Flaws, Risks, and Known Limitations

This document catalogues the known weaknesses of the reference
implementation. Each entry is grounded in a specific code location and is
cross-referenced from the rest of the docs. It is intentionally
exhaustive — the service is a reference implementation, not a hardened
production system, and the README is explicit that hardening is left to
the operator.

Entries are categorized by class of concern:

1. [Security](#1-security)
2. [Correctness and concurrency](#2-correctness-and-concurrency)
3. [Scalability and performance](#3-scalability-and-performance)
4. [Operational and observability](#4-operational-and-observability)
5. [Architectural / design](#5-architectural--design)

Each entry follows the shape:

> **F-NN. Short title**
> **Where.** `file.py:line`.
> **What.** Concise description.
> **Impact.** What can go wrong.
> **Remediation.** How to fix, or why it is deliberately unfixed.

---

## 1. Security

### F-01. Timing side-channel on ADO webhook basic auth

**Where.** `webhooks.py:59`.

**What.** The ADO webhook verifies the decoded basic-auth credentials
with plain Python equality:

```python
if username != (settings.azdo_webhook_username or '') or password != (settings.azdo_webhook_password or ''):
    raise HTTPException(status_code=401, ...)
```

`!=` short-circuits on first differing byte, leaking timing information
about where the comparison failed.

**Impact.** Over the network, latency differences are usually small
relative to jitter, but a determined attacker with a low-latency path to
the service can mount a character-by-character guessing attack on the
password. The GitHub path avoids this pitfall
(`utils.verify_github_signature` uses `hmac.compare_digest`,
`utils.py:113`).

**Remediation.** Replace both comparisons with
`constant_time_compare` (already defined in `utils.py:102-103`) or
inline `hmac.compare_digest`.

---

### F-02. Auth bypass when ADO webhook credentials are unset

**Where.** `webhooks.py:59`, combined with `config.py` defaults.

**What.** If `AZDO_WEBHOOK_USERNAME` or `AZDO_WEBHOOK_PASSWORD` is not
configured, `settings.azdo_webhook_username or ''` evaluates to the
empty string. The comparison then becomes `username != ''` — and any
request with an empty basic-auth string (`Authorization: Basic Og==`
decodes to `:`) succeeds.

**Impact.** A misconfigured deployment (expected secret not injected at
runtime) silently accepts *any* request to `/webhooks/ado` that supplies
empty basic credentials. Unlike the GitHub path — which fails closed in
the absence of `GITHUB_WEBHOOK_SECRET` (`webhooks.py:39-40`) — this path
fails *open*.

**Remediation.** At startup, fail hard if either `azdo_webhook_username`
or `azdo_webhook_password` is empty (e.g. in the `lifespan` handler or a
Pydantic validator on `Settings`). Consider also requiring the optional
shared-secret header unconditionally.

---

### F-03. PII / internal-info leakage in 500 responses

**Where.** `webhooks.py:51, 77`; underlying errors are from
`clients_github.py:55-76` and `clients_azure.py:31-56`.

**What.** Both webhook endpoints catch `Exception` and re-raise as
`HTTPException(status_code=500, detail=str(exc))`. The clients raise
`RuntimeError` whose message embeds the *full* response body from the
upstream API. So a transient 403 from GitHub with a body containing an
installation id, a rate-limit message, an SSO URL, or even part of a
previously created comment is reflected in the 500 response to whoever
triggered the webhook.

**Impact.** GitHub and ADO retry on 5xx, so the leak is limited to their
delivery logs (which the operator usually controls). But any proxy or
log aggregator in front of the service sees the same body. For a
hardened deployment where webhook endpoints are behind a WAF or load
balancer shared with other tenants, this is a real information-leak risk.

**Remediation.** Log the full traceback server-side; return a generic
`{"ok": false}` plus a correlation id externally. The `RuntimeError`
payloads are valuable for debugging so the logging channel should keep
them.

---

### F-04. Duplicate `SyncEngine` instances cause duplicate token minting

**Where.** `main.py:15` and `webhooks.py:17` each do
`engine = SyncEngine(...)`.

**What.** Two independent `SyncEngine` objects exist in the process.
Each owns its own `GitHubClient`, and `GitHubClient` caches installation
tokens in an instance-level dict (`clients_github.py:97-118`). Webhook
traffic hits the `webhooks.engine`; the reconciler hits the `main.engine`
(via the lifespan-started worker). They do not share token caches.

**Impact.**

- Every installation's token is minted **twice** per 9-minute window —
  one extra `POST /app/installations/{id}/access_tokens` per window per
  installation. GitHub applies a per-App JWT rate limit, so large
  multi-pair deployments consume double their token-mint budget.
- Any in-memory cache that the engine later gains (e.g. repo-pair lookup
  cache, rate-limit counter) will similarly be duplicated.

**Remediation.** Construct a single `SyncEngine` in `main.py`, expose it
via FastAPI dependency injection or `app.state`, and have `webhooks.py`
fetch it from the request-scoped state rather than importing a module
singleton.

---

### F-05. Bearer / PAT token refresh is not handled

**Where.** `config.py` loads `AZDO_BEARER_TOKEN` once at import time via
`@lru_cache` on `get_settings` (`config.py`). `GitMirrorManager` writes
that token into `http.extraheader` per call
(`gitmirror.py:_ado_git_env`).

**What.** Entra bearer tokens expire (typically 1 h). If the operator
wires a bearer into `AZDO_BEARER_TOKEN`, the process has no refresh path —
tokens simply expire and every subsequent ADO call 401s.

**Impact.** A service started with a short-lived token works until the
token expires, then all ADO sync fails silently (the retry-absent
clients raise `RuntimeError`, which becomes a 500 per-webhook or a logged
exception per reconcile tick).

**Remediation.** Either document the PAT-only path as the supported
default (current state), or add MSAL/`azure-identity` token-source
wiring so bearer tokens are refreshed automatically.

---

### F-06. `.env.example` guidance may encourage secret leakage

**Where.** `.env.example`, `docker-compose.yml`.

**What.** The example file contains placeholder secret names. The
`docker-compose.yml` mounts the `.env` file directly. If an operator
`cp .env.example .env` and fills in real secrets, those secrets end up
in a plain-text file adjacent to the repo. Not a code flaw per se, but
worth calling out: the service has no secret-manager integration.

**Impact.** Operational — not code — but compounds with F-03 and F-05.

**Remediation.** Document or implement AWS Secrets Manager / Vault /
Azure Key Vault loading. Out of scope for the reference implementation.

---

## 2. Correctness and concurrency

### F-07. No concurrency lock between webhook thread and reconciler

**Where.** `main.py:24-44` (reconciler daemon thread) vs. FastAPI
request thread pool (webhook handlers).

**What.** Two threads can call into the same `SyncEngine` methods for
the same repo pair simultaneously (one via webhook, one via reconcile
tick). There is no mutex, no per-pair lock, no DB advisory lock.

**Impact.**

- Two concurrent `_reconcile_single_ref` calls may issue overlapping
  `git push` operations against the same remote ref. Git itself
  serializes server-side, so the worst case is one push being rejected
  as non-fast-forward and retried by whichever caller owned it. Benign
  in practice.
- Two concurrent `sync_ado_pr_to_github` calls for the same PR race on
  the ADO thread/GitHub review-comment creation paths. Because marker
  lookup (`find_thread_map_by_ado`) + `create_issue_comment` is not
  atomic, both callers may create *duplicate* transcript comments
  before the first one records the `ThreadMap` row. Unique constraints
  catch most DB-level duplicates (`IntegrityError`), but GitHub-side
  artifacts (the duplicated issue comment) persist.
- `EchoOperation` rows may collide (see F-10).

**Remediation.** Introduce a per-`(RepoPair.id)` reentrant lock held in a
process-local dict keyed by pair id, acquired at the top of
`reconcile_repo_pair`, `handle_github`, and `handle_ado`. For HA
deployments, use an advisory Postgres lock.

---

### F-08. SQLite foreign-key constraints silently ignored

**Where.** `database.py:16-21`.

**What.** SQLite requires `PRAGMA foreign_keys = ON` on every
connection to actually enforce foreign keys (the default is OFF). The
`make_engine` function does not set this pragma, so all the `ForeignKey`
declarations in `models.py` are structurally declared but never enforced
when `DATABASE_URL` is SQLite.

**Impact.** Orphan rows can be created or left behind (e.g. deleting a
`RepoPair` on SQLite leaves its `PullRequestMap`, `ThreadMap`,
`CommentMap`, `RefState`, `UserMapping`, `EchoOperation` rows dangling).
Postgres deployments are not affected.

**Remediation.** Register a `connect` event listener on the SQLAlchemy
engine that runs `PRAGMA foreign_keys = ON` on every connection
checkout, guarded by `settings.database_url.startswith('sqlite')`.

---

### F-09. `Delivery` row written before processing → retries no-op on failure

**Where.** `sync_engine.py:325-327` (GitHub path) and `:394-396` (ADO
path).

**What.** Both `handle_github` and `handle_ado` call `record_delivery`
as the first DB write inside the handler. If a subsequent exception
causes the 500 response, GitHub / ADO will retry the delivery. The retry
sees the delivery as a duplicate (the `Delivery` insert is committed as
part of the session the exception handler rolled back — *unless* the
exception rolls everything back, in which case the row is discarded,
which is the intended behavior).

Read the code carefully:

```python
with session_scope() as session:
    if not self.record_delivery(session, 'gh', delivery_id, event):
        return
    # ... process ...
```

If processing raises, `session_scope` rolls back — including the
`Delivery` row. That means the retry *does* re-process. So the flaw
described in `06-webhooks.md` §6 applies only if the exception is
caught inside the `with` block and the session commits anyway. In the
current code, no such catch exists, so retries *do* resume. Keep this
doc entry as a correctness note: **any future refactor that catches
exceptions inside `session_scope()` must not accidentally commit the
`Delivery` row without completing the work.**

**Remediation.** Add a test that asserts exceptions in handler bodies do
not leave `Delivery` rows behind. Consider two-phase delivery: insert
a `Delivery` row with `status='in_progress'`, flip to `completed` on
success; on retry, only treat `completed` as a duplicate.

---

### F-10. Echo scope is too narrow — cross-pair / cross-source collisions

**Where.** `sync_engine.py:124-137` (`consume_echo`).

**What.** `EchoOperation` rows carry `source_system`, `target_system`,
`category`, `resource_key`, and optional `repo_pair_id`. The
`consume_echo` lookup matches only on `target_system`, `category`, and
`resource_key` — it ignores `source_system` and `repo_pair_id`.

```python
existing = session.scalar(
    select(EchoOperation).where(
        EchoOperation.target_system == target_system,
        EchoOperation.category == category,
        EchoOperation.resource_key == resource_key,
    )
)
```

**Impact.**

- Two different repo pairs writing to the same category+key (e.g.
  `category='status'`, `resource_key='abc123sha:ci/build'`) will
  cross-consume each other's echo. This is theoretical — status keys
  embed per-pair context in practice — but nothing in the schema
  prevents a clash.
- Categories without globally unique keys (e.g. `pr_update` keyed by PR
  number) *will* collide across pairs. Two repo pairs with PR #42 both
  recently updated would cross-consume.

**Remediation.** Always scope `consume_echo` queries by `repo_pair_id`
(and optionally `source_system` when it disambiguates). The `record_echo`
call sites already pass `repo_pair_id` — the consumer side just needs to
use it.

---

### F-11. 600-second echo TTL is a heuristic, not a guarantee

**Where.** `sync_engine.py:110` (`ttl_seconds: int = 600`).

**What.** Echo rows expire 10 minutes after being written. If a
downstream webhook is delayed past 600 s (delivery retries, rate
limiting, outage), the service will process the bounce-back as a
first-class user edit and sync it *back*, potentially entering a
two-system echo loop with `<!-- ado-gh-sync -->` markers on both sides.

**Impact.** In theory, the marker check (`markers.extract_marker`) still
catches these, because any body written by the service carries a
marker. In practice:

- **Statuses** (`create_commit_status` / `create_pr_status`) have no
  body, so marker-based detection is impossible — echo is the only
  guard. Late-arriving status webhooks past 600 s will round-trip.
- **Thread status changes** (resolve/reopen) have no body — same
  vulnerability.

**Remediation.** Either increase the TTL dramatically (hours) at the
cost of larger echo table, or fingerprint the *content* (e.g. hash the
status tuple) to detect no-op writes post-hoc and avoid re-emitting
them.

---

### F-12. `_reconcile_single_ref` ADO-delete branch has tautological if/else

**Where.** `sync_engine.py:513-521`.

**What.**

```python
if ado_sha is None and gh_sha is not None:
    if protected:
        self.git.delete_ref(pair, 'gh', ref_name, installation_token=gh_token)
        ...
        return
    # Feature branches can be removed from both sides if GitHub branch also disappeared.
    self.git.delete_ref(pair, 'gh', ref_name, installation_token=gh_token)
    ...
    return
```

Both branches of the `if protected` do the same thing: delete the
GitHub ref and record the state. The comment in the `else` branch
suggests an intent ("if GitHub branch also disappeared") that does not
match the code (GitHub branch is definitionally present, since
`gh_sha is not None`).

**Impact.** Today the behavior is consistent: ADO deletion mirrors to
GitHub. But the dead branch and stale comment signal a design
inconsistency or incomplete edit. Either the intent was to gate
non-protected deletes on `allow_github_feature_branch_pushes` (i.e.
treat feature-branch mirror deletion as a write that requires
permission), or the intent was to not delete non-protected GitHub
branches on ADO delete at all — and the code accidentally does.

**Remediation.** Decide the intended behavior:

- **Safe default**: only delete the GitHub ref when protected; leave
  feature branches intact unless `allow_github_feature_branch_pushes`
  is set.
- **Current behavior**: always mirror ADO deletions to GitHub. If this
  is intended, delete the dead `if protected` branch and update the
  comment to reflect the unconditional delete.

---

### F-13. Tags can never be protected

**Where.** `sync_engine.py:505` — `protected = is_branch_ref(ref_name) and is_protected_ref(...)`.

**What.** The `protected` flag explicitly requires `is_branch_ref` (i.e.
`refs/heads/...`). Any `refs/tags/...` ref, even if matched by a user's
`protected_branch_patterns`, is never treated as protected.

**Impact.** Tag reconciliation always goes through the non-protected
path. A user who expected tags matching `release/*` to be treated as
immutable cannot express that policy. Tag handling today mostly relies
on fast-forward semantics (tags don't move), so this is unlikely to
produce surprising data loss — but the naming is misleading.

**Remediation.** Rename `protected_branch_patterns` to
`protected_ref_patterns`, and loosen the check in `_reconcile_single_ref`
to treat tag matches as protected too. Review any callers that assume
the `is_branch_ref` constraint.

---

### F-14. Protected-pattern matching is case-sensitive via `fnmatch`

**Where.** `utils.py:74-87` (`is_protected_ref`).

**What.** Patterns are matched with `fnmatch.fnmatch`, which is
case-sensitive on POSIX and case-insensitive on Windows (under the
hood it calls `fnmatchcase`/`fnmatch` based on platform). On a Linux
container, `Main` does not match `main`.

**Impact.** Mixed-case ref names (`Feature/foo` vs. `feature/foo`) can
silently bypass protection on Linux. Git itself is case-sensitive so
this is usually a non-issue, but projects that use case-insensitive ref
conventions may hit false negatives.

**Remediation.** Use `fnmatch.fnmatchcase` with explicit lowercasing of
both sides, or keep `fnmatch` but document the case-sensitivity clearly.

---

### F-15. Fork pull requests rejected outright

**Where.** `sync_engine.py:933-934`.

**What.** `sync_github_pr_to_ado` rejects any PR whose head repo is not
the base repo (i.e. fork PRs). It raises:

> `Fork-based pull requests are not supported by this reference implementation`

**Impact.** Open-source repos that rely on fork-and-PR workflows cannot
use this service at all. Any fork PR causes the webhook to 500; the
delivery is retried forever by GitHub (until it gives up).

**Remediation.** Two possibilities:

1. Explicitly document this as unsupported and have the webhook handler
   return 200 with `{"ok": true, "skipped": "fork_pr"}` so GitHub does
   not retry.
2. Implement fork-PR mirroring by resolving the fork's ref into a
   disposable branch in the origin mirror. This is a non-trivial feature.

---

### F-16. Broad `except Exception` falls back to issue comment on transient errors

**Where.** `sync_engine.py` — file-thread mirror logic that falls back
to `render_file_thread_fallback_comment` on `Exception` when
`create_review_comment` fails.

**What.** The fallback path is designed to handle permanent failures —
e.g. the diff context has been rebased away and the comment cannot be
attached to a specific line. But the `except Exception` catch is broad:
a transient 5xx or network error also triggers the fallback, producing
a plain issue comment instead of a review comment.

**Impact.** Users see the comment appear as a transcript-style issue
comment rather than a line-anchored review comment, with no obvious way
to tell whether the diff context was genuinely stale or whether the
service just had a bad retry. Once the fallback fires, the `CommentMap`
points at the issue comment, and subsequent edits will update that
comment rather than retrying the review-comment path.

**Remediation.** Narrow the fallback to specific `RuntimeError` messages
that correspond to GitHub's "invalid diff context" responses (check the
4xx body). Let transient errors bubble up so the reconciler retries.

---

### F-17. `last_synced_head_sha` exact-match limits status routing

**Where.** `sync_engine.py` status-webhook handlers (the
`sync_github_statuses_for_payload` path).

**What.** To decide which PR a `status` or `check_run` webhook belongs
to, the engine matches the commit SHA against the last known head of
each open PR map. If the PR has been force-pushed or rebased between
status emission and webhook delivery, the SHA won't match, and the
status is dropped on the floor.

**Impact.** A re-run of CI on an old SHA (e.g. a re-queued Actions
workflow after a force-push) produces a `status` webhook with an SHA no
PR currently references. The status is silently ignored.

**Remediation.** Fall back to listing ADO iterations / GitHub commits
to find which PR contained the SHA historically, then sync the status
there.

---

### F-17b. Status exhaustion is permanent

**Where.** `StatusMirror.exhausted_at` (`models.py`),
`PullRequestMap.metadata_json['ado_statuses_exhausted_at']` (set in
`sync_engine._mark_ado_pr_statuses_exhausted`).

**What.** GitHub's 1000-statuses-per-(SHA, context) cap and ADO's
10000-statuses-per-pull-request cap are *terminal* once breached:
neither side exposes a per-status delete API or a per-context / per-PR
cap reset. The mirror tracks the terminal state and skips future POSTs,
but no code path recovers them.

**Impact.** A long-lived PR that crossed either cap (typically via a
chatty third-party check_run like Cursor-Bugbot) will permanently miss
status mirroring. The badges on the active side stop updating; the
inactive side keeps the last-recorded state.

**Mitigation in place.** Startup summaries
(`_log_exhausted_statuses_startup_summary`,
`_log_exhausted_ado_pr_statuses_startup_summary`) print exhausted rows
once per process so operators can see which PRs are stuck. Recovery is
manual: advance the head SHA on the affected PR (any push gives a fresh
GitHub budget) or recreate the PR (for ADO; the per-review cap has no
reset).

---

## 3. Scalability and performance

### F-18. No retries, no rate-limit observation

**Where.** `clients_github.py:55-76`, `clients_azure.py:31-56`.

**What.** Both clients raise `RuntimeError` on any unexpected status.
`X-RateLimit-Remaining` / `Retry-After` headers are ignored. No
exponential backoff, no jitter, no bulkhead.

**Impact.**

- Under GitHub rate-limit pressure (5 000 req/hr per installation), the
  service hits 403s and the webhook handler returns 500. GitHub retries
  the delivery, hits 403 again, and so on — self-amplifying the problem.
- Transient 5xx from either upstream (which happen routinely) are
  treated as hard failures.

**Remediation.** Wrap both clients in a retry decorator with
`tenacity` or similar:

- exponential backoff on 5xx (bounded to ~5 attempts)
- honor `Retry-After` for 429 / 403 with `X-RateLimit-Reset`
- add a short-circuit that skips the tick if remaining tokens < some
  threshold

---

### F-19. `reconcile_refs` is a full per-pair ref sweep on every trigger

**Where.** `sync_engine.py:442-450` (`reconcile_all`) and every webhook
of type `push` / `create` / `delete` / `git.push`.

**What.** A single ref-update webhook triggers `reconcile_refs` for the
entire repo pair — every branch, every tag, even though the event was
for one ref. For a repo with hundreds of branches, a single tag push
triggers hundreds of `git fetch`/`ls-remote` operations plus per-ref
ancestry checks.

**Impact.** High CPU / Git process churn per webhook. For a busy repo
pair, the reconciler and the webhook path can keep the Git mirror
saturated.

**Remediation.** Add a `_reconcile_single_ref` entrypoint for webhook
payloads that carry a specific ref. Keep `reconcile_refs` for the
periodic sweep.

---

### F-20. ADO comment webhook triggers full PR re-sync

**Where.** `sync_engine.py:415-437` (`handle_ado` for
`ms.vss-code.git-pullrequest-comment-event`).

**What.** Any comment change in ADO — a new comment on any thread, an
edit, a reaction-like state change — causes the service to refetch the
*entire* PR and call `sync_ado_pr_to_github`, which in turn re-lists all
threads, all statuses, all iterations.

**Impact.** A single typo-fix comment re-drives hundreds of API calls
on long PRs. Combined with F-18 (no rate limit awareness), this is the
most likely cause of per-installation rate-limit exhaustion.

**Remediation.** Route comment events to
`sync_github_issue_comment_to_ado` / `sync_ado_threads_to_github` only,
scoped to the thread and comment ids in the payload. Treat the full
re-sync as a fallback.

---

### F-21. Paginated list endpoints have no hard cap

**Where.** `clients_github.py:123-148, 187-204, 226-303`;
`clients_azure.py:67-93, 146-181, 297-329`.

**What.** All `list_*` endpoints paginate in a `while True` loop and
break on a short page. There is no max-page limit. A PR with 10 000
review comments will produce 100 round-trips *per sync* of that PR.

**Impact.** Worst-case latency of a single reconcile tick scales with
comment history, not current state.

**Remediation.** Bound pagination with a configurable max (e.g. 20
pages = 2 000 items) and use the most-recent-first sort where the API
supports it (most of these endpoints do). Track the newest seen id in
the relevant `*Map` table and only walk back to it.

---

### F-22. Reconciler defaults to 120 s — aggressive for non-trivial pair counts

**Where.** `config.py:24` (`reconcile_interval_seconds: int = 120`).

**What.** Every 120 s, the reconciler sweeps every enabled pair. For
10 active pairs with busy PR histories, a single tick easily consumes
hundreds to low thousands of API calls. At 30 ticks per hour, this
approaches 5 000 req/hr (the GitHub installation rate limit).

**Impact.** Large deployments will rate-limit themselves purely via the
reconciler, with no webhook pressure at all.

**Remediation.** Document 600-900 s as a saner default for multi-pair
installs; or make the default dynamic based on pair count.

---

### F-23. `Delivery` and `EchoOperation` tables grow unbounded / bounded-by-TTL

**Where.** `models.py` (`Delivery`), `sync_engine.py:98-99`
(`prune_echoes`).

**What.**

- `Delivery` rows are inserted on every webhook and never deleted.
- `EchoOperation` rows are pruned on every `consume_echo` /
  `reconcile_all` tick, but only those past `expires_at`. There is no
  secondary index on `expires_at`, so pruning degrades linearly.

**Impact.** On a busy installation, the `Delivery` table grows
monotonically — hundreds of thousands of rows over time. The unique
constraint on `(source, delivery_id)` is a B-tree and will fit, but disk
pressure and vacuum time grow.

**Remediation.** Add a background task that deletes `Delivery` rows
older than N days. Add a `DESC` index on `EchoOperation.expires_at` for
faster pruning.

---

## 4. Operational and observability

### F-24. No metrics, no tracing, no structured logs

**Where.** Everywhere. `main.py:17-21` configures a single root logger
with a simple format.

**What.** Logs are strings; there are no counters, histograms, traces,
or structured fields. The only signals from the reconciler are
log-line-based (see `08-reconciler.md` §7).

**Impact.** Operators cannot answer questions like "how many deliveries
failed in the last hour" without string-matching log lines. Detecting
regressions after a deploy is eyeballed from log volume.

**Remediation.** Add OpenTelemetry instrumentation: counters for
deliveries / failures / rate-limit hits per source, histograms for
handler latency, traces that link webhook → engine method → upstream
call. The README lists this as a hardening follow-up.

---

### F-25. Test suite is minimal (settings-only)

**Where.** `tests/` directory.

**What.** A small `unittest`-based regression suite was added to pin
`Settings.protected_branch_patterns` env parsing
(`tests/test_settings_protected_branches.py`). It covers exactly:

- CSV with globs (`main,release/*,hotfix/*`) parses correctly.
- Whitespace and empty entries are stripped.
- A bare value with no comma still parses.
- Missing `PROTECTED_BRANCH_PATTERNS` falls back to the documented defaults.
- `cli.build_parser()` joins the parsed list back into the CSV default
  for `--protected-branches` (this was the call site that originally
  crashed at import time).

Everything *else* — sync engine, marker/echo handling, reconciler
convergence, REST clients, webhook flows — has **no automated coverage**.

**Impact.** Any refactor of `sync_engine.py` (78 KB, the service's
coordinator) is high-risk. Silent regressions in echo/marker handling
can cause loop storms that are visible only after the fact. The
existing tests catch one specific, narrow regression mode and **must
not be confused with broad coverage**.

**Remediation.** Build outward from the existing `tests/` package:

- contract-level tests with `responses` / `pytest-httpx` for the REST
  clients;
- integration tests against a temp SQLite DB that exercise marker
  round-tripping, echo consumption, and reconciler convergence;
- a golden-path end-to-end test that posts a fake webhook and asserts
  the expected outbound calls;
- a CI lint check that asserts every outbound-writing method goes
  through `markers.append_marker` (cross-references F-34).

---

### F-26. No database migrations

**Where.** `sync_engine.init_db()` (invoked from `cli.py init-db` and
from `lifespan`, `main.py:52`).

**What.** `init_db` calls `Base.metadata.create_all(ENGINE)` which is
idempotent for *new* tables and columns but does **not** migrate
existing schemas. Altering a column, adding an index, or dropping a
field is unsupported.

**Impact.** A schema change shipped to production requires manual DDL
on the operator's part. Getting this wrong silently breaks the service
after a deploy.

**Remediation.** Add Alembic: `alembic init`, auto-generate a baseline
from the current `models.py`, and switch `lifespan` to `alembic upgrade
head` instead of `create_all`.

---

### F-27. No HA / leader election

**Where.** `main.py:47-58` — worker is unconditionally started per
process.

**What.** If the service is deployed as >1 replica (common for FastAPI
behind a load balancer), every replica starts its own reconciler. They
all sweep every pair, compete on DB writes, compete on git mirror
directories (same `MIRROR_ROOT`), and compete on rate-limit budget.

**Impact.**

- N× the API pressure.
- Races on the bare mirror directory (git has per-ref lock files, so
  crashes rather than corruption, but still).
- Duplicate transcript comments / echo collisions become more frequent.

**Remediation.** Options:

1. Document "run at replicas=1 with autoscaling disabled" as the
   supported topology (simplest, matches reference implementation).
2. Add leader election via an `advisory_lock` in Postgres so only one
   replica runs the reconciler. Webhooks still work on all replicas.
3. Partition repo pairs by hash across replicas.

---

### F-28. Git mirror directory is process-local and not cleaned up

**Where.** `gitmirror.GitMirrorManager` — mirrors live under
`MIRROR_ROOT`.

**What.** The directory is not garbage-collected. Disabling a
`RepoPair` does not remove its mirror. Changing `MIRROR_ROOT` orphans
the old tree.

**Impact.** Disk grows monotonically.

**Remediation.** Add a CLI subcommand (`cleanup-mirrors`) that lists
mirrors with no corresponding enabled `RepoPair` and deletes them. Run
it periodically or manually.

---

### F-37. Settings load at module import — failures bypass the structured logger

**Where.** `main.py:14` (`settings = get_settings()`),
`database.py:24` (`ENGINE = make_engine()` calls `get_settings()`),
`webhooks.py:17` (`engine = SyncEngine(get_settings())`). All three
run during module import, before `main.py:17-21`'s `logging.basicConfig`
takes effect.

**What.** Any `Settings()` constructor failure — most commonly
`pydantic_settings.exceptions.SettingsError` for a malformed env value,
but also import errors in `pydantic-settings` itself, missing required
env vars if any are added later, or filesystem errors thrown by
`Settings.ensure_directories()` — happens before logging is configured.
The failure surfaces as a **bare Python traceback on stderr**, not as a
structured log line, and the process exits non-zero before binding to
port 8000.

**Real example.** The CSV-vs-JSON foot-gun for
`PROTECTED_BRANCH_PATTERNS` (now mitigated by `NoDecode`, see
[09-deployment-and-operations.md §1.6.1](09-deployment-and-operations.md#161-env-type-contract))
historically produced this signature:

```
Traceback (most recent call last):
  File "/app/src/ado_gh_sync/main.py", line 11, in <module>
    from .sync_engine import SyncEngine
  File "/app/src/ado_gh_sync/sync_engine.py", line 14, in <module>
    from .database import Base, ENGINE, session_scope
  File "/app/src/ado_gh_sync/database.py", line 24, in <module>
    ENGINE = make_engine()
  ...
pydantic_settings.exceptions.SettingsError: error parsing value for
field "protected_branch_patterns" from source "EnvSettingsSource"
```

**Impact.**

- Operators with structured-log-only ingestion (Loki, Datadog with JSON
  parsing, etc.) see *no* log line for the failure; container exit is
  the only signal. Health-check ingress flaps until a human inspects
  raw stderr.
- The `ReconcileWorker` never starts, so background drift accumulates
  the entire time the container is in crash-loop.
- Webhook deliveries from GitHub / ADO 502 throughout, growing the
  delivery retry backlog.
- `cli.py` is also affected: any `python -m ado_gh_sync …` invocation
  fails with the same traceback, blocking the operator's only
  recovery channel that doesn't require editing files.

**Remediation.** Two complementary changes:

1. **Lazy-load the heavy globals.** Move the module-level
   `get_settings()` / `make_engine()` / `SyncEngine(...)` calls into
   the FastAPI `lifespan` handler so they run *after* logging is
   configured. The result is a structured `ERROR` log line plus a
   clean exit, and unit tests can import `main` / `database` /
   `webhooks` without spinning up the engine.
2. **Validate aggressively at startup.** Add a small `validate_*`
   step inside `lifespan` that calls `get_settings()` once, asserts
   the invariants documented in
   [09-deployment-and-operations.md §1](09-deployment-and-operations.md#1-configuration-surface)
   (e.g. F-02 — refuse to start if ADO webhook creds are blank), and
   logs the resolved configuration shape (with secrets redacted) at
   `INFO`.

Cross-references: F-04 (duplicate `SyncEngine` instances at import
time is the same architectural smell), F-24 (no structured logs makes
the silence here much worse).

---

## 5. Architectural / design

### F-29. Threads created on GitHub are not reconciler-recoverable

**Where.** `08-reconciler.md` §3.2 documents this; code is in
`sync_engine.py` — `sync_github_pr_to_ado` does not call a
`sync_github_threads_to_ado` helper (no such method exists).

**What.** The reconciler calls `sync_ado_pr_to_github` (which mirrors
threads ADO→GH via `sync_ado_threads_to_github`) and
`sync_github_pr_to_ado` (which does *not* mirror GH threads → ADO).
The assumption is that GH threads reach ADO only via the webhook path.

**Impact.** A GitHub review comment created while the service was down,
or whose webhook was dropped, **will never be picked up by the
reconciler**. The safety-net claim that "the reconciler converges
state" is asymmetric.

**Remediation.** Add `sync_github_threads_to_ado` — list GitHub review
comments + issue comments, for each one not present in `CommentMap`,
mirror to ADO. This is non-trivial because ADO's iteration-based diff
context must be resolved at reconcile time too.

---

### F-30. ADO is declared authoritative; the code enforces this asymmetrically

**Where.** [`docs/MAINTAINERS.md`](MAINTAINERS.md) says *"bi-directional
sync service with Azure DevOps as the authoritative system."* Protected-ref behavior
(`sync_engine.py:540-542`) force-pushes ADO → GH on divergence. But
many other paths treat GH as a first-class source (PR creation,
comments, review votes mirrored both ways).

**What.** "Authoritative" is defined only for *refs on protected
branches*. For every other resource — PRs, comments, reviews,
statuses — both sides are live and the last-writer-wins, guarded by
echo/marker.

**Impact.** The architectural principle ("ADO is the source of truth")
is narrower than it sounds. A new engineer reading the claim might
expect, e.g., that closing a PR in GitHub without closing it in ADO is
undone by the reconciler. It isn't, by default — only with per-pair
`allow_github_close_to_ado`.

**Remediation.** Document the *scope* of ADO authority in
`01-architecture.md` (done) and link from README. Consider renaming the
pair flags to make the asymmetry explicit (`gh_can_close_ado` →
`allow_github_close_propagation_to_ado`).

---

### F-31. Transcript comments are a one-way bridge with a fragile grammar

**Where.** `markers.parse_ado_thread_command` and the transcript
rendering in `sync_engine.py`.

**What.** GitHub has no equivalent of ADO "general" threads (threads
not anchored to a file/line). The service mirrors each ADO general
thread as a single bot-maintained issue comment and expects GitHub
users to reply via slash commands (`/ado-thread-reply <id>`,
`/ado-thread-resolve <id>`, `/ado-thread-reopen <id>`).

**Impact.** Practical problems:

1. **Discoverability.** Users don't know the grammar exists until told.
2. **Typos.** `/ado-thread-reply 42 hi` works; `/ado-thread-reply #42 hi`
   doesn't. No friendly error path.
3. **No rich replies.** Reactions, edits, and quoted-reply semantics
   are not mirrored.
4. **Race with transcript updates.** If ADO updates the thread between
   the user reading the transcript comment and issuing a slash command,
   the command resolves the wrong thread-state snapshot.

**Remediation.** Document the grammar prominently in the repo README.
Optionally: have the bot reply to malformed slash commands with a
friendly message. Long-term: use GitHub Discussions or PR-conversation
threads as the mirror target rather than a single issue comment.

---

### F-32. Fallback file-thread → issue comment hides metadata

**Where.** `markers.render_file_thread_fallback_comment`, invoked from
`sync_engine.py` when the review-comment path fails (see F-16).

**What.** When the diff context is stale, file-anchored ADO threads are
mirrored as GitHub *issue* comments (top-level PR comments) rather than
review comments. The comment body includes file + line number text, but
GitHub does not render it as a diff link.

**Impact.** Reviewers reading the PR on GitHub see "a comment about
`src/foo.py:42`" as plain text, not a clickable link to the diff. The
association is lost on re-base.

**Remediation.** Enrich the fallback body with a permalink to the file
+ line in the GitHub repo at the current head SHA. Requires resolving
the SHA at fallback time, but is purely additive.

---

### F-33. Echo table is eventually-consistent, not strongly consistent

**Where.** `sync_engine.record_echo` → DB commit; the subsequent
webhook → `consume_echo` lookup.

**What.** `record_echo` writes in the *current session* and depends on
the outer `session_scope` to commit. If the engine records an echo,
then does some more work, then raises — the echo row is rolled back
with everything else. The outbound write to the other system, however,
is *not* rolled back (the REST call has already succeeded).

**Impact.** On a mid-transaction failure after a successful outbound
write, the echo row is discarded. The eventual bounce-back webhook is
processed normally and the state round-trips unless the marker catches
it. For status/thread-status resources without markers (see F-11), this
causes a genuine echo loop.

**Remediation.** Commit the echo row *immediately* after the outbound
write, in its own transaction. This is a minor refactor: wrap each
`record_echo` in `session.commit()` after a successful outbound call.
Trade-off: a rollback of the rest of the transaction now leaves a
"ghost" echo that the bounce-back will consume, which is usually fine
(the next webhook is discarded) but could mask a legitimate user edit
if the bounce-back arrives in the same category+key within 600 s.

---

### F-34. `markers.py` is the only firewall against loops — no defense in depth

**Where.** `markers.py`; every `render_*` call site.

**What.** The *only* thing preventing an infinite mirror loop for
bodied resources (PR titles, comments, reviews) is the HTML marker the
service embeds in its own writes. If:

- a user strips the marker (possible: it's valid HTML comment syntax
  and rendered invisibly; a user could copy/paste the body without the
  comment),
- a GitHub / ADO client rewrites the body (some IDE plugins normalize
  comments and may elide comment nodes in diffs),
- a new resource type is introduced and the developer forgets to
  `append_marker`,

then the resource round-trips without a stop.

**Impact.** In the best case a single bounce-back. In the worst case,
a sustained two-system loop until rate limits kick in (F-18).

**Remediation.**

1. **CI guard.** Add a linter rule in the test suite (once one exists,
   F-25) that asserts every outbound-writing method calls
   `append_marker` (or an explicit exemption list).
2. **Hash fingerprint.** Keep a short-TTL hash of every outbound body
   and short-circuit inbound webhooks whose body matches. This is a
   defense-in-depth layer that does not depend on user-visible markup.
3. **Rate-limit circuit breaker.** If the service detects >N round-trips
   in <M seconds for the same resource id, open the circuit and page.

---

### F-35. `allow_*` flags compose in ways that are easy to get wrong

**Where.** `models.RepoPair` — `allow_github_feature_branch_pushes`,
`allow_github_pr_creation`, `allow_github_close_to_ado`,
`allow_github_merge_to_ado`.

**What.** The four flags are independent booleans. Not all combinations
are sensible: e.g. `allow_github_pr_creation=True` with
`allow_github_close_to_ado=False` means a user can open a PR on GitHub
that, once mirrored, is impossible to close from GitHub. Closing it on
GitHub leaves the ADO PR open.

**Impact.** Configuration surprises. The CLI does not warn on
nonsensical combinations.

**Remediation.** Either add a validator at `add-repo-pair` time that
warns on known-awkward combinations, or collapse the flags to a single
"GitHub can write N of {ref, PR, close, merge}" enum.

---

### F-36. `SyncEngine` is one god-object; 78 KB of interwoven responsibilities

**Where.** `sync_engine.py`.

**What.** `SyncEngine` handles webhook dispatch, repo-pair lookup, user
mapping, marker/echo management, ref reconciliation, PR lifecycle on
both sides, thread lifecycle on both sides, review comment iteration
mapping, status mapping, and merge-completion handling. Methods call
each other deeply. Unit-testing any one path requires mocking all three
outbound clients + the DB.

**Impact.** Maintenance cost grows superlinearly with feature count.
Reviewers of changes to `sync_engine.py` must reason across the whole
file.

**Remediation.** Progressive extraction. Suggested split:

- `engine/dispatch.py` — `handle_github`, `handle_ado`, event routing
- `engine/prs.py` — PR lifecycle (both directions)
- `engine/threads.py` — thread / comment lifecycle (both directions)
- `engine/refs.py` — ref reconciliation
- `engine/statuses.py` — status / check mapping
- `engine/merge.py` — merge completion handling

Each module owns a cohesive slice; `SyncEngine` becomes the facade that
wires them together.

---

## Summary matrix

| # | Class | Severity | Ease of fix |
|---|---|---|---|
| F-01 | Security | Low–Med | Trivial (one-line) |
| F-02 | Security | **High** | Trivial (startup check) |
| F-03 | Security | Med | Small (logging refactor) |
| F-04 | Security/Perf | Med | Small (DI refactor) |
| F-05 | Security | Med | Medium (MSAL integration) |
| F-06 | Operational | Low | Out-of-scope |
| F-07 | Correctness | Med | Small (per-pair lock) |
| F-08 | Correctness | Med (SQLite only) | Trivial (event hook) |
| F-09 | Correctness | Low (doc-only today) | N/A |
| F-10 | Correctness | Med | Trivial (scope query) |
| F-11 | Correctness | Low | Medium (fingerprinting) |
| F-12 | Correctness | Low | Trivial (decide intent, prune branch) |
| F-13 | Correctness | Low | Small (rename + loosen) |
| F-14 | Correctness | Low | Trivial |
| F-15 | Functionality | Med | Medium–Large |
| F-16 | Correctness | Low–Med | Small (narrow catch) |
| F-17 | Correctness | Low | Medium (history search) |
| F-18 | Scalability | **High** | Medium (retry layer) |
| F-19 | Performance | Med | Small (single-ref fast-path) |
| F-20 | Performance | Med | Medium (scoped dispatch) |
| F-21 | Performance | Low–Med | Small (bounded pagination) |
| F-22 | Performance | Low (config) | Trivial |
| F-23 | Operational | Low | Small (prune task) |
| F-24 | Observability | Med | Medium (OTel wiring) |
| F-25 | Correctness | **High** (only settings parsing covered) | Large (broaden coverage) |
| F-26 | Operational | Med | Small (adopt Alembic) |
| F-27 | Scalability | Med | Medium (advisory lock) |
| F-28 | Operational | Low | Small (CLI subcommand) |
| F-29 | Correctness | **High** | Medium (new sync path) |
| F-30 | Architecture | Doc-only | N/A (clarify docs) |
| F-31 | UX | Med | Medium–Large |
| F-32 | UX | Low | Small (enrich body) |
| F-33 | Correctness | Low–Med | Small (commit-per-write) |
| F-34 | Correctness | Med | Medium (defense in depth) |
| F-35 | UX | Low | Small (validator) |
| F-36 | Architecture | Low (tech debt) | Large (progressive split) |
| F-37 | Operational | Med | Small (move to `lifespan`) |

**Highest-leverage quick wins** (Trivial/Small fix, Med+ severity):

- F-02 — fail closed on unset ADO webhook creds
- F-08 — enable SQLite FKs
- F-10 — scope echo lookups by `repo_pair_id`
- F-01 — constant-time ADO basic-auth comparison
- F-07 — per-pair lock between webhook + reconciler
- F-22 — raise reconciler interval default
- F-37 — move settings load into `lifespan` so failures hit the structured log

**Non-negotiable for production**:

- F-18 (retries / rate-limit awareness)
- F-25 (broaden the test suite beyond settings parsing)
- F-27 (HA plan, even if it's "run a single replica")
- F-29 (close the reconciler asymmetry for GH-originated threads)

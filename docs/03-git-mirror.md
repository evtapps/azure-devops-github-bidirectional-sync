# 03 — Git Mirror and Ref Synchronization

This document is the ground truth for **how branches, tags, and SHAs move
between ADO and GitHub**. All logic lives in two places:

- `src/ado_gh_sync/gitmirror.py` — the `GitMirrorManager` class, which is
  the only place that shells out to `git`.
- `src/ado_gh_sync/sync_engine.py` — the `reconcile_refs` and
  `_reconcile_single_ref` methods, which hold the *decision* logic.

This doc explains both.

## 1. Why a local bare mirror?

Every repo pair gets a **bare Git repository on disk** under
`MIRROR_ROOT` (`/data/mirrors` in Docker, configurable via
`MIRROR_ROOT`). The slug is `{gh_owner}__{gh_repo}__{ado_repository_id}.git`
(`gitmirror.py:24-26`).

```mermaid
flowchart LR
    subgraph Disk["$MIRROR_ROOT"]
        MR["slug.git<br/>(bare)"]
        subgraph Remotes["Remote tracking namespaces"]
            ADOrefs["refs/remotes/ado/heads/*<br/>refs/remotes/ado/tags/*"]
            GHrefs["refs/remotes/gh/heads/*<br/>refs/remotes/gh/tags/*"]
        end
        MR --- ADOrefs
        MR --- GHrefs
    end
    subgraph Upstreams["Upstream Git remotes"]
        ADO[ADO Git repo]
        GH[GitHub Git repo]
    end
    ADO -.fetch.-> ADOrefs
    GHrefs -.push.-> GH
    GH -.fetch.-> GHrefs
    ADOrefs -.push.-> ADO
```

Two pragmatic reasons to run a local mirror instead of calling Git APIs:

1. **Native ancestry checks.** The critical decision "is A an ancestor of
   B?" is done with `git merge-base --is-ancestor` on the local repo
   (`gitmirror.py:144-150`). This is the only way to reliably tell
   fast-forward from divergence without re-implementing Git history walking.
2. **One consistent transport.** Both ADO and GitHub speak standard Git
   over HTTPS; the mirror uses `git fetch` and `git push` with
   token-authenticated URLs. No special API shape is required for ref
   movement.

**Invariant.** The bare mirror is *never* the source of truth; it is a
scratch cache. If deleted, it is rebuilt on the next fetch.

## 2. Repository layout per pair

```
$MIRROR_ROOT/{gh_owner}__{gh_repo}__{ado_repository_id}.git/
├── HEAD
├── config
├── objects/
├── refs/
│   ├── heads/                       # unused (bare mirror has no local checkout)
│   ├── tags/                        # unused
│   └── remotes/
│       ├── ado/
│       │   ├── heads/<branch>       # ← refs/heads/<branch> on ADO
│       │   └── tags/<tag>           # ← refs/tags/<tag>    on ADO
│       └── gh/
│           ├── heads/<branch>       # ← refs/heads/<branch> on GitHub
│           └── tags/<tag>           # ← refs/tags/<tag>    on GitHub
```

- Created lazily by `GitMirrorManager.ensure_repo` which runs
  `git init --bare` (`gitmirror.py:28-33`).
- `list_tracking_refs` (`gitmirror.py:121-137`) enumerates one side's refs,
  keyed back to their canonical name (`refs/heads/<branch>`,
  `refs/tags/<tag>`).

## 3. Authentication

```mermaid
flowchart TB
    subgraph GH["GitHub auth (per fetch/push)"]
        AppID[App ID + RSA private key]
        JWT[JWT — 9 min TTL]
        InstToken[Installation token — ~1 hr TTL]
        URL[x-access-token:token@github.com/…]
        AppID --> JWT
        JWT --> InstToken
        InstToken --> URL
    end

    subgraph ADO["Azure DevOps auth (per fetch/push)"]
        Bearer[AZDO_BEARER_TOKEN?]
        PAT[AZDO_PAT?]
        Header["http.extraheader via GIT_CONFIG_COUNT/KEY/VALUE"]
        Bearer --> Header
        PAT --> Header
    end
```

**GitHub** (`gitmirror.py:35-39`). The installation token is embedded in
the HTTPS URL as `x-access-token:<token>@…`. The token is obtained and
cached by `GitHubClient.get_installation_token`
(`clients_github.py:97-118`), TTL-aware with a 60-second safety margin.

**Azure DevOps** (`gitmirror.py:46-59`). The token is injected as an
`AUTHORIZATION` header via `GIT_CONFIG_COUNT=1`,
`GIT_CONFIG_KEY_0=http.extraheader`,
`GIT_CONFIG_VALUE_0=AUTHORIZATION: bearer <token>` (or Basic for a PAT).
This avoids putting the token in the URL.

**Gotcha.** Bearer wins if both are configured — the check is a plain
`if self.settings.azdo_bearer_token` first.

**Gotcha.** Token lifetime is not enforced at the Git command level. A
fetch or push near the installation-token expiry will succeed if the token
is still within the 60-second safety margin — but the service does not
refresh mid-operation. Very long fetches with a near-expiry token could
race.

## 4. `fetch_all` — the core pull step

```mermaid
sequenceDiagram
    participant SE as SyncEngine
    participant GM as GitMirrorManager
    participant GH as GitHub over HTTPS
    participant AD as Azure DevOps over HTTPS

    SE->>GM: fetch_all(pair, gh_token)
    GM->>GM: ensure_repo(pair)
    GM->>GH: git fetch --prune gh_url +refs/heads/*:refs/remotes/gh/heads/*<br/>+refs/tags/*:refs/remotes/gh/tags/*
    GM->>AD: git fetch --prune ado_url +refs/heads/*:refs/remotes/ado/heads/*<br/>+refs/tags/*:refs/remotes/ado/tags/*
    GM-->>SE: done
```

- `--prune` removes remote-tracking refs that are gone upstream. This is
  what lets a ref-delete on one side be detected as "remote has null SHA."
- The refspecs use `+` (force) so the local tracking refs mirror upstream
  exactly, even after a force-push upstream.

## 5. Decision table: `_reconcile_single_ref`

This is the heart of the ref-sync policy. File reference:
`sync_engine.py:495-563`.

Inputs:
- `ref_name` (`refs/heads/<b>` or `refs/tags/<t>`)
- `ado_sha` (possibly None if absent on ADO)
- `gh_sha` (possibly None if absent on GitHub)
- `protected` — `is_branch_ref(ref_name) and is_protected_ref(ref_name, patterns)`
- `allow_gh_pushes` — `pair.allow_github_feature_branch_pushes and not protected`

Decision tree:

```mermaid
flowchart TD
    Start([ado_sha, gh_sha]) -->|equal| Store1[[record RefState: in-sync]]
    Start -->|ado_sha None, gh_sha present| D1{protected?}
    D1 -->|yes| DelGH[delete ref on GitHub]
    D1 -->|no| DelGH
    DelGH --> Store2[[RefState: both None]]

    Start -->|gh_sha None, ado_sha present| D2{protected OR NOT allow_gh_pushes?}
    D2 -->|yes| PushADO[push ADO→GitHub]
    D2 -->|no| DelADO[delete ref on ADO]
    PushADO --> Store3[[RefState: ado_sha on both]]
    DelADO --> Store4[[RefState: both None]]

    Start -->|both present and different| D3{protected?}
    D3 -->|yes, gh is ancestor of ado| FF1[push ADO→GitHub]
    D3 -->|yes, diverged| FFF[force-push ADO→GitHub]
    FF1 --> Store5[[RefState: synced]]
    FFF --> Store6[[RefState: synced<br/>last_error = 'Forced GitHub back...']]

    D3 -->|no, gh is ancestor of ado| FF2[push ADO→GitHub FF]
    FF2 --> Store7[[RefState: synced]]
    D3 -->|no, ado is ancestor of gh and allow_gh_pushes| FF3[push GitHub→ADO FF]
    FF3 --> Store8[[RefState: synced]]
    D3 -->|no, diverged or gh ahead but pushes not allowed| Diverge[[RefState: divergence_detected=True<br/>NOT rewritten]]
```

### 5.1 Edge behaviors worth calling out explicitly

**Protected ref delete on ADO.** Current code deletes the ref on GitHub in
both branches of the `if protected` check (`sync_engine.py:513-521`). The
`if protected` branch therefore has no functional effect. This is
functionally correct (we mirror the delete) but the structure is a
tautology — see [10-flaws-and-risks.md](10-flaws-and-risks.md).

**Non-protected ref deleted on GitHub, feature-branch pushes enabled.**
The reconciler **deletes the ref on ADO** (`sync_engine.py:530`). This is
a deliberate two-way sync choice, but combined with the force-wins logic
of protected branches above it is worth being explicit: **the only way a
branch gets deleted on ADO through this service is by deleting it on
GitHub with feature-branch pushes enabled**.

**Tag divergence.** Tags are branches of the decision tree, but because
`is_branch_ref` gates the `protected` check
(`sync_engine.py:505`), tags are *never* treated as protected — tag
rewrites behave like unprotected refs. A moved tag on one side and a
different SHA on the other will end up flagged as divergence and not
rewritten. There is no "tag-protection" knob.

**Divergence on non-protected branch.** The service writes
`divergence_detected=True` and `last_error` to `RefState` but does nothing
else. The state is the "human, look at this" signal; see the README
runbook for resolution.

## 6. `push_ref` and `delete_ref`

Both live in `gitmirror.py:152-197`.

- Push: `git --git-dir <path> push [--force] <url>
  refs/remotes/<source>/…:refs/heads/<branch>` — pushes the *tracking ref*
  to the upstream canonical name.
- Delete: `git push <url> :refs/heads/<branch>`.

Because a push uses the local tracking ref as the source, the local mirror
must be up to date before pushing. Every call path into `push_ref` is
preceded by `fetch_all` (see `reconcile_refs` →
`fetch_all` before the per-ref loop in `sync_engine.py:471-474`), but
**any directly-invoked push must `fetch_all` first or risk pushing a stale
SHA**.

## 7. Interaction with PR sync

`sync_ado_pr_to_github` calls `reconcile_refs` as a first step
(`sync_engine.py:575`), as does `sync_github_pr_to_ado`
(`sync_engine.py:936`). This makes the PR-side logic robust against the
mirror being behind: if an ADO PR references a branch we haven't fetched
yet, the fetch happens before we try to open or update a GitHub PR.

**Gotcha.** `reconcile_refs` iterates **all** refs on the pair, not just
the two involved in the PR. For a repo with many branches this is an
expensive step on every PR webhook. See
[10-flaws-and-risks.md](10-flaws-and-risks.md).

## 8. Ref protection semantics (`utils.is_protected_ref`)

`utils.py:74-87`:

- Patterns without `refs/` prefix are matched with `fnmatch` against the
  **short** ref name (e.g., `main`, `release/*`).
- Patterns starting with `refs/` are matched against the canonical full
  ref.
- Matching is case-sensitive (`fnmatch.fnmatch`, not `fnmatchcase`-
  independent).

This means `RELEASE/1.0` does *not* match the default pattern
`release/*`. Operators relying on case-insensitive branch conventions
should override the pattern explicitly.

## 9. Diagnostic tips

Because the mirror is a regular Git repo, you can diagnose issues with
plain Git:

```bash
cd $MIRROR_ROOT/<slug>.git

# See all tracked SHAs on both sides
git for-each-ref refs/remotes/ado/
git for-each-ref refs/remotes/gh/

# Reproduce the ancestry check the service made
git merge-base --is-ancestor <gh-sha> <ado-sha>; echo $?

# See what would be pushed ADO→GitHub for a specific branch
git log refs/remotes/ado/heads/<branch> ^refs/remotes/gh/heads/<branch>
```

This is exactly what the service does programmatically.

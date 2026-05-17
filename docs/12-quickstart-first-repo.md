# 12 — Quickstart: first repo running

Follow this top-to-bottom to get **one** ADO ↔ GitHub repo pair syncing
through the engine, from nothing. Every step lists the exact commands
and manual inputs; no theory. If you need the "why" or the scaling
plan, use [11-devops-rollout-runbook.md](11-devops-rollout-runbook.md)
instead.

Expected wall-clock time: ~45 minutes.

## 0. Gather everything you'll need (do this first)

Fill this table out before you start; you'll paste the values into
prompts and commands throughout.

| # | Value | Example | Where it comes from |
|---|-------|---------|---------------------|
| 1 | Sync service hostname | `sync.example.com` | DNS record pointed at your host, HTTPS/TLS terminated |
| 2 | GitHub org | `my-org` | the GitHub organization that will own the App |
| 3 | GitHub mirror repo name | `my-repo` | existing empty or populated repo under org (2) |
| 4 | ADO organization | `my-ado-org` | from `dev.azure.com/<org>` |
| 5 | ADO project | `my-project` | project name in ADO |
| 6 | ADO repository name | `my-repo` | clone name of the authoritative repo |
| 7 | ADO repository UUID | `11111111-2222-3333-4444-555555555555` | fetched in step 6 |
| 8 | Default branch | `main` | authoritative branch on ADO |
| 9 | Protected branch globs | `main,release/*,hotfix/*` | everything that must stay ADO-authoritative |
| 10 | ADO PAT or bearer token | — | created in step 2 |
| 11 | Mapped reviewer: ADO user UUID + unique-name | `00000000-…`, `alice@example.com` | ADO user settings / `vssps.dev.azure.com/_apis/identities` |
| 12 | Same reviewer's GitHub login | `alice` | GitHub profile |
| 13 | GitHub App ID | integer | created in step 1 |
| 14 | GitHub App private key `.pem` | PEM text | generated in step 1 |
| 15 | GitHub webhook secret | random hex | generated in step 1 |
| 16 | ADO webhook password | random hex | generated below |

Generate the two random secrets now so you have them ready:

```bash
export GITHUB_WEBHOOK_SECRET=$(openssl rand -hex 32)
export AZDO_WEBHOOK_PASSWORD=$(openssl rand -hex 32)
echo "GitHub webhook secret: $GITHUB_WEBHOOK_SECRET"
echo "ADO webhook password:  $AZDO_WEBHOOK_PASSWORD"
```

**Save both values** — you will paste them into GitHub, ADO, and
`.env`.

## 1. Create the GitHub App (≈5 min, once per environment)

GitHub → your org → **Settings → Developer settings → GitHub Apps →
New GitHub App**. Fill these fields verbatim (replacing `<host>` with
value #1):

| Field | Value |
|-------|-------|
| GitHub App name | `ado-github-sync` (or any unique name) |
| Homepage URL | `https://<host>` |
| Webhook → Active | checked |
| Webhook URL | `https://<host>/webhooks/github` |
| Webhook secret | paste the `GITHUB_WEBHOOK_SECRET` you generated |
| Where can this GitHub App be installed? | "Only on this account" |

Repository permissions (everything else = No access):

- Pull requests → **Read & write**
- Contents → **Read & write**
- Issues → **Read & write**
- Metadata → **Read-only**
- Checks → **Read-only**
- Commit statuses → **Read & write**

Subscribe to events (tick all):

- Push, Create, Delete
- Pull request
- Pull request review
- Pull request review comment
- Pull request review thread
- Issue comment
- Status
- Check run

Click **Create GitHub App**, then on the new App page:

1. Note the **App ID** (top of the page) → table value #13.
2. Scroll to **Private keys** → **Generate a private key**. A `.pem`
   file downloads. Save it locally as `github-app.pem` → #14.

## 2. Create ADO credentials (≈3 min, once)

**PAT** (simplest path): in ADO → **User settings → Personal access
tokens → New Token** with scopes:

- Code: **Read & write**
- Pull Request (Threads): **Read & write**

Copy the token value → table value #10.

> Prefer an Entra bearer token from a managed identity or service
> principal if your org has one; set `AZDO_BEARER_TOKEN` instead of
> `AZDO_PAT` in step 4.

## 3. Get the ADO repository UUID (≈1 min)

Using the PAT you just created:

```bash
curl -s -u ":$AZDO_PAT" \
  "https://dev.azure.com/<ado-org>/<ado-project>/_apis/git/repositories?api-version=7.1" \
  | jq '.value[] | {id, name}'
```

Find the object whose `name` matches your repo; its `id` is value #7.

## 4. Write `.env` on your Docker host (≈3 min)

On the host that will run the service:

```bash
git clone <this-repo-url> ado-gh-sync && cd ado-gh-sync
cp .env.example .env
```

Edit `.env` — replace every `<…>` with your table values:

```env
APP_NAME=ado-gh-sync
LOG_LEVEL=INFO

DATABASE_URL=postgresql+psycopg://ado_gh_sync:ado_gh_sync@db:5432/ado_gh_sync
MIRROR_ROOT=/data/mirrors
RECONCILE_INTERVAL_SECONDS=900
# CSV (comma-separated, globs allowed). NOT a JSON array.
PROTECTED_BRANCH_PATTERNS=main,release/*,hotfix/*

GITHUB_APP_ID=<App ID, value #13>
GITHUB_APP_PRIVATE_KEY="<paste contents of github-app.pem, replace real newlines with \n>"
GITHUB_WEBHOOK_SECRET=<value from step 0>
GITHUB_BOT_LOGIN=ado-github-sync[bot]

AZDO_PAT=<PAT from step 2>
AZDO_BEARER_TOKEN=
AZDO_WEBHOOK_USERNAME=ado-hook
AZDO_WEBHOOK_PASSWORD=<value from step 0>
AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME=
AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE=
```

Quick helper for the private key one-line format:

```bash
awk 'NF {sub(/\r/,""); printf "%s\\n",$0}' github-app.pem
```

Paste the output between the double quotes after
`GITHUB_APP_PRIVATE_KEY=`.

**Don't** leave `AZDO_WEBHOOK_USERNAME` or `AZDO_WEBHOOK_PASSWORD`
blank; empty creds accept anonymous callers.

## 5. Start the service (≈2 min)

```bash
docker compose up --build -d
docker compose exec app python -m ado_gh_sync init-db
docker compose logs -f app    # Ctrl-C once you see: Uvicorn running on http://0.0.0.0:8000
```

From any other machine that can reach your host:

```bash
curl -fsS https://<host>/healthz
# -> {"ok":true}
```

If that fails, fix ingress/TLS before continuing. GitHub and ADO
webhooks must hit HTTPS.

## 6. Install the GitHub App on the mirror repo (≈1 min)

GitHub → your org → **Settings → GitHub Apps → your App → Configure**.
Pick **Only select repositories**, tick `<gh-repo>` (#3), click Save.

No IDs to copy here — the service resolves the installation at first
use.

## 7. Register the repo pair (≈1 min)

```bash
docker compose exec app python -m ado_gh_sync add-repo-pair \
  --name first-repo \
  --gh-owner <gh-org> \
  --gh-repo <gh-repo> \
  --ado-organization <ado-org> \
  --ado-project <ado-project> \
  --ado-repository-id <ado-repo-uuid> \
  --ado-repository-name <ado-repo-name> \
  --default-branch refs/heads/main \
  --protected-branches 'main,release/*,hotfix/*' \
  --allow-gh-feature-branch-pushes \
  --allow-gh-pr-creation
# -> Repo pair created with id=1
```

Record the id (`1` in the example) — you need it in the next step.

**Pass any `--allow-gh-*` flag you want ON explicitly.** Omitting a
flag writes `False` regardless of what `.env` says
([src/ado_gh_sync/cli.py](../src/ado_gh_sync/cli.py) lines 30-33).

Confirm the row is there:

```bash
docker compose exec app python -m ado_gh_sync list-repo-pairs
```

## 8. Add at least one user mapping (≈2 min)

Pick yourself for the smoke test (then come back later and bulk-add the
rest of your reviewers):

```bash
docker compose exec app python -m ado_gh_sync add-user-mapping \
  --repo-pair-id 1 \
  --ado-user-id <your-ado-uuid> \
  --ado-unique-name <your-ado-email> \
  --ado-display-name "<Your Name>" \
  --gh-login <your-gh-login> \
  --gh-display-name "<Your Name>"
```

Unmapped reviewers are silently dropped on both sides, so this is the
only piece needed for the reviewer-vote half of the smoke test to
work.

## 9. Create 4 ADO service hooks (≈5 min)

ADO → **Project settings → Service hooks → Create subscription →
Web Hooks**. Do this **four times**, once per row:

| # | Event (Trigger on) | Repository filter | Consumer URL | Basic auth username | Basic auth password |
|---|--------------------|-------------------|--------------|---------------------|---------------------|
| 1 | Code pushed | your repo; branch: (blank) | `https://<host>/webhooks/ado` | `ado-hook` | value from step 0 |
| 2 | Pull request created | your repo | same | same | same |
| 3 | Pull request updated | your repo | same | same | same |
| 4 | Pull request commented on | your repo | same | same | same |

For each subscription:

- On the **Action** step, leave **Resource details to send** =
  *All*, **Messages to send** = *All*, **Detailed messages to send** =
  *All*.
- Click **Test** — a 200 response means auth is correct. A 401 means
  username/password in the hook don't match `.env`.

## 10. Lock down GitHub so ADO stays authoritative (≈3 min)

**First, verify the GitHub default branch matches the ADO default
branch.** When you push to an empty (or near-empty) GitHub repo,
GitHub sometimes auto-sets the default branch to whatever ref it sees
first — which during initial sync may be a feature branch like
`NO-TASK/PIPELINE`, not `main`/`master`. If that happens, the engine
will perpetually fail to delete that feature branch with `! [remote
rejected] <branch> (refusing to delete the current branch)` because
git refuses to delete a remote's `HEAD` branch.

GitHub repo → **Settings → Branches → Default branch** → confirm the
arrow icon points to your real default (e.g. `main` or `master`,
matching value #8 in the table from §0). Switch it if it's wrong.

Then, branch protection / ruleset:

GitHub repo → **Settings → Branches → Add branch protection rule**
(or a Ruleset covering the same patterns). Apply to every pattern
from your `--protected-branches` CSV. Minimum settings per rule:

- Branch name pattern: `main` (then repeat for `release/*`, `hotfix/*`)
- Require a pull request before merging: **on**
- Require status checks: add `ado-review/*` once it appears
- Restrict who can push to matching branches: add the GitHub App
  only
- Allow force pushes: **off** for humans; if GitHub requires you to
  allow it for the App so protected-branch force-reset works,
  restrict to the App only
- Repository settings → **General → Pull Requests**: uncheck *Allow
  merge commits*, *Allow squash merging*, *Allow rebase merging* (or
  restrict to admins)

## 11. Smoke test (≈5 min)

Run these in order; each should pass before moving on.

1. **Ref mirror (ADO → GH)**:
   ```bash
   cd <ado-local-clone>
   git checkout -b feature/sync-smoke && git commit --allow-empty -m smoke && git push origin feature/sync-smoke
   ```
   Within ~30 s (webhook) or one reconcile tick, the branch should
   appear on GitHub.

2. **PR mirror (ADO → GH)**: in ADO, open a PR from
   `feature/sync-smoke` → `main`. A mirrored PR should appear on
   GitHub with the bot marker in the description
   (`<!-- ado-gh-sync … -->`).

3. **Thread mirror (ADO → GH)**: add a general comment thread on the
   ADO PR. A transcript issue comment should appear on the GitHub
   PR.

4. **Reviewer vote (ADO → GH)**: as yourself (the mapped user),
   leave a vote on the ADO PR. A commit status `ado-review/<login>`
   should show up on the GitHub PR's head commit.

5. **Reverse direction (GH → ADO)** *(only if you passed
   `--allow-gh-pr-creation`)*: push a branch directly to GitHub, open
   a PR; a mirrored ADO PR should be created.

6. **Merge**: complete the PR in ADO. The GitHub PR closes with an
   explanatory comment (non-fast-forward strategies) or is inferred
   merged (for `noFastForward`).

Watch the logs while doing this — useful lines:

```bash
docker compose logs -f app | grep -E 'Handling|Ignored|Reconcile|divergence|No repo pair'
```

## 12. First-run troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `curl /healthz` → 502/504 | App not started or ingress misrouted | `docker compose logs app`, fix container, verify ingress targets port 8000 |
| App container exits with `pydantic_settings.exceptions.SettingsError: error parsing value for field "protected_branch_patterns"` | `PROTECTED_BRANCH_PATTERNS` was written as a JSON array (or other non-CSV) | Use CSV: `PROTECTED_BRANCH_PATTERNS=main,release/*,hotfix/*`. Then `docker compose up -d --force-recreate app` |
| `401 Invalid GitHub webhook signature` in logs | `GITHUB_WEBHOOK_SECRET` ≠ what the App has | Reconcile the two values; remember to restart the app after changing `.env` |
| `401 Invalid Azure DevOps webhook credentials` in logs | ADO service hook basic auth ≠ `AZDO_WEBHOOK_USERNAME/PASSWORD` | Edit the 4 ADO subscriptions to match |
| `No repo pair configured for evtapps/<repo>` | `add-repo-pair` not run, or typo in owner/repo | Run `list-repo-pairs`, re-run `add-repo-pair` if needed |
| `GitHub API /repos/.../installation failed: 404` | App not installed on this repo | Step 6 |
| `Azure DevOps Git auth not configured` at startup | Both `AZDO_PAT` and `AZDO_BEARER_TOKEN` empty | Set one, restart |
| Branch pushed to ADO but never appears on GitHub | App lacks Contents write, or branch protection on GH blocks the App | Re-check App perms (step 1), verify App is listed in "Restrict who can push" |
| `Ref reconciliation failed ... ! [remote rejected] <branch> (refusing to delete the current branch)` | GitHub default branch is set to the branch the engine is trying to delete (auto-set to whatever was pushed first to the empty repo) | GitHub repo → Settings → Branches → switch default to the real default (matching value #8, e.g. `main`/`master`). The engine will succeed on the next reconcile tick. |
| Comment appears twice on GitHub | Someone stripped the `<!-- ado-gh-sync --> ` marker, or service was briefly run as 2 replicas | Delete the duplicate; keep replicas = 1 |
| `RefState.divergence_detected = true` on a feature branch | Non-protected ref has diverged; service intentionally does not force-push | Fix in ADO; next reconcile tick clears the flag |
| `403 … rate limit` from GitHub | Reconciler too aggressive (shouldn't happen for 1 repo) | Raise `RECONCILE_INTERVAL_SECONDS` in `.env`, restart |

If a `.env` value changes, **restart the container** — settings are
loaded once at process start.

## 13. You're live

Once the 6 smoke-test steps pass on a real PR:

- Record the `repo_pair_id` alongside the repo in your CMDB / ticket.
- Back up `.env` into your secret store (and remove it from disk).
- Add the repo to the list you'll scale from — follow
  [11-devops-rollout-runbook.md](11-devops-rollout-runbook.md) §2 for
  every subsequent pair, and §3 before you cross ~10 pairs.

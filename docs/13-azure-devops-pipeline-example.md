# 13 — CI/CD Pipeline (Azure DevOps → AKS) — EXAMPLE

> **EXAMPLE / REFERENCE ONLY.** `azure-pipelines.example.yml` is a
> self-contained, fully synthetic pipeline using only Azure DevOps'
> built-in tasks — no external template repository is required.
> Registry names, namespace names, variable group names, and DNS records
> are deployment-specific and remain placeheld with `<your-…>` markers.
> **The supported public CI for this project is GitHub Actions, under
> `.github/workflows/`.** Treat the contents below as a worked example
> of one valid deployment shape; recalibrate every placeholder for your
> own environment before applying any of it.

This document is the operator-facing guide for the example Azure DevOps
pipeline that builds `ado-gh-sync` and deploys it to AKS. It complements
[09-deployment-and-operations.md](09-deployment-and-operations.md)
(which covers runtime config and runbooks) and
[11-devops-rollout-runbook.md](11-devops-rollout-runbook.md) (which covers
one-time GitHub App / ADO Service Hook registration). Read those first if
you are doing the very first bring-up.

`azure-pipelines.example.yml` is a single-file, self-contained pipeline:
it lints, audits, builds, scans, tests, and deploys without referencing
any external template repository. The required ADO building blocks
(`Docker@2`, `KubernetesManifest@1`, `Kubernetes@1`,
`UsePythonVersion@0`, `PublishTestResults@2`,
`PublishCodeCoverageResults@2`) are all first-party tasks shipped with
Azure DevOps. Your own pipeline will look different in detail — the
structure is what to copy.

## 1. Overview

```
main push ──► Build ──► Test ──► Deploy   (production env, with optional approval gate)
PR push   ──► Build ──► Test              (no push to registry, no deploy)
```

Every merge to `main` rolls out. PR validation runs Build (lint + audit
+ image build + Trivy scan, but no push) and the full Test stage so
regressions surface before merge.

### 1.1 Files owned by this repo

| Path | Purpose |
|------|---------|
| `azure-pipelines.example.yml` | Trigger, three stages (Build, Test, Deploy), variable group reference. Fully self-contained — no external templates. |
| `pipeline-templates/run-tests.yml` | Standalone helper template for a PR-only non-blocking unittest run. Not used by the new self-contained pipeline; kept as an alternate test stage forks can wire in if they want a softer fail mode than the matrix in §1's Test stage. |
| `Dockerfile` | Multi-stage build, slim runtime, non-root user. |
| `.dockerignore` | Keeps `.venv`, `.git`, `.env`, docs, tests out of the image. |
| `manifests/deployment.yml` | Single-replica Deployment with `Recreate` strategy, init-db initContainer, `/healthz` probes, PVC mount. Non-secret env vars live inline in the container `env:` blocks (cluster convention — no ConfigMap). |
| `manifests/service.yml` | ClusterIP Service + Traefik HTTP/HTTPS `IngressRoute`. |
| `manifests/pvc.yml` | PVC for `MIRROR_ROOT`. Applied manually once (see §5) — **not** touched by the pipeline. |
| `manifests/secret.example.yml` | Schema/reference for the manually-created Secret — not applied. |

### 1.2 Things *not* owned by this repo (external prerequisites)

| Thing | Where it lives |
|-------|----------------|
| ACR `<your-registry>` + pull secret `<your-pull-secret>` | Pre-existing in the cluster. The pipeline (re)creates the pull secret each deploy via `KubernetesManifest@1 createSecret`. |
| Traefik + `redirect-to-https` middleware in `traefik` ns | Pre-existing. |
| Default cert resolver (TLS) | Pre-existing. |
| DNS record for `<your-ingress-host>` | Operator action. |
| Postgres (Azure Flexible Server) | Operator action. |
| Variable group `<your-variable-group>` | Operator action (see §3). |
| Secret `ado-gh-sync-secrets` | Operator action (see §4). |
| PVC `ado-gh-sync-mirrors` | Operator action — `kubectl apply -f manifests/pvc.yml` once, per target namespace. Pipeline does not manage it. |
| ADO Service Connections to your container registry and AKS cluster | Operator action — Project Settings → Service connections. Names go into the `containerRegistryServiceConnection` and `kubernetesServiceConnection` pipeline variables. |
| ADO Environment `ado-gh-sync-production` | Operator action — Project Settings → Environments. Attach approval / branch-control / business-hours checks here; the pipeline honours whatever is configured. |
| GitHub App | Operator action — follow [11-devops-rollout-runbook.md §1.2](11-devops-rollout-runbook.md). |
| ADO Service Hooks on each source repo | Operator action — same runbook. |

## 2. Single-replica invariant

`ReconcileWorker` (`src/ado_gh_sync/main.py:24-45`) has **no leader
election**. Two replicas running simultaneously cause:

- duplicate transcript comments on GitHub (docs/09 §9.4),
- duplicate GitHub App installation-token minting,
- mirror fetch/push races.

This is enforced in `manifests/deployment.yml` via:

```yaml
spec:
  replicas: 1
  strategy:
    type: Recreate
```

Do **not** raise `replicas`. Do **not** change `strategy.type` to
`RollingUpdate` — that would briefly run two pods during each deploy.
Both require application-level changes (leader election / locking) first;
follow up in [10-flaws-and-risks.md](10-flaws-and-risks.md) before
attempting.

Vertical scaling (larger `requests`/`limits`) is fine and is the
supported way to handle more repo pairs. Adjust via the variable group,
re-run the pipeline.

## 3. Azure DevOps variable group (`<your-variable-group>`)

Create once, in: **Azure DevOps → Pipelines → Library → Variable groups
→ New variable group**. Name it exactly `<your-variable-group>`.

Required keys (consumed directly by the Deploy stage of
`azure-pipelines.example.yml` for manifest placeholder substitution):

| Variable | Example value | Used by |
|----------|---------------|---------|
| `app.name` | `ado-gh-sync` | Deployment/Service/PVC names and selectors |
| `requests.cpu` | `100m` | Pod resource requests |
| `requests.memory` | `256Mi` | Pod resource requests |
| `limits.cpu` | `1000m` | Pod resource limits |
| `limits.memory` | `1Gi` | Pod resource limits |
| `log.level` | `INFO` | Deployment env `LOG_LEVEL` |
| `reconcile.interval` | `120` | Deployment env `RECONCILE_INTERVAL_SECONDS` |
| `github.bot.login` | `ado-github-sync[bot]` | Deployment env `GITHUB_BOT_LOGIN` |
| `ingress.host` | `sync.example.com` | Service IngressRoute `Host()`; Deployment env `PUBLIC_BASE_URL` |

Missing any of these keys causes the manifest substitution step to fail
loudly — the pipeline greps for surviving `[__placeholder__]` braces and
exits non-zero if any remain. `imageRepository` and the image tag are
hardcoded as pipeline-level variables in `azure-pipelines.example.yml`
because they are invariant across environments; raise them into the
variable group if you need per-environment image streams.

Every other non-secret env var (service endpoints, default policy flags,
`PROTECTED_BRANCH_PATTERNS`, `MIRROR_ROOT`, `APP_NAME`) is **hardcoded in
`manifests/deployment.yml`** on both the `init-db` init container and the
main container. There is no ConfigMap: the service runs in one
environment only, so the variable-group indirection exists only for
values that genuinely need to be tuneable (resource sizing, log level,
reconcile cadence, hostname).

**No build-args.** This service does not set any build-time secrets
(no private PyPI feed, no APM agent license keys, no NewRelic install
key) — `requirements.txt` uses only public PyPI. The `Docker@2` task in
the pipeline's Build stage therefore omits any `--build-arg` flags.
Re-introduce them only if a downstream fork adds a build-time
dependency that requires authentication.

## 4. Kubernetes Secret (`ado-gh-sync-secrets`)

The Secret is created **manually** in the target namespace before the
first deploy. The pipeline does not manage it — that matches the
cluster-wide secret management strategy (manually-curated Secret objects;
no CSI / Key Vault sync).

### 4.1 Required keys

See `manifests/secret.example.yml` for the full schema. Every key maps
1:1 to a field on `Settings` (`src/ado_gh_sync/config.py`); Pydantic is
case-insensitive so `DATABASE_URL` matches `database_url` etc.

- `DATABASE_URL` — Azure Flexible Server connection string, **must**
  include `sslmode=require`.
- `AZDO_BEARER_TOKEN` or `AZDO_PAT` — one is required.
- `AZDO_WEBHOOK_USERNAME`, `AZDO_WEBHOOK_PASSWORD` — inbound webhook
  Basic auth.
- `AZDO_WEBHOOK_SHARED_SECRET_HEADER_NAME`,
  `AZDO_WEBHOOK_SHARED_SECRET_HEADER_VALUE` — optional extra header.
  Leave empty to disable.
- `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_WEBHOOK_SECRET`.

### 4.2 Creating / rotating

```bash
# Copy the example, fill in real values, apply.
cp manifests/secret.example.yml /tmp/ado-gh-sync-secrets.yml
# edit /tmp/ado-gh-sync-secrets.yml  (NEVER commit this file)
kubectl apply -f /tmp/ado-gh-sync-secrets.yml
shred -u /tmp/ado-gh-sync-secrets.yml

# Rolling the pod is required for changes to take effect. Pydantic
# settings are @lru_cache'd per-process (config.py:80) so the old values
# are held until the process restarts.
kubectl rollout restart deployment/ado-gh-sync
```

## 5. First deploy checklist

Do these in order. Each step is a blocker for the next.

1. Provision Azure Flexible Server (Postgres 14+). Create the database,
   a dedicated user, and allow the AKS egress CIDR in the firewall.
2. Create the DNS record `sync.example.com` → AKS ingress IP.
3. Create the GitHub App per
   [11-devops-rollout-runbook.md §1.2](11-devops-rollout-runbook.md).
   Webhook URL: `https://sync.example.com/webhooks/github`.
4. Create the variable group `<your-variable-group>` per §3.
5. Create the Kubernetes Secret `ado-gh-sync-secrets` per §4.
6. **Mirror storage** — `manifests/deployment.yml` is **currently
   configured with an `emptyDir` volume for `/data/mirrors`**, not the
   PVC. This is a temporary mode while the cluster's legacy provisioner
   Service Principal is rotated (dynamic disk provisioning fails
   cluster-wide with `AADSTS7000222: client secret … expired`, which
   keeps the PVC stuck in `Pending`).

   Implications:
   - No prerequisite PVC apply is needed for the first deploy.
   - The mirror is fully derived state. On every pod restart, each
     repo pair is re-cloned from GitHub + ADO on the next reconcile
     sweep (cost: seconds-to-minutes per pair, once). The DB on Azure
     Flexible Server holds the source of truth for IDs, mappings,
     RefState, and Delivery/Echo idempotency, so identity and dedup
     survive restarts.
   - The `emptyDir` is bounded to `sizeLimit: 20Gi` and the container
     declares matching `requests/limits.ephemeral-storage: 20Gi` so the
     scheduler picks a node with capacity.

   To restore PVC-backed persistence after the SP is rotated:
   ```bash
   kubectl apply -n <target-namespace> -f manifests/pvc.yml
   kubectl get pvc ado-gh-sync-mirrors -n <target-namespace>
   # STATUS should become Bound within a few seconds.
   ```
   Then in `manifests/deployment.yml`, swap the `emptyDir` volume back
   to `persistentVolumeClaim` (`claimName: [__app.name__]-mirrors`)
   and remove the `ephemeral-storage` resource lines. Re-run the
   pipeline; reconciler refills the volume on first sweep.
7. Merge this repo's initial commit to `main`. The pipeline runs
   Build + Test + Deploy. Watch it in Azure DevOps.
8. Verify the rollout (§7).
9. Register the first repo pair and user mappings (§6).
10. On the ADO source repo, wire the Service Hooks per
    [11-devops-rollout-runbook.md §1.3+](11-devops-rollout-runbook.md).
11. Install the GitHub App on the mirror repo.

## 6. Post-deploy CLI steps

`init-db` runs automatically in the Deployment's initContainer, so the
schema is ready by the time the main container starts. The remaining
setup is operator-driven and must be redone for each repo pair.

### 6.0 Recommended: `scripts/add-repo-pair.sh`

Most pairs follow the convention "ADO repo name = GH repo name under the
`<your-gh-org>` org". For those, prefer the helper script over the raw CLI:

```bash
# One ADO URL is enough; the GH URL is inferred and verified via the API.
scripts/add-repo-pair.sh \
  https://dev.azure.com/example-org/Example%20Project/_git/<repo-name>

# When repo names diverge across systems, pass both URLs explicitly:
scripts/add-repo-pair.sh \
  https://dev.azure.com/example-org/Example%20Project/_git/<ado-repo> \
  https://github.com/<gh-owner>/<gh-repo>

# Preflight only (no DB write):
scripts/add-repo-pair.sh --dry-run https://dev.azure.com/...
```

The script (under `scripts/add-repo-pair.sh`):
- Discovers a Running pod for `app=ado-gh-sync` in
  `$NAMESPACE` (default `<your-namespace>`).
- Calls the ADO REST API from inside the pod, reusing the pod's
  `AZDO_PAT` / `AZDO_BEARER_TOKEN`, so the operator never has to look
  up the repository UUID by hand.
- Mints a GitHub App installation token from inside the pod and
  verifies the App actually has access to the target GH repo before
  any DB write.
- Detects duplicates via `list-repo-pairs` and exits 0 cleanly if the
  pair already exists (idempotent).
- Prompts for confirmation, executes `python -m ado_gh_sync
  add-repo-pair` with the right flags, then re-lists pairs to verify
  the row landed. Skip the prompt with `ASSUME_YES=1`.

Override behaviour via env: `NAMESPACE`, `APP_LABEL`, `GH_OWNER_DEFAULT`,
`ALLOW_GH_FEATURE_BRANCH_PUSHES`, `ALLOW_GH_PR_CREATION`,
`ALLOW_GH_CLOSE_TO_ADO`, `ALLOW_GH_MERGE_TO_ADO`, `PROTECTED_BRANCHES`,
`PAIR_NAME`, `DEFAULT_BRANCH`. Run with `--help` for the full reference.

What the script does **not** do (still operator-side, by design):
ADO Service Hooks creation, GitHub App webhook URL configuration,
user mappings (`add-user-mapping`). The script prints reminders for
each at the end of a successful run.

### 6.1 Manual fallback (raw CLI)

If you need flag combinations the script doesn't cover, or the
convention doesn't fit your case, use the raw CLI:

```bash
# One-time per shell session
POD=$(kubectl get pod -l app=ado-gh-sync -o jsonpath='{.items[0].metadata.name}')

# Verify the DB schema exists and is reachable
kubectl exec -it "$POD" -- python -m ado_gh_sync list-repo-pairs
# → []   (empty list, not an error)

# Register a repo pair (repeat for every mirrored repo)
kubectl exec -it "$POD" -- python -m ado_gh_sync add-repo-pair \
  --name <label> \
  --gh-owner <org> --gh-repo <repo> \
  --ado-organization <org> \
  --ado-project "<ADO project name>" \
  --ado-repository-id <uuid> \
  --ado-repository-name <repo> \
  --default-branch refs/heads/main \
  --protected-branches 'main,master,release/*,hotfix/*' \
  --allow-gh-feature-branch-pushes \
  --allow-gh-pr-creation

# Register user mappings — per reviewer, per pair (pair scope is required)
kubectl exec -it "$POD" -- python -m ado_gh_sync add-user-mapping \
  --repo-pair-id 1 \
  --ado-unique-name alice@example.com \
  --ado-display-name "Alice Doe" \
  --gh-login alice \
  --gh-display-name "Alice Doe"
```

## 7. Verification

```bash
# 7.1 Cluster state
kubectl get deploy,svc,pvc,ingressroute -l app=ado-gh-sync
kubectl describe deploy/ado-gh-sync | grep -E "Replicas|StrategyType"
# → Replicas: 1 …   StrategyType: Recreate

# 7.2 Pod lifecycle (initContainer should reach Completed, then main Ready)
kubectl get pod -l app=ado-gh-sync -w
kubectl logs deploy/ado-gh-sync -c init-db

# 7.3 Healthz — in-cluster
kubectl port-forward deploy/ado-gh-sync 8000:8000 &
curl -s localhost:8000/healthz
# → {"ok":true}

# 7.4 Healthz — via ingress
curl -fsSL https://sync.example.com/healthz
# → {"ok":true}
curl -fsS -o /dev/null -w '%{http_code}\n' http://sync.example.com/healthz
# → 308 (redirect to HTTPS)

# 7.5 CSV settings did not JSON-crash at boot
kubectl logs deploy/ado-gh-sync | head -5
# Expect: `INFO uvicorn Started server process` — NOT a bare "Traceback"
kubectl exec deploy/ado-gh-sync -- env | grep PROTECTED
# → PROTECTED_BRANCH_PATTERNS=main,master,release/*,hotfix/*

# 7.6 Mirror volume is writable by the non-root user (fsGroup working).
#     Same check works for both PVC and emptyDir modes.
kubectl exec deploy/ado-gh-sync -- \
  sh -c 'touch /data/mirrors/.write-test && rm /data/mirrors/.write-test && echo ok'
# → ok

# 7.7 Webhook round-trip (after first add-repo-pair)
# - GitHub: App settings → Recent Deliveries → Redeliver a ping
# - ADO:    Service Hook → Test Connection
kubectl logs deploy/ado-gh-sync | grep -E 'webhook|POST /webhooks' | tail -20
# Expect: 200 responses. 401 means signature / credential mismatch.
```

## 8. Updating config / secrets

| Change | How |
|--------|-----|
| Variable-group-backed env (`LOG_LEVEL`, `RECONCILE_INTERVAL_SECONDS`, `GITHUB_BOT_LOGIN`, `PUBLIC_BASE_URL` via `ingress.host`) | Edit the variable group → re-run pipeline. The placeholder is re-substituted and a fresh Deployment manifest is applied, which triggers a pod restart automatically. |
| Hardcoded env (endpoint URLs, allow/sync flags, `PROTECTED_BRANCH_PATTERNS`, `APP_NAME`, `MIRROR_ROOT`) | Edit `manifests/deployment.yml` directly, commit, merge to `main`. Keep the two `env:` blocks (init container + main container) in sync. `PROTECTED_BRANCH_PATTERNS` **must** remain CSV — a JSON array crashes the container at import. |
| Secret value (PAT rotation, DB password, etc.) | Re-apply the Secret with new values, then `kubectl rollout restart deployment/ado-gh-sync`. Settings are cached per-process (`config.py:80`) — restart is required. |
| Pod resources | Edit the variable group (`requests.*`, `limits.*`); re-run pipeline. |
| Mirror storage size | **emptyDir mode (current):** edit `sizeLimit` on the volume in `manifests/deployment.yml` and the matching `ephemeral-storage` request/limit; merge to `main`. **PVC mode:** `kubectl edit pvc ado-gh-sync-mirrors` (Azure Disk CSI supports online expansion; shrinking is not supported). The PVC is not templated, so also update `manifests/pvc.yml` to keep the tracked manifest in sync. |

## 9. Rollback

```bash
# Revert to the previous image
kubectl rollout undo deployment/ado-gh-sync

# Check history
kubectl rollout history deployment/ado-gh-sync
```

The PVC and Secret survive. DB schema changes that were applied by the
newer image's `init-db` are **not** automatically reverted — review
migrations by hand if the schema moved forward.

## 10. Known non-goals

Explicit list so no one expects these from the pipeline:

- HA / horizontal scaling (architectural block — see §2).
- APM / tracing.
- Database migrations (schema is `create_all`-only — docs/02 §0).
- `/readyz` with deep DB check (current `/healthz` is shallow).
- Secret sync from Key Vault via CSI driver.
- Private PyPI feed integration.

Any of these is a follow-up change that would add build-args, code, or
additional manifests.

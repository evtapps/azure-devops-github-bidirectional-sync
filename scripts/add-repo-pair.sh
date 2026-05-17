#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# scripts/add-repo-pair.sh
#
# One-command registration of an ADO ↔ GitHub mirror pair against a running
# `ado_gh_sync` deployment. Replaces the manual sequence in
# docs/13-azure-devops-pipeline-example.md §6 ("Post-deploy CLI steps").
#
# What it does, end-to-end:
#   1. Parses the ADO URL (URL-encoded project segments OK).
#   2. Resolves or infers the matching GitHub URL.
#   3. Discovers a Running pod in the target namespace.
#   4. Calls the ADO REST API from inside the pod (re-using the pod's PAT)
#      to fetch the repository UUID and default branch — the operator
#      never has to look this up by hand.
#   5. Mints a GitHub App installation token from inside the pod and
#      verifies the App actually has access to the GitHub repo.
#   6. Lists existing pairs and short-circuits if this one is already
#      registered (idempotent).
#   7. Prints a verification summary, prompts for confirmation
#      (skippable via ASSUME_YES=1), then runs
#      `python -m ado_gh_sync add-repo-pair` inside the pod.
#   8. Re-lists pairs to confirm the row landed.
#   9. Prints next-step reminders for the bits that are *not* automatable
#      (ADO Service Hooks, GitHub App webhook URL, user mappings).
#
# USAGE
#   scripts/add-repo-pair.sh <ADO_URL> [GH_URL]
#
# EXAMPLES
#   # Repo names match across ADO and your GitHub org → one URL
#   scripts/add-repo-pair.sh \
#     https://dev.azure.com/example-org/Example%20Project/_git/example-repo
#
#   # Names diverge → supply both URLs
#   scripts/add-repo-pair.sh \
#     https://dev.azure.com/example-org/Example%20Project/_git/legacy-svc \
#     https://github.com/example-org-gh/legacy-svc
#
#   # Non-interactive (CI / scripting)
#   ASSUME_YES=1 scripts/add-repo-pair.sh https://dev.azure.com/...
#
#   # Preflight only (no DB write)
#   scripts/add-repo-pair.sh --dry-run https://dev.azure.com/...
#
# ENVIRONMENT
#   NAMESPACE                       (default: default)
#   APP_LABEL                       (default: app=ado-gh-sync)
#   GH_OWNER_DEFAULT                (default: your-gh-org)
#   PAIR_NAME                       (default: ADO repo's canonical name)
#   ALLOW_GH_FEATURE_BRANCH_PUSHES  (default: 1)
#   ALLOW_GH_PR_CREATION            (default: 1)
#   ALLOW_GH_CLOSE_TO_ADO           (default: 0)
#   ALLOW_GH_MERGE_TO_ADO           (default: 0)
#   PROTECTED_BRANCHES              (default: inherit pod env CSV)
#   DEFAULT_BRANCH                  (default: ADO repo's default; falls back
#                                    to refs/heads/main if ADO has none)
#   ASSUME_YES                      (default: 0)
#   KUBECTL                         (default: kubectl)
#
# EXIT CODES
#   0  pair registered, OR pair already existed (idempotent success)
#   1  bad CLI input / missing host dependency
#   2  preflight failed (pod, ADO API, GH App, …)
#   3  user declined confirmation
#   4  add-repo-pair command failed inside the pod
#   5  post-write verification failed
# ─────────────────────────────────────────────────────────────────────────────

set -euo pipefail

# ── Pretty I/O ───────────────────────────────────────────────────────────────
log()  { printf '[*] %s\n' "$*"; }
ok()   { printf '[+] %s\n' "$*"; }
warn() { printf '[!] %s\n' "$*" >&2; }
die()  { printf '[ERROR] %s\n' "$*" >&2; exit "${2:-1}"; }
hr()   { printf -- '─%.0s' $(seq 1 70); printf '\n'; }

# ── Defaults ─────────────────────────────────────────────────────────────────
NAMESPACE="${NAMESPACE:-default}"
APP_LABEL="${APP_LABEL:-app=ado-gh-sync}"
GH_OWNER_DEFAULT="${GH_OWNER_DEFAULT:-your-gh-org}"
ALLOW_GH_FEATURE_BRANCH_PUSHES="${ALLOW_GH_FEATURE_BRANCH_PUSHES:-1}"
ALLOW_GH_PR_CREATION="${ALLOW_GH_PR_CREATION:-1}"
ALLOW_GH_CLOSE_TO_ADO="${ALLOW_GH_CLOSE_TO_ADO:-0}"
ALLOW_GH_MERGE_TO_ADO="${ALLOW_GH_MERGE_TO_ADO:-0}"
PROTECTED_BRANCHES="${PROTECTED_BRANCHES:-}"
DEFAULT_BRANCH_OVERRIDE="${DEFAULT_BRANCH:-}"
PAIR_NAME_OVERRIDE="${PAIR_NAME:-}"
ASSUME_YES="${ASSUME_YES:-0}"
KUBECTL="${KUBECTL:-kubectl}"
DRY_RUN=0

usage() {
    sed -n '2,/^# ───*$/p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

# ── Argument parsing ─────────────────────────────────────────────────────────
ADO_URL=""
GH_URL=""
while (( $# )); do
    case "$1" in
        -h|--help)    usage 0 ;;
        --dry-run)    DRY_RUN=1; shift ;;
        --)           shift; break ;;
        -*)           die "Unknown flag: $1 (use --help)" 1 ;;
        *)
            if [[ -z "$ADO_URL" ]]; then
                ADO_URL="$1"
            elif [[ -z "$GH_URL" ]]; then
                GH_URL="$1"
            else
                die "Unexpected extra argument: $1" 1
            fi
            shift
            ;;
    esac
done
[[ -n "$ADO_URL" ]] || { warn "Missing <ADO_URL>"; usage 1; }

# ── Host-side dependency checks ──────────────────────────────────────────────
check_deps() {
    command -v "$KUBECTL" >/dev/null 2>&1 || die "$KUBECTL not found in PATH" 1
    command -v python3    >/dev/null 2>&1 || die "python3 required on host (for JSON parsing)" 1
    "$KUBECTL" config current-context >/dev/null 2>&1 || \
        die "kubectl has no current context configured" 1
}

# ── URL parsing helpers ──────────────────────────────────────────────────────
urldecode() {
    local s="${1//+/ }"
    printf '%b' "${s//%/\\x}"
}

parse_ado_url() {
    local url="${1%/}"
    local re='^https?://dev\.azure\.com/([^/]+)/([^/]+)/_git/([^/]+)$'
    if [[ ! "$url" =~ $re ]]; then
        die "ADO URL must match https://dev.azure.com/<org>/<project>/_git/<repo> — got: $url" 1
    fi
    ADO_ORG="${BASH_REMATCH[1]}"
    ADO_PROJECT="$(urldecode "${BASH_REMATCH[2]}")"
    ADO_REPO_FROM_URL="${BASH_REMATCH[3]}"
    [[ -n "$ADO_ORG" && -n "$ADO_PROJECT" && -n "$ADO_REPO_FROM_URL" ]] || \
        die "Could not extract org/project/repo from ADO URL: $url" 1
}

parse_gh_url() {
    local url="${1%/}"
    url="${url%.git}"
    local re='^https?://github\.com/([^/]+)/([^/]+)$'
    if [[ ! "$url" =~ $re ]]; then
        die "GH URL must match https://github.com/<owner>/<repo> — got: $url" 1
    fi
    GH_OWNER="${BASH_REMATCH[1]}"
    GH_REPO="${BASH_REMATCH[2]}"
}

# ── Cluster lookup ───────────────────────────────────────────────────────────
resolve_pod() {
    local pod
    pod=$("$KUBECTL" get pod -n "$NAMESPACE" -l "$APP_LABEL" \
        --field-selector=status.phase=Running \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null || true)
    [[ -n "$pod" ]] || die "No Running pod in ns=$NAMESPACE matching $APP_LABEL" 2
    POD="$pod"
    KCTX="$("$KUBECTL" config current-context)"
    log "Target: ctx=$KCTX  ns=$NAMESPACE  pod=$POD"
}

healthcheck() {
    local hc
    hc=$("$KUBECTL" exec -n "$NAMESPACE" "$POD" -- python3 -c \
        "import urllib.request as u,sys;print(u.urlopen('http://127.0.0.1:8000/healthz', timeout=5).read().decode())" \
        2>&1) || die "Pod healthz exec failed: $hc" 2
    [[ "$hc" == *'"ok"'*'true'* ]] || die "Pod /healthz did not return ok=true: $hc" 2
    ok "Pod healthy"
}

# ── Preflight (run inside the pod) ───────────────────────────────────────────
PFLT_PY=$(cat <<'PYEOF'
import sys, os, json, time, base64
import urllib.request, urllib.error, urllib.parse, subprocess

p = json.loads(sys.stdin.read())
ADO_ORG, ADO_PROJECT, ADO_REPO = p['ado_org'], p['ado_project'], p['ado_repo']
GH_OWNER, GH_REPO = p['gh_owner'], p['gh_repo']

MARKER = '===PFLT==='

def emit(payload):
    print(MARKER)
    print(json.dumps(payload))

def fail(msg, code=2):
    emit({'ok': False, 'code': code, 'error': msg})
    sys.exit(0)

# ── ADO repository metadata ──────────────────────────────────────────────────
proj_enc = urllib.parse.quote(ADO_PROJECT, safe='')
repo_enc = urllib.parse.quote(ADO_REPO, safe='')
bearer = os.environ.get('AZDO_BEARER_TOKEN', '')
pat    = os.environ.get('AZDO_PAT', '')
if bearer:
    auth = f'Bearer {bearer}'
elif pat:
    auth = 'Basic ' + base64.b64encode(f':{pat}'.encode()).decode()
else:
    fail('Neither AZDO_BEARER_TOKEN nor AZDO_PAT set in pod env')

ado_url = f'https://dev.azure.com/{ADO_ORG}/{proj_enc}/_apis/git/repositories/{repo_enc}?api-version=7.1'
try:
    body = urllib.request.urlopen(
        urllib.request.Request(ado_url, headers={'Authorization': auth}),
        timeout=20).read()
    ado = json.loads(body)
except urllib.error.HTTPError as e:
    msg = e.read().decode('utf-8', 'replace')[:400] if e.fp else ''
    if e.code == 401:
        fail(f'ADO auth rejected (HTTP 401). Check AZDO_PAT / AZDO_BEARER_TOKEN scopes (Code R/W + PR R/W).')
    if e.code == 404:
        fail(f"ADO repo not found: {ADO_ORG}/{ADO_PROJECT}/{ADO_REPO}. Verify the URL.")
    fail(f'ADO repo lookup HTTP {e.code}: {msg}')
except Exception as e:
    fail(f'ADO repo lookup failed: {e}')

ado_repo_id        = ado['id']
ado_default_branch = ado.get('defaultBranch') or 'refs/heads/main'
ado_repo_canonical = ado['name']

# ── GitHub App installation + repo access ────────────────────────────────────
try:
    import jwt
except Exception:
    fail('PyJWT not installed in the pod — image is wrong build?')

gh_app_id = os.environ.get('GITHUB_APP_ID', '')
gh_key    = os.environ.get('GITHUB_APP_PRIVATE_KEY', '').replace('\\n', '\n')
if not gh_app_id or not gh_key:
    fail('GITHUB_APP_ID or GITHUB_APP_PRIVATE_KEY missing in pod env')

now = int(time.time())
jwt_tok = jwt.encode({'iat': now-30, 'exp': now+540, 'iss': gh_app_id}, gh_key, algorithm='RS256')

def gh(path, method='GET', tok=None, ttype='Bearer'):
    req = urllib.request.Request(
        'https://api.github.com' + path, method=method,
        headers={
            'Authorization': f'{ttype} {tok or jwt_tok}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
        })
    return json.loads(urllib.request.urlopen(req, timeout=20).read())

try:
    insts = gh('/app/installations')
except urllib.error.HTTPError as e:
    fail(f'GitHub App auth failed (HTTP {e.code}). Verify GITHUB_APP_ID and PEM.')
except Exception as e:
    fail(f'GitHub App auth failed: {e}')

inst = next((i for i in insts if i['account']['login'].lower() == GH_OWNER.lower()), None)
if not inst:
    fail(f"GitHub App not installed on '{GH_OWNER}'. Open the GH App page → Install → choose '{GH_OWNER}'.")

try:
    body = urllib.request.urlopen(urllib.request.Request(
        f"https://api.github.com/app/installations/{inst['id']}/access_tokens",
        method='POST',
        headers={'Authorization': f'Bearer {jwt_tok}',
                 'Accept': 'application/vnd.github+json'}),
        timeout=20).read()
    inst_tok = json.loads(body)['token']
except Exception as e:
    fail(f'Could not mint GH installation access token: {e}')

try:
    repo = gh(f'/repos/{GH_OWNER}/{GH_REPO}', tok=inst_tok, ttype='token')
except urllib.error.HTTPError as e:
    if e.code in (403, 404):
        fail(f"GitHub App lacks access to {GH_OWNER}/{GH_REPO} (HTTP {e.code}). "
             f"Edit the App installation and add this repo (selection={inst['repository_selection']}).")
    fail(f'GitHub repo lookup HTTP {e.code}')
except Exception as e:
    fail(f'GitHub repo lookup failed: {e}')

# ── Duplicate detection — list pairs from the running app's DB ───────────────
res = subprocess.run(['python', '-m', 'ado_gh_sync', 'list-repo-pairs'],
                     capture_output=True, text=True)
if res.returncode != 0:
    fail(f'list-repo-pairs failed: {res.stderr.strip()}')

# CLI prints concatenated JSON objects; split by brace depth
existing, buf, depth = [], '', 0
for ch in res.stdout:
    buf += ch
    if ch == '{':
        depth += 1
    elif ch == '}':
        depth -= 1
        if depth == 0 and buf.strip():
            try:
                existing.append(json.loads(buf))
            except json.JSONDecodeError:
                pass
            buf = ''

duplicate = None
for x in existing:
    a = x.get('ado') or {}
    if x.get('github') == f'{GH_OWNER}/{GH_REPO}':
        duplicate = x; break
    if (a.get('repository_id') == ado_repo_id and
            a.get('organization') == ADO_ORG):
        duplicate = x; break

emit({
    'ok': True,
    'ado_repo_id': ado_repo_id,
    'ado_default_branch': ado_default_branch,
    'ado_repo_canonical': ado_repo_canonical,
    'gh_default_branch': repo.get('default_branch'),
    'gh_full_name': repo['full_name'],
    'gh_installation_id': inst['id'],
    'gh_installation_selection': inst['repository_selection'],
    'duplicate': duplicate,
})
PYEOF
)

PFLT_JSON=""

preflight() {
    log "Preflight (ADO API + GH App + duplicate check)…"
    local params raw json_line
    params=$(python3 -c '
import json, sys
print(json.dumps({
    "ado_org": sys.argv[1],
    "ado_project": sys.argv[2],
    "ado_repo": sys.argv[3],
    "gh_owner": sys.argv[4],
    "gh_repo": sys.argv[5],
}))' "$ADO_ORG" "$ADO_PROJECT" "$ADO_REPO_FROM_URL" "$GH_OWNER" "$GH_REPO")

    if ! raw=$(printf '%s\n' "$params" | \
        "$KUBECTL" exec -i -n "$NAMESPACE" "$POD" -- python3 -c "$PFLT_PY" 2>&1); then
        die "Pod exec failed during preflight:"$'\n'"$raw" 2
    fi

    json_line=$(printf '%s\n' "$raw" | awk '/^===PFLT===$/{flag=1; next} flag{print; exit}')
    [[ -n "$json_line" ]] || \
        die "Preflight produced no JSON marker. Raw output:"$'\n'"$raw" 2
    PFLT_JSON="$json_line"

    if ! python3 -c \
        "import sys,json; sys.exit(0 if json.loads(sys.stdin.read()).get('ok') else 1)" \
        <<<"$PFLT_JSON"; then
        local msg
        msg=$(_pick error)
        die "Preflight failed — $msg" 2
    fi

    ADO_REPO_ID=$(_pick ado_repo_id)
    ADO_DEFAULT_BRANCH=$(_pick ado_default_branch)
    ADO_REPO_CANONICAL=$(_pick ado_repo_canonical)
    GH_FULL_NAME=$(_pick gh_full_name)
    GH_DEFAULT_BRANCH=$(_pick gh_default_branch)
    GH_INSTALLATION_ID=$(_pick gh_installation_id)
    GH_INSTALLATION_SELECTION=$(_pick gh_installation_selection)
    DUPLICATE_ID=$(python3 -c \
        "import sys,json; d=json.loads(sys.stdin.read()).get('duplicate'); print(d['id'] if d else '')" \
        <<<"$PFLT_JSON")

    ok "ADO repo:  $ADO_REPO_CANONICAL  ($ADO_REPO_ID, default=$ADO_DEFAULT_BRANCH)"
    ok "GitHub:    $GH_FULL_NAME  (default=$GH_DEFAULT_BRANCH, install=$GH_INSTALLATION_ID/$GH_INSTALLATION_SELECTION)"
}

_pick() {
    python3 -c \
        "import sys,json; v=json.loads(sys.stdin.read()).get('$1'); print('' if v is None else v)" \
        <<<"$PFLT_JSON"
}

# ── Summary + confirmation ───────────────────────────────────────────────────
yn() { [[ "$1" == 1 ]] && printf 'yes' || printf 'no'; }

print_summary() {
    hr
    cat <<EOF
About to register repo pair:

  Pair name             $PAIR_NAME
  ADO org / project     $ADO_ORG / $ADO_PROJECT
  ADO repo              $ADO_REPO_CANONICAL
  ADO repo UUID         $ADO_REPO_ID
  GitHub repo           $GH_FULL_NAME
  GH App installation   $GH_INSTALLATION_ID ($GH_INSTALLATION_SELECTION)
  Default branch        $DEFAULT_BRANCH_FINAL
  Protected branches    ${PROTECTED_BRANCHES:-(inherit pod env)}

  Sync flags:
    feature-branch-pushes  $(yn "$ALLOW_GH_FEATURE_BRANCH_PUSHES")
    pr-creation            $(yn "$ALLOW_GH_PR_CREATION")
    close-to-ado           $(yn "$ALLOW_GH_CLOSE_TO_ADO")
    merge-to-ado           $(yn "$ALLOW_GH_MERGE_TO_ADO")

  Target                ctx=$KCTX  ns=$NAMESPACE  pod=$POD
EOF
    hr
}

confirm() {
    [[ "$ASSUME_YES" == 1 ]] && { log "ASSUME_YES=1, skipping prompt"; return; }
    if [[ ! -t 0 ]]; then
        die "stdin is not a TTY and ASSUME_YES is unset; refusing to auto-confirm" 3
    fi
    local ans
    read -rp "Proceed? [y/N] " ans
    [[ "$ans" =~ ^[yY]$ ]] || die "Aborted by user" 3
}

# ── Execution + verification ─────────────────────────────────────────────────
NEW_PAIR_ID=""

execute_add() {
    log "Calling add-repo-pair inside the pod…"
    local args=(
        --name                 "$PAIR_NAME"
        --gh-owner             "$GH_OWNER"
        --gh-repo              "$GH_REPO"
        --ado-organization     "$ADO_ORG"
        --ado-project          "$ADO_PROJECT"
        --ado-repository-id    "$ADO_REPO_ID"
        --ado-repository-name  "$ADO_REPO_CANONICAL"
        --default-branch       "$DEFAULT_BRANCH_FINAL"
    )
    [[ -n "$PROTECTED_BRANCHES"               ]] && args+=(--protected-branches "$PROTECTED_BRANCHES")
    [[ "$ALLOW_GH_FEATURE_BRANCH_PUSHES" == 1 ]] && args+=(--allow-gh-feature-branch-pushes)
    [[ "$ALLOW_GH_PR_CREATION"           == 1 ]] && args+=(--allow-gh-pr-creation)
    [[ "$ALLOW_GH_CLOSE_TO_ADO"          == 1 ]] && args+=(--allow-gh-close-to-ado)
    [[ "$ALLOW_GH_MERGE_TO_ADO"          == 1 ]] && args+=(--allow-gh-merge-to-ado)

    local out
    if ! out=$("$KUBECTL" exec -n "$NAMESPACE" "$POD" -- \
        python -m ado_gh_sync add-repo-pair "${args[@]}" 2>&1); then
        die "add-repo-pair failed:"$'\n'"$out" 4
    fi
    NEW_PAIR_ID=$(printf '%s' "$out" | sed -nE 's/.*id=([0-9]+).*/\1/p' | head -n1)
    [[ -n "$NEW_PAIR_ID" ]] || \
        die "Could not parse pair id from output:"$'\n'"$out" 4
    ok "Pair created with id=$NEW_PAIR_ID"
}

verify_pair() {
    log "Verifying via list-repo-pairs…"
    local raw
    raw=$("$KUBECTL" exec -n "$NAMESPACE" "$POD" -- \
        python -m ado_gh_sync list-repo-pairs 2>&1) || \
        die "list-repo-pairs failed:"$'\n'"$raw" 5

    if ! printf '%s' "$raw" | python3 - "$NEW_PAIR_ID" <<'PYEOF' >/dev/null
import sys, json
target = int(sys.argv[1])
buf, depth = '', 0
for ch in sys.stdin.read():
    buf += ch
    if ch == '{':
        depth += 1
    elif ch == '}':
        depth -= 1
        if depth == 0 and buf.strip():
            try:
                p = json.loads(buf)
                if p.get('id') == target:
                    sys.exit(0)
            except json.JSONDecodeError:
                pass
            buf = ''
sys.exit(1)
PYEOF
    then
        die "Pair id=$NEW_PAIR_ID not present in DB after registration:"$'\n'"$raw" 5
    fi
    ok "Pair id=$NEW_PAIR_ID confirmed in DB"
}

# ── Next-step reminders ──────────────────────────────────────────────────────
print_next_steps() {
    hr
    cat <<EOF
Pair registered. Manual follow-up (cannot be automated):

1. ADO Service Hooks — required for webhooks. In Azure DevOps:
     Project Settings → Service hooks → +  → Web Hooks
   Configure ONE subscription per event, all scoped to repo
   '$ADO_REPO_CANONICAL' in project '$ADO_PROJECT':
       Code pushed
       Pull request created
       Pull request updated
       Pull request commented on
       Pull request merge attempted
   For each:
       URL    https://<your-public-host>/webhooks/ado
       Auth   Basic, AZDO_WEBHOOK_USERNAME / AZDO_WEBHOOK_PASSWORD
   Click "Test" — expect HTTP 200.

2. GitHub App webhook — one-time setup, skip if already done for a
   prior pair on the same App:
     URL     https://<your-public-host>/webhooks/github
     Secret  must equal GITHUB_WEBHOOK_SECRET
     Events  push, pull_request, pull_request_review,
             pull_request_review_comment, issue_comment,
             check_run, status

3. Optional — register reviewer mappings for this pair:
     kubectl exec -it -n $NAMESPACE $POD -- \\
       python -m ado_gh_sync add-user-mapping \\
       --repo-pair-id $NEW_PAIR_ID \\
       --ado-unique-name <user@example.com> \\
       --ado-display-name '<Name>' \\
       --gh-login <gh-login>

4. Watch the first reconcile sweep (≤ RECONCILE_INTERVAL_SECONDS):
     kubectl logs -f -n $NAMESPACE $POD | \\
       grep -iE 'reconcil|fetch|push|mirror|webhook'
EOF
    hr
}

# ── Main ─────────────────────────────────────────────────────────────────────
main() {
    check_deps
    parse_ado_url "$ADO_URL"
    if [[ -z "$GH_URL" ]]; then
        GH_URL="https://github.com/${GH_OWNER_DEFAULT}/${ADO_REPO_FROM_URL}"
        log "Inferred GitHub URL: $GH_URL  (override by passing it as the 2nd arg)"
    fi
    parse_gh_url "$GH_URL"

    resolve_pod
    healthcheck
    preflight

    PAIR_NAME="${PAIR_NAME_OVERRIDE:-$ADO_REPO_CANONICAL}"
    DEFAULT_BRANCH_FINAL="${DEFAULT_BRANCH_OVERRIDE:-$ADO_DEFAULT_BRANCH}"

    # Idempotent short-circuit if pair exists
    if [[ -n "$DUPLICATE_ID" ]]; then
        warn "Pair already exists (id=$DUPLICATE_ID) — nothing to do."
        log "Run \`kubectl exec -n $NAMESPACE $POD -- python -m ado_gh_sync list-repo-pairs\` to inspect."
        exit 0
    fi

    print_summary

    if (( DRY_RUN )); then
        log "--dry-run set: stopping before execute_add."
        exit 0
    fi

    confirm
    execute_add
    verify_pair
    print_next_steps
    ok "Done."
}

main "$@"

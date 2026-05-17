# 05 — Markers, Echoes, and Loop Prevention

Any bi-directional mirror has one defining risk: when system A writes to
system B, B's webhook fires back into the service, which tries to write to
A, which fires back to B, and so on. `ado-gh-sync` breaks this loop with
**two complementary mechanisms**, both of which are required.

| Mechanism | What it suppresses | Lives in |
|-----------|-------------------|----------|
| **Markers** | Echoes of our own writes where we control the *body* of the content (PR description, comments, transcripts). | `markers.py` + usage throughout `sync_engine.py`. |
| **EchoOperation rows** | Echoes of our own writes where there's no body to tag (status posts, reviewer vote updates, resolve/unresolve, state transitions). | `models.EchoOperation` + `SyncEngine.record_echo / consume_echo / prune_echoes`. |

Both are needed because some resources (commit statuses, thread resolution
state, PR state transitions) don't have a user-visible body to tag.

## 1. Markers — HTML-comment tags

### 1.1 Shape

A marker is an HTML comment of the form:

```html
<!-- ado-gh-sync {"v":1,"type":"comment","source":"ado","repo_pair_id":1,"ado_pull_request_id":123,"ado_thread_id":456,"ado_comment_id":789} -->
```

- Regex: `<!--\s*ado-gh-sync\s*(\{.*?\})\s*-->` (`markers.py:10`).
- JSON inside is written with
  `json.dumps(..., sort_keys=True, separators=(',', ':'), ensure_ascii=False)`
  via `utils.json_dumps_stable` — keys sorted, no whitespace. Stability
  matters when diffing two marker-tagged bodies for equality.
- HTML comment form means GitHub and ADO both render the marker as
  invisible in the normal view while still being present in the raw body.

### 1.2 Operations on markers

`markers.py` provides four core operations:

| Function | Input | Output |
|----------|-------|--------|
| `make_marker(data)` | dict | marker string |
| `extract_marker(text)` | text possibly containing a marker | parsed dict or `None` |
| `strip_markers(text)` | text | text with all markers removed |
| `append_marker(text, data)` | text + dict | text + `\n\n` + marker |

`strip_markers` is called on every inbound body before re-rendering so
that markers never nest.

### 1.3 Render functions — the only sanctioned producers

All user-visible bodies written to the other system must go through one of
these five functions so the marker is present:

| Function | Produces |
|----------|----------|
| `render_pr_body_from_ado` | GitHub PR description mirrored from ADO |
| `render_pr_description_from_github` | ADO PR description mirrored from GitHub |
| `render_comment_from_ado` | Comment body on GitHub (issue or review) mirrored from ADO |
| `render_comment_from_github` | Comment body on ADO mirrored from GitHub |
| `render_ado_general_thread_transcript` | GitHub issue-comment transcript of an ADO general thread |
| `render_file_thread_fallback_comment` | GitHub issue-comment fallback when file-thread mapping fails |

**Invariant I2 (from [01-architecture.md](01-architecture.md)).** Every
write to the other system that carries user-visible text goes through one
of the render functions above. If you add a new write surface, use or add
a render function — do not call `github.create_*` / `azure.create_*`
directly with a hand-built body.

### 1.4 Inbound gate

The inbound handlers call `extract_marker(comment.body)` before doing any
work. If a marker is found, the comment originated from us and is
ignored:

- `sync_github_issue_comment_to_ado` — `sync_engine.py:1055-1057`
- `sync_github_review_comment_to_ado` — `sync_engine.py:1201-1202`

The `github_bot_login` check right after it
(`sync_engine.py:1058-1059, :1203-1204`) is a backup: if a marker is ever
accidentally stripped or corrupted in flight, we still recognize "this is
me" by the author login.

## 2. Echo operations — TTL'd suppression rows

### 2.1 Why not only markers?

Some resources have no body:

- A **GitHub commit status** is state triple `(sha, context, state)` — no
  body to tag. The marker approach does not work.
- A **GitHub review-thread resolve** sets `isResolved=true` via a GraphQL
  mutation — there is no body.
- A **PR state transition** ("open" → "closed" on GitHub) has no
  content; markers in the body won't help.
- A **reviewer vote change** on ADO doesn't carry text.

For these categories, the service writes a short-TTL row *before*
performing the mutation. The inbound webhook for that resource checks for
a matching row and returns if it finds one.

### 2.2 Helpers

All three live in `sync_engine.py:98-137`:

```python
prune_echoes(session)
    → DELETE FROM echo_operations WHERE expires_at < now()

record_echo(session, *, source_system, target_system, category, resource_key,
            repo_pair_id=None, ttl_seconds=600)
    → INSERT a row with expires_at = now + ttl_seconds

consume_echo(session, target_system, category, resource_key) -> bool
    → first prune_echoes; then find matching row:
         target_system == target
         category      == category
         resource_key  == resource_key
      if found: DELETE it, return True; else return False
```

Note `consume_echo` does **not** filter by `source_system` — it matches any
row for the target + category + key combination. The implication is that
a write in either direction suppresses the next inbound for the matching
resource on the target side.

### 2.3 Categories and keys actually used

| Category | Resource key | Written when | Consumed when |
|----------|--------------|--------------|----------------|
| `pr` | GitHub PR number | ADO→GH create/update PR (`sync_engine.py:604, 617, 668-670, 675-676, 679, 1045`) | `pull_request` webhook (`sync_engine.py:349`) |
| `pr` | ADO PR id | GH→ADO create/update PR (`sync_engine.py:980, 998, 1038, 1402`) | `git.pullrequest.*` webhook (`sync_engine.py:418`) |
| `issue_comment` | GitHub issue comment id | ADO→GH general thread mirror + completion note (`sync_engine.py:668, 740, 743, 803, 806, 812`) | `issue_comment` webhook (`sync_engine.py:358`) |
| `review_comment` | GitHub review comment id | ADO→GH file thread mirror (`sync_engine.py:783, 820, 846, 857, 872, 879`) | `pull_request_review_comment` webhook (`sync_engine.py:366`) |
| `review_thread` | GitHub review-thread node id | ADO→GH resolve/unresolve (`sync_engine.py:879`) | `pull_request_review_thread` webhook (`sync_engine.py:382`) |
| `review` | GitHub review id | (not currently recorded by the service; consumed defensively in `sync_engine.py:374-376`) | `pull_request_review` webhook |
| `thread` | ADO thread id | GH→ADO thread mutation (`sync_engine.py:1131, 1185, 1195, 1345, 1439, 1474`) | `ms.vss-code.git-pullrequest-comment-event` (`sync_engine.py:428-430`) |
| `thread_comment` | `f'{thread_id}:{comment_id}'` | GH→ADO comment mutation (`sync_engine.py:1099, 1132, 1143, 1174, 1232, 1245, 1275, 1346, 1440, 1453`) | same webhook as `thread` (`sync_engine.py:431-433`) |

### 2.4 Lifecycle diagram

```mermaid
sequenceDiagram
    participant SE as SyncEngine (write path)
    participant DB as EchoOperation
    participant EXT as External system (GH or ADO)
    participant Hook as External webhook → SE (inbound path)

    SE->>DB: record_echo(source=X, target=Y, cat=C, key=K, ttl=600s)
    SE->>EXT: mutate resource K
    EXT-->>Hook: webhook — change K happened
    Hook->>DB: consume_echo(target=Y, cat=C, key=K)
    alt row found within TTL
        DB-->>Hook: row deleted, returns True
        Hook->>Hook: swallow — "this was us"
    else expired or missing
        DB-->>Hook: returns False
        Hook->>SE: run real sync logic
    end
```

### 2.5 TTL and retention

- Default TTL is **600 seconds** (`sync_engine.py:110`). Callers do not
  override this anywhere in the current codebase.
- Retention is maintained by `prune_echoes`, called at the top of every
  `consume_echo` and once per reconciler tick
  (`sync_engine.py:444`).

**Gotcha 1 — collision window.** Two separate user actions that produce
the same `(target, category, key)` within 600 s can collide, and the
second one will be dropped even though it was user-initiated. This is
primarily a concern for short-lived resources the user repeatedly
toggles; see [10-flaws-and-risks.md](10-flaws-and-risks.md).

**Gotcha 2 — TTL too long for failure modes.** If the outbound write
itself *fails* after the echo is recorded, the row sits for 10 minutes
suppressing whatever the user does next on that resource. This is a live
bug surface; there is no "rollback record_echo on exception" anywhere.

## 3. Slash commands on GitHub

Because GitHub does not have a first-class threaded conversation model
equivalent to ADO general threads, the service mirrors ADO threads as a
bot-maintained transcript comment and allows GitHub users to reply into
the ADO thread with **slash commands in a new GitHub comment**.

### 3.1 Grammar

Parsed by `markers.parse_ado_thread_command` (`markers.py:196-221`):

```
/ado-thread-reply <thread_id> <inline body…>
<continuation body on subsequent lines>

/ado-thread-resolve <thread_id>

/ado-thread-reopen <thread_id>
```

Rules:

- The command **must be on the first line** of the comment. Anything
  before it is ignored.
- `thread_id` is the **ADO thread id**, not the GitHub comment id. Users
  find it in the transcript comment's "Thread ID" field.
- Body can start on the same line as the command or continue on the next
  lines; the parser concatenates both.

### 3.2 Execution

`SyncEngine._apply_github_command_to_ado_thread` (`sync_engine.py:1145-1195`):

```mermaid
flowchart TD
    S[GitHub issue comment parsed] --> P{parse_ado_thread_command}
    P -->|not a command| N([fall through — mirror as ADO general thread])
    P -->|reply| R1[fetch ADO thread<br/>post create_thread_comment parented on root<br/>record_echo 'thread_comment']
    P -->|resolve| R2[fetch thread<br/>status = FIXED if file thread else CLOSED<br/>update_thread + record_echo 'thread']
    P -->|reopen| R3[update_thread status=ACTIVE<br/>record_echo 'thread']
```

Note the status mapping:

- `resolve` on a **file thread** → `ADO_THREAD_STATUS_FIXED` (2).
- `resolve` on a **general thread** → `ADO_THREAD_STATUS_CLOSED` (4).
- `reopen` → `ADO_THREAD_STATUS_ACTIVE` (1).

## 4. End-to-end example: an ADO comment that doesn't loop

1. ADO user posts a comment on PR thread 42.
2. ADO service hook fires `ms.vss-code.git-pullrequest-comment-event`.
3. Service deduplicates by `delivery_id`, refetches the PR, calls
   `sync_ado_pr_to_github` → `sync_ado_threads_to_github`.
4. For thread 42, the service renders a GitHub issue-comment transcript
   with `render_ado_general_thread_transcript`. The body ends in the
   marker
   `<!-- ado-gh-sync {"v":1,"type":"general-thread-transcript","source":"ado",…} -->`.
5. Before posting, the service calls
   `record_echo(source='ado', target='gh', category='issue_comment',
                 key=<predicted id>)`.
   (Actually the sequence is: post first, then `record_echo` with the
   returned `comment['id']`. That means the race window is "between
   GitHub persisting the write and GitHub delivering the webhook" — in
   practice, GitHub does not deliver the webhook before the API POST
   returns, so the recorded id is always in place before the inbound
   event arrives.)
6. GitHub delivers an `issue_comment` webhook for the newly-created
   comment.
7. Inbound handler calls `consume_echo(target='gh', category='issue_comment', key=<id>)`.
8. Row exists, `consume_echo` returns True, handler returns early.
9. Even if step 7 didn't find the echo, the inbound handler would also
   call `extract_marker(comment.body)` — find the marker — and return
   (`sync_engine.py:1055-1057`).

That double-check (echo table + marker) is what lets the service tolerate
out-of-order webhooks and lost-echo recoveries without looping.

## 5. Writer's checklist — adding a new mirrored resource

1. Add a `render_*` function in `markers.py` that produces the body and
   appends a marker describing `{type, source, repo_pair_id, …ids…}`.
2. Use `strip_markers` on the inbound body before re-rendering, so
   re-rendered bodies do not accumulate nested markers.
3. Call `record_echo(source_system=…, target_system=…, category=…,
   resource_key=…, repo_pair_id=pair.id)` before or immediately after the
   outbound write. Use the external resource id as the key whenever
   possible.
4. Gate the inbound handler for the target system with both:
   - `consume_echo(target_system=…, category=…, resource_key=…)` — if
     True, return early;
   - `extract_marker(body)` — if not None, return early.
5. Document the new category in the table above.

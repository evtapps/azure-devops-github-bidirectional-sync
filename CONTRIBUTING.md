# Contributing

Thanks for your interest in contributing to `ado-gh-sync`. This document
covers project conventions, the development workflow, and what to expect
when you open an issue or a pull request.

## Project status (read this first)

`ado-gh-sync` is a **reference implementation** of a bi-directional sync
between Azure DevOps and GitHub. It is operationally mature in a single
documented deployment topology, and it is intentionally narrow in scope:
the goal is a clear, auditable starting point, not a one-size-fits-all
product. [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md)
enumerates every known limitation, in detail.

### We welcome

- Bug fixes (with regression tests).
- Documentation improvements (especially: clarifications, diagrams, fixes
  for stale links).
- New tests covering existing behavior.
- Small, well-scoped quality-of-life improvements to the CLI, the
  reconciler cadence, or operational ergonomics.
- Sanitization of any organization-specific reference that slipped through
  the v0.1.0 release pass.

### We are cautious about

- New external integrations (GitLab, Bitbucket, etc.) — these belong in
  forks; the public sync engine is intentionally two-system.
- Architectural rewrites — see [F-36 in docs/10](docs/10-flaws-and-risks.md)
  for the acknowledged design debt around `sync_engine.py`. Open a
  Discussion before sending a large refactor PR.
- Features that require relaxing the "ADO is authoritative" invariant
  (see [F-30](docs/10-flaws-and-risks.md)) on protected branches.

## Development setup

Requirements: Python 3.11+ (3.12 recommended; matches the published Docker
image). A working Docker / Docker Compose install is required for the
integration parts of the test loop and for the Postgres-backed local run.

### Editable install

```bash
git clone https://github.com/evtapps/azure-devops-github-bidirectional-sync.git
cd azure-devops-github-bidirectional-sync

python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pre-commit install
```

This sets up the `ado-gh-sync` console script, the `pytest` test runner,
`ruff` for lint + format, and the pre-commit hooks for both.

### Running the tests

```bash
# pytest (recommended for development)
pytest tests/ -v

# stdlib unittest (also supported; the test files are unittest-based)
PYTHONPATH=src python -m unittest discover -s tests -v
```

Both runners cover the same test cases. CI runs `pytest`.

### Linting & formatting

```bash
ruff check .
ruff format --check .   # add `--check` to dry-run; omit to apply

# Run everything pre-commit would run on a `git commit`:
pre-commit run --all-files
```

`ruff` configuration lives in [`pyproject.toml`](pyproject.toml) under
`[tool.ruff]` and `[tool.ruff.format]`. The settings deliberately
**do not** enforce strict typing — type-checker adoption is a planned
v0.2.x improvement, not a launch requirement.

### Local end-to-end run

```bash
cp .env.example .env
# Fill in GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY, GITHUB_WEBHOOK_SECRET,
# AZDO_PAT or AZDO_BEARER_TOKEN, AZDO_WEBHOOK_USERNAME, AZDO_WEBHOOK_PASSWORD.

docker compose up --build -d
docker compose exec app ado-gh-sync init-db
docker compose exec app ado-gh-sync list-repo-pairs   # → []
```

See [`docs/12-quickstart-first-repo.md`](docs/12-quickstart-first-repo.md)
for the condensed ~45-minute first-repo path.

## Architecture orientation

Before changing any of the load-bearing files, read:

- [`docs/01-architecture.md`](docs/01-architecture.md) — the big picture
- [`docs/MAINTAINERS.md`](docs/MAINTAINERS.md) — the invariants, the two
  design splits, the marker + echo pattern, the settings-import quirks
- [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md) — what's
  known to be broken, narrow, or fragile

The pairing of code module ↔ doc is enforced socially: when you touch
`sync_engine.py`, refresh [`docs/04-sync-engine.md`](docs/04-sync-engine.md);
when you touch `markers.py`, refresh
[`docs/05-markers-and-loop-prevention.md`](docs/05-markers-and-loop-prevention.md);
when you add a new known limitation, append an F-N entry to
[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md).

## Submitting a pull request

1. **Open a Discussion first** for non-trivial changes. A quick design
   sketch saves both sides time.
2. Branch off `main`. Use a descriptive branch name (e.g.
   `fix/protected-branch-pattern-csv-parse`).
3. Keep the diff focused. Bundle the fix, the regression test, and the
   doc refresh in one PR; do not bundle unrelated cleanups.
4. Tests pass (`pytest tests/`).
5. Lint and format clean (`ruff check . && ruff format --check .`).
6. Pre-commit runs clean (`pre-commit run --all-files`).
7. If you added user-visible behavior, update [`CHANGELOG.md`](CHANGELOG.md)
   under the `## [Unreleased]` section.
8. If you added a known issue, add an F-N entry to
   [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md).
9. Sign your commits with the [DCO](https://developercertificate.org/):
   `git commit -s …` adds the `Signed-off-by:` line. This certifies you
   wrote the patch (or otherwise have the right to submit it under the
   project license).

## Commit message convention

`ado-gh-sync` uses [Conventional Commits](https://www.conventionalcommits.org/).
Prefixes in use:

- `feat:` — new user-visible behavior
- `fix:` — bug fix
- `docs:` — documentation only
- `refactor:` — code change with no behavioral effect
- `test:` — test-only change
- `chore:` — tooling / dependencies / housekeeping
- `perf:` — measured performance improvement

Imperative voice ("add", not "added"). The subject line stays under 72
characters. The body, if present, answers *why*, not *what*.

## Code style

- snake_case for module and function names, PascalCase for classes,
  UPPER_SNAKE_CASE for constants.
- Type hints on every public function (input and return).
- Avoid module-level side effects beyond `get_settings()` —
  [see F-37 in docs/10](docs/10-flaws-and-risks.md) for why.
- Prefer adding a regression test over adding a comment that says
  "don't break this".
- Keep `sync_engine.py` changes small and well-isolated — it is large
  and under-tested. New abstractions belong in design discussion first.

## Reporting bugs / requesting features

- **Bugs:** open an issue with the *Bug report* template. Include the
  smallest reproduction you can.
- **Feature requests:** open an issue with the *Feature request* template
  or start a Discussion.
- **Questions:** prefer Discussions over Issues.
- **Security issues:** do **not** open a public issue. See
  [`SECURITY.md`](SECURITY.md) for the private disclosure flow.

## License

By submitting a contribution, you agree that your work is licensed under
the [MIT License](LICENSE), and you certify the
[Developer Certificate of Origin](https://developercertificate.org/)
via the `Signed-off-by:` line on every commit.

## Code of conduct

Participation in this project is governed by the
[Code of Conduct](CODE_OF_CONDUCT.md). Please read it.

# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Pre-1.0 minor bumps may introduce breaking changes.

## [Unreleased]

## [0.1.0] — 2026-05-17

Initial public release. This is a **reference implementation** of a
bi-directional sync between Azure DevOps and GitHub with Azure DevOps as
the authoritative system. The release is functionally complete in the
documented deployment topology and intentionally narrow in scope; see
[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md) for every
acknowledged limitation before any production deployment.

### Added

- **Bi-directional pull-request synchronization** between Azure DevOps and
  GitHub: title, description, reviewers, votes, thread state, file and
  general comments, merge completion.
- **Git ref mirroring** through a local bare mirror (`gitmirror.py`),
  with ancestry checks distinguishing fast-forward from divergence.
  Protected refs are ADO-authoritative; non-protected refs are conserved
  and never silently rewritten.
- **HTML-comment marker + echo-table loop prevention** in `markers.py`
  and `sync_engine.py`. Every mirrored body carries a structured marker
  so the engine can recognize its own writes; an `EchoOperation` row
  suppresses the next inbound event for marker-less surfaces such as
  statuses.
- **Delivery idempotency** via the `Delivery` table (unique on
  `source, delivery_id`) so every webhook is processed at most once.
- **Periodic reconciler** as a daemon thread inside the FastAPI process
  (`ReconcileWorker`), repairing missed, out-of-order, and transient
  failures that webhooks alone cannot cover.
- **Persistent ADO PR status deduplication** to prevent repeated
  identical status writes.
- **GitHub draft-state synchronization** via GraphQL.
- **Comment body normalization** across GitHub and Azure DevOps to handle
  HTML/markdown round-tripping.
- **Database connection pool tuning** (configurable size, overflow,
  timeout, recycle).
- **GitHub rate-limit-aware reconcile cadence** with a floor below which
  the reconciler backs off.
- **SAVEPOINT-based per-PR transaction isolation** in `reconcile_repo_pair`
  so a single PR failure does not poison the entire reconcile cycle.
- **BigInteger migration** of every external-system ID column (GitHub
  IDs already exceed Postgres `INT4`).
- **Restore-deleted-branches PowerShell helper** for recovering branches
  removed accidentally from Azure DevOps within a lookback window.
- **Interactive `add-repo-pair` bootstrap script** that discovers the
  pod, calls the ADO and GitHub APIs from inside it, verifies App
  access, and idempotently registers a new repo pair.
- **Multi-stage Dockerfile** with a non-root runtime user
  (UID `10001`), built on `python:3.12-slim`.
- **Docker Compose stack** for local development (FastAPI + Postgres).
- **Example Kubernetes manifests** (`manifests/`) covering a
  single-replica Deployment, Service, PVC, and Secret template.
- **Comprehensive `docs/` tree** (`01-architecture` through
  `13-azure-devops-pipeline-example`) plus a maintainers' guide
  (`docs/MAINTAINERS.md`) and a flaw-and-risk register
  (`docs/10-flaws-and-risks.md`).
- **Regression test suite** (185 tests under `tests/`) covering markers,
  status deduplication, datetime handling, schema migration, rate-limit
  behavior, protected-branch parsing, URL encoding, change detection,
  and the reconciler's per-PR isolation guarantee.

### Documented limitations

The following are explicitly **not** supported by this release; each has
a tracked entry in [`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md):

- Fork-based GitHub pull requests.
- ADO → GitHub mirroring of approvals on behalf of individual humans
  (only as commit statuses under the service account).
- Multi-replica horizontal scaling (`ReconcileWorker` has no leader
  election).
- Alembic migrations (schema is created via `Base.metadata.create_all`).
- Built-in metrics, tracing, or dead-letter retry queues.

### Security

Read [`SECURITY.md`](SECURITY.md) and the F-01 through F-03 entries in
[`docs/10-flaws-and-risks.md`](docs/10-flaws-and-risks.md) before any
deployment that accepts traffic from an untrusted network.

### Notes

`v0.1.0` is published as a fresh repository with a single squashed
commit. There is no pre-public commit history; the architecture and
implementation rationale live in the `docs/` tree.

[Unreleased]: https://github.com/evtapps/azure-devops-github-bidirectional-sync/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/evtapps/azure-devops-github-bidirectional-sync/releases/tag/v0.1.0

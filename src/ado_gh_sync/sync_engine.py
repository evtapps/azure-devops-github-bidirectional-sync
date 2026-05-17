from __future__ import annotations

import logging
import time
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from .clients_azure import AzureDevOpsClient, AzureDevOpsError, AzureRateLimitedError
from .clients_github import GitHubClient, GitHubError, RateLimitedError
from .config import Settings, get_settings
from .database import ENGINE, Base, apply_pending_migrations, detached, session_scope
from .gitmirror import GitMirrorManager
from .markers import (
    Command,
    extract_marker,
    parse_ado_thread_command,
    render_ado_general_thread_transcript,
    render_comment_from_ado,
    render_comment_from_github,
    render_file_thread_fallback_comment,
    render_pr_body_from_ado,
    strip_markers,
)
from .models import (
    AdoPrStatusMirror,
    CommentMap,
    Delivery,
    EchoOperation,
    PullRequestMap,
    RefState,
    RepoPair,
    StatusMirror,
    ThreadMap,
    UserMapping,
)
from .utils import (
    ado_status_name_to_thread_resolution,
    deep_get,
    ensure_leading_slash,
    is_branch_ref,
    is_protected_ref,
    map_ado_status_to_github_state,
    map_ado_vote_to_github_status,
    map_github_conclusion_to_ado_state,
    merge_strategy_from_pr,
    normalize_ref,
    parse_datetime,
    sanitize_context_component,
    short_ref,
    strip_leading_slash,
    truncate,
    ttl_deadline,
    utcnow,
)

logger = logging.getLogger(__name__)

ADO_THREAD_STATUS_ACTIVE = 1
ADO_THREAD_STATUS_FIXED = 2
ADO_THREAD_STATUS_WONTFIX = 3
ADO_THREAD_STATUS_CLOSED = 4
ADO_THREAD_STATUS_BYDESIGN = 5
ADO_THREAD_STATUS_PENDING = 6

ADO_PR_STATUS_MAP = {
    1: 'active',
    2: 'abandoned',
    3: 'completed',
    'active': 'active',
    'abandoned': 'abandoned',
    'completed': 'completed',
}


@dataclass(slots=True)
class AdoIterationMatch:
    change_tracking_id: int | None
    first_iteration: int | None
    second_iteration: int | None


def parse_ado_iso(value: str | None) -> datetime | None:
    parsed = parse_datetime(value)
    if parsed is None:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None)


def _max_thread_revision(threads: list[dict[str, Any]]) -> datetime | None:
    revisions = [parse_ado_iso(t.get('lastUpdatedDate')) for t in threads]
    revisions = [r for r in revisions if r is not None]
    return max(revisions) if revisions else None


def _read_last_full_pass(pair: RepoPair) -> datetime | None:
    raw = (pair.metadata_json or {}).get('last_full_pass_at')
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def ado_pr_head_sha(ado_pr: dict[str, Any]) -> str | None:
    return deep_get(ado_pr, 'lastMergeSourceCommit', 'commitId') or deep_get(
        ado_pr, 'lastMergeCommit', 'commitId'
    )


def ado_pr_status_name(ado_pr: dict[str, Any]) -> str:
    raw = ado_pr.get('status')
    return ADO_PR_STATUS_MAP.get(raw, str(raw).lower())


def should_skip_ado_pr_sync(
    mapping: PullRequestMap | None,
    ado_pr: dict[str, Any],
    threads_revision: datetime | None,
    *,
    feature_enabled: bool,
) -> bool:
    if not feature_enabled or mapping is None:
        return False
    if (
        mapping.last_synced_head_sha is None
        or mapping.last_synced_ado_pr_updated_at is None
        or mapping.last_synced_threads_revision is None
        or mapping.ado_status is None
    ):
        return False
    return (
        mapping.last_synced_head_sha == ado_pr_head_sha(ado_pr)
        and mapping.ado_status == ado_pr_status_name(ado_pr)
        and mapping.last_synced_ado_pr_updated_at == parse_ado_iso(ado_pr.get('lastUpdatedDate'))
        and mapping.last_synced_threads_revision == threads_revision
    )


class SyncEngine:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.github = GitHubClient(self.settings)
        self.azure = AzureDevOpsClient(self.settings)
        self.git = GitMirrorManager(self.settings)
        # Per-(sha, context) "log once per hour" throttle for noisy WARNING lines
        # from the status dedup path. Persistent dedup lives on StatusMirror.exhausted_at;
        # this is purely about log volume. In-memory by design — multi-replica deployments
        # log up to N×24/day per key, acceptable until a metrics framework lands.
        self._status_log_throttle: dict[tuple[str, str], float] = {}
        # Parallel throttle for the GH→ADO direction. Keyed on (ado_pr_id, sha, context)
        # because the PR-wide exhaustion flag lives on PullRequestMap and the same SHA
        # can map to distinct PRs with different exhaustion state.
        self._ado_status_log_throttle: dict[tuple[int, str, str], float] = {}
        # One-shot startup observability: on first reconcile_all, enumerate any
        # StatusMirror rows already flagged exhausted_at so operators can see which
        # commits are stuck on GitHub's 1000-status-per-(SHA, context) cap. Recovery
        # requires advancing the head SHA on the affected PR — no local action.
        self._startup_logged = False

    def init_db(self) -> None:
        Base.metadata.create_all(ENGINE)
        apply_pending_migrations(ENGINE)
        self.settings.ensure_directories()

    # ------------------------------------------------------------------
    # Database helpers
    # ------------------------------------------------------------------
    def record_delivery(
        self, session: Session, source: str, delivery_id: str, event_type: str | None
    ) -> bool:
        existing = session.scalar(
            select(Delivery).where(Delivery.source == source, Delivery.delivery_id == delivery_id)
        )
        if existing:
            return False
        session.add(Delivery(source=source, delivery_id=delivery_id, event_type=event_type))
        try:
            session.flush()
        except IntegrityError:
            # Two parallel webhook deliveries for the same id raced past the
            # read above; the unique constraint on (source, delivery_id) lets
            # exactly one win the insert. Treat the loser as a duplicate so the
            # caller bails out cleanly instead of bubbling a 500. Roll back the
            # failed flush so the surrounding transaction can keep going.
            session.rollback()
            return False
        return True

    def prune_echoes(self, session: Session) -> None:
        # synchronize_session=False bypasses SQLAlchemy's in-Python WHERE evaluator.
        # expires_at is set aware (ttl_deadline -> utcnow()) but reads back naive
        # from Postgres TIMESTAMP WITHOUT TIME ZONE; the evaluator would then compare
        # naive-vs-aware on any in-session row and raise TypeError.
        session.execute(
            delete(EchoOperation).where(EchoOperation.expires_at < utcnow()),
            execution_options={'synchronize_session': False},
        )

    def record_echo(
        self,
        session: Session,
        *,
        source_system: str,
        target_system: str,
        category: str,
        resource_key: str,
        repo_pair_id: int | None = None,
        ttl_seconds: int = 600,
    ) -> None:
        session.add(
            EchoOperation(
                source_system=source_system,
                target_system=target_system,
                category=category,
                resource_key=resource_key,
                repo_pair_id=repo_pair_id,
                expires_at=ttl_deadline(ttl_seconds),
            )
        )
        session.flush()

    def consume_echo(
        self, session: Session, target_system: str, category: str, resource_key: str
    ) -> bool:
        self.prune_echoes(session)
        existing = session.scalar(
            select(EchoOperation).where(
                EchoOperation.target_system == target_system,
                EchoOperation.category == category,
                EchoOperation.resource_key == resource_key,
            )
        )
        if not existing:
            return False
        session.delete(existing)
        try:
            session.flush()
        except StaleDataError:
            # A concurrent consumer (e.g. webhook + reconciler racing on the
            # same echo row) won the delete first. SQLAlchemy raises StaleData
            # because the expected affected-row count is 0 instead of 1. Treat
            # this as "echo no longer present", which is the same outcome the
            # caller would have seen had we lost the select race.
            session.rollback()
            return False
        return True

    # ------------------------------------------------------------------
    # Commit-status dedup (StatusMirror)
    # ------------------------------------------------------------------
    def _get_status_mirror(
        self,
        session: Session,
        pair: RepoPair,
        sha: str,
        context: str,
    ) -> StatusMirror | None:
        return session.scalar(
            select(StatusMirror).where(
                StatusMirror.repo_pair_id == pair.id,
                StatusMirror.gh_owner == pair.gh_owner,
                StatusMirror.gh_repo == pair.gh_repo,
                StatusMirror.sha == sha,
                StatusMirror.context == context,
            )
        )

    def _upsert_status_mirror(
        self,
        session: Session,
        pair: RepoPair,
        sha: str,
        context: str,
        *,
        state: str,
        description: str | None,
        target_url: str | None,
    ) -> None:
        # Try INSERT first inside a savepoint; on unique-constraint race (two replicas
        # racing the same (sha, context)), roll back the savepoint and UPDATE the existing
        # row. The savepoint is local to this method — pure ORM work, no `detached()` reaches
        # in here, so it's safe to keep `begin_nested()`.
        now = utcnow()
        try:
            with session.begin_nested():
                session.add(
                    StatusMirror(
                        repo_pair_id=pair.id,
                        gh_owner=pair.gh_owner,
                        gh_repo=pair.gh_repo,
                        sha=sha,
                        context=context,
                        last_state=state,
                        last_description=description,
                        last_target_url=target_url,
                        last_posted_at=now,
                    )
                )
                session.flush()
            return
        except IntegrityError:
            pass
        existing = self._get_status_mirror(session, pair, sha, context)
        if existing is None:
            return
        existing.last_state = state
        existing.last_description = description
        existing.last_target_url = target_url
        existing.last_posted_at = now
        session.add(existing)
        session.flush()

    def _mark_status_exhausted(
        self,
        session: Session,
        pair: RepoPair,
        sha: str,
        context: str,
        mirror: StatusMirror | None,
    ) -> None:
        # Terminal flag set when GitHub returns 422 "maximum number of statuses".
        # Future POSTs for this (sha, context) are skipped without an API call.
        now = utcnow()
        if mirror is not None:
            mirror.exhausted_at = now
            session.add(mirror)
            session.flush()
            return
        try:
            with session.begin_nested():
                session.add(
                    StatusMirror(
                        repo_pair_id=pair.id,
                        gh_owner=pair.gh_owner,
                        gh_repo=pair.gh_repo,
                        sha=sha,
                        context=context,
                        exhausted_at=now,
                    )
                )
                session.flush()
            return
        except IntegrityError:
            pass
        existing = self._get_status_mirror(session, pair, sha, context)
        if existing is not None:
            existing.exhausted_at = now
            session.add(existing)
            session.flush()

    def _log_status_once(
        self,
        sha: str,
        context: str,
        message: str,
        *,
        throttle_seconds: int = 3600,
    ) -> None:
        # Bound the WARNING log volume to once per hour per (sha, context). The
        # persistent dedup is StatusMirror.exhausted_at; this is purely about
        # not flooding the log stream when many statuses hit the cap.
        key = (sha, context)
        now = time.time()
        last = self._status_log_throttle.get(key)
        if last is not None and (now - last) < throttle_seconds:
            return
        if len(self._status_log_throttle) > 4096:
            oldest_key = min(self._status_log_throttle, key=self._status_log_throttle.get)
            self._status_log_throttle.pop(oldest_key, None)
        self._status_log_throttle[key] = now
        logger.warning('Commit status %s on SHA %s: %s', context, sha, message)

    def _log_exhausted_statuses_startup_summary(self, session: Session) -> None:
        # One-shot at first reconcile_all per process. Surfaces (sha, context) rows
        # already flagged exhausted_at so operators can see which commits are stuck
        # on GitHub's 1000-status-per-(SHA, context) cap. GitHub does not expose a
        # per-status delete or a per-context counter reset; recovery for these
        # commits is to advance the head SHA on the affected PR (any push gives a
        # fresh budget). No code path here recovers them — visibility only.
        total = (
            session.scalar(
                select(func.count())
                .select_from(StatusMirror)
                .where(StatusMirror.exhausted_at.is_not(None))
            )
            or 0
        )
        if total == 0:
            return
        sample_rows = session.execute(
            select(StatusMirror.repo_pair_id, StatusMirror.sha, StatusMirror.context)
            .where(StatusMirror.exhausted_at.is_not(None))
            .limit(10)
        ).all()
        sample = [
            f'pair={row.repo_pair_id} sha={row.sha[:7]} context={row.context}'
            for row in sample_rows
        ]
        logger.info(
            'Status mirror exhausted-at-startup: %d row(s); sample (up to 10): %s',
            total,
            sample,
        )

    # ------------------------------------------------------------------
    # ADO PR-status dedup (AdoPrStatusMirror) — symmetric to StatusMirror above.
    # ADO's cap is per-PR (10000), so the terminal flag is PR-wide and lives on
    # PullRequestMap.metadata_json, not on this mirror table.
    # ------------------------------------------------------------------
    def _get_ado_pr_status_mirror(
        self,
        session: Session,
        pair: RepoPair,
        ado_pr_id: int,
        sha: str,
        genre: str,
        name: str,
    ) -> AdoPrStatusMirror | None:
        return session.scalar(
            select(AdoPrStatusMirror).where(
                AdoPrStatusMirror.repo_pair_id == pair.id,
                AdoPrStatusMirror.ado_pull_request_id == ado_pr_id,
                AdoPrStatusMirror.sha == sha,
                AdoPrStatusMirror.context_genre == genre,
                AdoPrStatusMirror.context_name == name,
            )
        )

    def _upsert_ado_pr_status_mirror(
        self,
        session: Session,
        pair: RepoPair,
        ado_pr_id: int,
        sha: str,
        genre: str,
        name: str,
        *,
        state: str,
        description: str | None,
        target_url: str | None,
    ) -> None:
        # Same locking story as _upsert_status_mirror: try INSERT inside a savepoint;
        # on unique-constraint race (two replicas racing the same (pair, ado_pr_id, sha,
        # genre, name)), roll back the savepoint and UPDATE the existing row. Pure ORM,
        # no detached() reaches in here, so begin_nested() is safe.
        now = utcnow()
        try:
            with session.begin_nested():
                session.add(
                    AdoPrStatusMirror(
                        repo_pair_id=pair.id,
                        ado_pull_request_id=ado_pr_id,
                        sha=sha,
                        context_genre=genre,
                        context_name=name,
                        last_state=state,
                        last_description=description,
                        last_target_url=target_url,
                        last_posted_at=now,
                    )
                )
                session.flush()
            return
        except IntegrityError:
            pass
        existing = self._get_ado_pr_status_mirror(session, pair, ado_pr_id, sha, genre, name)
        if existing is None:
            return
        existing.last_state = state
        existing.last_description = description
        existing.last_target_url = target_url
        existing.last_posted_at = now
        session.add(existing)
        session.flush()

    def _mark_ado_pr_statuses_exhausted(
        self,
        session: Session,
        pr_map: PullRequestMap,
    ) -> None:
        # Terminal PR-wide flag set when ADO returns 500 CodeReviewTooManyStatusRecords on
        # POST /pullRequests/{id}/statuses. The cap is per pull request review (10000
        # across all (sha, context) pairs), so the flag lives on PullRequestMap, not on
        # AdoPrStatusMirror. ADO has no per-status delete and no per-PR cap reset; this
        # is permanent for the PR's lifetime.
        pr_map.metadata_json = {
            **(pr_map.metadata_json or {}),
            'ado_statuses_exhausted_at': utcnow().isoformat(),
        }
        session.add(pr_map)
        session.flush()

    def _log_ado_status_once(
        self,
        ado_pr_id: int,
        sha: str,
        context: str,
        message: str,
        *,
        throttle_seconds: int = 3600,
    ) -> None:
        # Bound the WARNING log volume to once per hour per (ado_pr_id, sha, context).
        # Persistent dedup is PullRequestMap.metadata_json['ado_statuses_exhausted_at']
        # for the terminal flag and AdoPrStatusMirror for routine state; this is purely
        # about log volume.
        key = (ado_pr_id, sha, context)
        now = time.time()
        last = self._ado_status_log_throttle.get(key)
        if last is not None and (now - last) < throttle_seconds:
            return
        if len(self._ado_status_log_throttle) > 4096:
            oldest_key = min(self._ado_status_log_throttle, key=self._ado_status_log_throttle.get)
            self._ado_status_log_throttle.pop(oldest_key, None)
        self._ado_status_log_throttle[key] = now
        logger.warning(
            'ADO PR-status %s on SHA %s (ADO PR %s): %s', context, sha, ado_pr_id, message
        )

    def _log_exhausted_ado_pr_statuses_startup_summary(self, session: Session) -> None:
        # One-shot at first reconcile_all per process (paired with the GH-side summary
        # above). Surfaces PullRequestMap rows whose metadata_json['ado_statuses_exhausted_at']
        # is set so operators can see which PRs are stuck on ADO's 10000-statuses-per-PR
        # cap. ADO does not expose a per-status delete or a per-PR cap reset; recovery
        # for these PRs is not possible — visibility only.
        #
        # SQL filter is coarse (metadata_json IS NOT NULL) and final filter is in Python:
        # portable between Postgres (JSONB) and SQLite (JSON). The candidate set is
        # bounded by "PRs with any metadata_json", which is small in practice (only PRs
        # that have ever hit dead_head_sha or this new flag).
        candidates = session.execute(
            select(
                PullRequestMap.repo_pair_id,
                PullRequestMap.ado_pull_request_id,
                PullRequestMap.metadata_json,
            ).where(PullRequestMap.metadata_json.is_not(None))
        ).all()
        exhausted = [
            (row.repo_pair_id, row.ado_pull_request_id)
            for row in candidates
            if (row.metadata_json or {}).get('ado_statuses_exhausted_at')
        ]
        if not exhausted:
            return
        sample = [f'pair={pid} ado_pr={pr}' for pid, pr in exhausted[:10]]
        logger.info(
            'ADO PR-status exhausted-at-startup: %d PR(s); sample (up to 10): %s',
            len(exhausted),
            sample,
        )

    def get_repo_pair_by_github(self, session: Session, owner: str, repo: str) -> RepoPair | None:
        return session.scalar(
            select(RepoPair).where(
                RepoPair.gh_owner == owner, RepoPair.gh_repo == repo, RepoPair.enabled.is_(True)
            )
        )

    def get_repo_pair_by_ado(
        self, session: Session, organization: str, project: str, repository_id: str
    ) -> RepoPair | None:
        return session.scalar(
            select(RepoPair).where(
                RepoPair.ado_organization == organization,
                RepoPair.ado_project == project,
                RepoPair.ado_repository_id == repository_id,
                RepoPair.enabled.is_(True),
            )
        )

    def get_installation_id(self, session: Session, pair: RepoPair) -> int:
        if pair.gh_installation_id:
            return pair.gh_installation_id
        installation_id = self.github.get_installation_id(pair.gh_owner, pair.gh_repo)
        pair.gh_installation_id = installation_id
        session.add(pair)
        session.flush()
        return installation_id

    def get_protected_patterns(self, pair: RepoPair) -> list[str]:
        return pair.protected_branch_patterns_json or self.settings.protected_branch_patterns

    def find_user_mapping_by_gh(
        self, session: Session, pair: RepoPair, gh_login: str
    ) -> UserMapping | None:
        return session.scalar(
            select(UserMapping).where(
                UserMapping.repo_pair_id == pair.id,
                UserMapping.gh_login == gh_login,
                UserMapping.enabled.is_(True),
            )
        )

    def find_user_mapping_by_ado(
        self,
        session: Session,
        pair: RepoPair,
        *,
        ado_user_id: str | None = None,
        ado_unique_name: str | None = None,
    ) -> UserMapping | None:
        conditions = []
        if ado_user_id:
            conditions.append(UserMapping.ado_user_id == ado_user_id)
        if ado_unique_name:
            conditions.append(UserMapping.ado_unique_name == ado_unique_name)
        if not conditions:
            return None
        return session.scalar(
            select(UserMapping).where(
                UserMapping.repo_pair_id == pair.id,
                UserMapping.enabled.is_(True),
                or_(*conditions),
            )
        )

    def get_or_create_pr_map(
        self,
        session: Session,
        pair: RepoPair,
        *,
        ado_pull_request_id: int,
        gh_pull_number: int | None = None,
        source_ref: str | None = None,
        target_ref: str | None = None,
        origin: str = 'ado',
    ) -> PullRequestMap:
        conditions = [PullRequestMap.ado_pull_request_id == ado_pull_request_id]
        if gh_pull_number is not None:
            conditions.append(PullRequestMap.gh_pull_number == gh_pull_number)
        mapping = session.scalar(
            select(PullRequestMap).where(
                PullRequestMap.repo_pair_id == pair.id,
                or_(*conditions),
            )
        )
        if mapping:
            if gh_pull_number is not None:
                mapping.gh_pull_number = gh_pull_number
            if source_ref:
                mapping.source_ref = source_ref
            if target_ref:
                mapping.target_ref = target_ref
            if origin:
                mapping.origin = mapping.origin or origin
            session.add(mapping)
            session.flush()
            return mapping
        if gh_pull_number is None or source_ref is None or target_ref is None:
            raise RuntimeError(
                'Cannot create PullRequestMap without gh_pull_number, source_ref, and target_ref'
            )
        mapping = PullRequestMap(
            repo_pair_id=pair.id,
            ado_pull_request_id=ado_pull_request_id,
            gh_pull_number=gh_pull_number,
            source_ref=source_ref,
            target_ref=target_ref,
            origin=origin,
        )
        session.add(mapping)
        session.flush()
        return mapping

    def find_pr_map_by_ado(
        self, session: Session, pair: RepoPair, ado_pull_request_id: int
    ) -> PullRequestMap | None:
        return session.scalar(
            select(PullRequestMap).where(
                PullRequestMap.repo_pair_id == pair.id,
                PullRequestMap.ado_pull_request_id == ado_pull_request_id,
            )
        )

    def find_pr_map_by_gh(
        self, session: Session, pair: RepoPair, gh_pull_number: int
    ) -> PullRequestMap | None:
        return session.scalar(
            select(PullRequestMap).where(
                PullRequestMap.repo_pair_id == pair.id,
                PullRequestMap.gh_pull_number == gh_pull_number,
            )
        )

    def _find_existing_gh_pull(
        self,
        installation_id: int,
        pair: RepoPair,
        source_branch: str,
        target_branch: str,
    ) -> dict[str, Any] | None:
        head_filter = f'{pair.gh_owner}:{source_branch}'
        for state in ('open', 'closed'):
            try:
                candidates = self.github.list_pulls(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    state=state,
                    head=head_filter,
                    base=target_branch,
                )
            except Exception as exc:
                logger.warning(
                    'Could not list existing GitHub PRs for %s -> %s (%s): %s',
                    source_branch,
                    target_branch,
                    state,
                    exc,
                )
                continue
            for candidate in candidates:
                head_ref = (candidate.get('head') or {}).get('ref')
                base_ref = (candidate.get('base') or {}).get('ref')
                if head_ref == source_branch and base_ref == target_branch:
                    return candidate
        return None

    def get_or_create_thread_map(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        ado_thread_id: int,
        ado_thread_kind: str,
    ) -> ThreadMap:
        mapping = session.scalar(
            select(ThreadMap).where(
                ThreadMap.repo_pair_id == pair.id, ThreadMap.ado_thread_id == ado_thread_id
            )
        )
        if mapping:
            mapping.ado_thread_kind = ado_thread_kind
            session.add(mapping)
            session.flush()
            return mapping
        mapping = ThreadMap(
            repo_pair_id=pair.id,
            pull_request_map_id=pr_map.id,
            ado_thread_id=ado_thread_id,
            ado_thread_kind=ado_thread_kind,
        )
        session.add(mapping)
        session.flush()
        return mapping

    def get_comment_map_by_ado(
        self,
        session: Session,
        pair: RepoPair,
        ado_comment_id: int,
        *,
        thread_map_id: int | None = None,
    ) -> CommentMap | None:
        # ADO comment IDs are thread-scoped; callers should pass thread_map_id whenever they have it.
        # The optional fallback (no thread_map_id) is kept only for callers that genuinely cannot supply
        # a thread context, but it can return ambiguous results if comment IDs collide across threads.
        conditions = [
            CommentMap.repo_pair_id == pair.id,
            CommentMap.ado_comment_id == ado_comment_id,
        ]
        if thread_map_id is not None:
            conditions.append(CommentMap.thread_map_id == thread_map_id)
        return session.scalar(select(CommentMap).where(*conditions))

    def get_comment_map_by_gh(
        self, session: Session, pair: RepoPair, gh_comment_id: int, gh_comment_type: str
    ) -> CommentMap | None:
        return session.scalar(
            select(CommentMap).where(
                CommentMap.repo_pair_id == pair.id,
                CommentMap.gh_comment_id == gh_comment_id,
                CommentMap.gh_comment_type == gh_comment_type,
            )
        )

    def upsert_ref_state(
        self,
        session: Session,
        pair: RepoPair,
        ref_name: str,
        *,
        ado_sha: str | None,
        gh_sha: str | None,
        divergence_detected: bool = False,
        last_error: str | None = None,
    ) -> RefState:
        ref_name = normalize_ref(ref_name)
        state = session.scalar(
            select(RefState).where(RefState.repo_pair_id == pair.id, RefState.ref_name == ref_name)
        )
        if not state:
            state = RefState(repo_pair_id=pair.id, ref_name=ref_name)
        state.ado_sha = ado_sha
        state.gh_sha = gh_sha
        state.divergence_detected = divergence_detected
        state.last_error = last_error
        session.add(state)
        session.flush()
        return state

    # ------------------------------------------------------------------
    # Webhook dispatch
    # ------------------------------------------------------------------
    def handle_github(self, event_name: str, delivery_id: str, payload: dict[str, Any]) -> None:
        # Phase 1: brief session for dedupe + pair lookup. Holding a connection
        # for these millisecond-scale DB ops, then releasing it before any HTTP
        # or git work, is the difference between "the pool drains in seconds"
        # and "the pool keeps headroom for incoming traffic".
        owner = deep_get(payload, 'repository', 'owner', 'login') or deep_get(
            payload, 'repository', 'owner', 'name'
        )
        repo = deep_get(payload, 'repository', 'name')
        action = payload.get('action')
        with session_scope() as session:
            if not self.record_delivery(session, 'gh', delivery_id, event_name):
                logger.info('Ignoring duplicate GitHub delivery %s', delivery_id)
                return
            if not owner or not repo:
                logger.info('GitHub webhook without repo context: %s', event_name)
                return
            pair = self.get_repo_pair_by_github(session, owner, repo)
            if not pair:
                logger.info('No repo pair configured for GitHub repo %s/%s', owner, repo)
                return
            pair_id = pair.id
            gh_owner = pair.gh_owner
            gh_repo = pair.gh_repo

        logger.info(
            'Handling GitHub event=%s action=%s repo=%s/%s', event_name, action, owner, repo
        )

        # Phase 2: per-event work. Each branch opens its own short session where
        # DB writes are needed; HTTP/git happens with the connection released.
        # Echo-suppression and the actual sync stay in the same transaction so a
        # mid-flow failure doesn't lose the echo and let a duplicate slip through
        # on retry — the marker system in markers.py is the second line of
        # defense for body-bearing events, but echo is the only one for status.
        self._dispatch_github_event(event_name, pair_id, gh_owner, gh_repo, payload)

    def _dispatch_github_event(
        self,
        event_name: str,
        pair_id: int,
        gh_owner: str,
        gh_repo: str,
        payload: dict[str, Any],
    ) -> None:
        if event_name in {'push', 'create', 'delete'}:
            with session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.reconcile_refs(session, pair)
            return

        if event_name == 'pull_request':
            number = payload.get('number') or deep_get(payload, 'pull_request', 'number')
            # Look up installation_id under a brief session so the actual HTTP
            # `get_pull` call below runs without a connection held.
            with session_scope() as session:
                if self.consume_echo(session, 'gh', 'pr', f'{number}'):
                    logger.debug('Ignored GitHub PR echo for %s', number)
                    return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                installation_id = self.get_installation_id(session, pair)
            gh_pr = self.github.get_pull(installation_id, gh_owner, gh_repo, int(number))
            with session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_pr_to_ado(session, pair, gh_pr)
            return

        if event_name == 'issue_comment' and deep_get(payload, 'issue', 'pull_request'):
            comment = payload.get('comment') or {}
            with session_scope() as session:
                if self.consume_echo(session, 'gh', 'issue_comment', str(comment.get('id'))):
                    logger.debug('Ignored GitHub issue comment echo for %s', comment.get('id'))
                    return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_issue_comment_to_ado(session, pair, payload)
            return

        if event_name == 'pull_request_review_comment':
            comment = payload.get('comment') or {}
            with session_scope() as session:
                if self.consume_echo(session, 'gh', 'review_comment', str(comment.get('id'))):
                    logger.debug('Ignored GitHub review comment echo for %s', comment.get('id'))
                    return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_review_comment_to_ado(session, pair, payload)
            return

        if event_name == 'pull_request_review':
            review = payload.get('review') or {}
            with session_scope() as session:
                if self.consume_echo(session, 'gh', 'review', str(review.get('id'))):
                    logger.debug('Ignored GitHub review echo for %s', review.get('id'))
                    return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_review_to_ado(session, pair, payload)
            return

        if event_name == 'pull_request_review_thread':
            thread = payload.get('thread') or {}
            with session_scope() as session:
                if self.consume_echo(session, 'gh', 'review_thread', str(thread.get('id'))):
                    logger.debug('Ignored GitHub review thread echo for %s', thread.get('id'))
                    return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_review_thread_to_ado(session, pair, payload)
            return

        if event_name in {'status', 'check_run'}:
            # Loop break for our own outbound POSTs: every successful
            # `create_commit_status` records an echo; the matching `status` webhook
            # GitHub fires back at us is dropped here. `check_run` events are
            # native to GitHub (we don't generate them) so they don't need the guard.
            with session_scope() as session:
                if event_name == 'status':
                    sha = payload.get('sha')
                    context = payload.get('context')
                    if (
                        sha
                        and context
                        and self.consume_echo(
                            session,
                            'gh',
                            'status',
                            f'{gh_owner}/{gh_repo}/{sha}/{context}',
                        )
                    ):
                        logger.debug('Ignored GitHub status echo for %s/%s', sha, context)
                        return
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_github_statuses_for_payload(session, pair, payload)
            return

    def handle_ado(self, delivery_id: str, payload: dict[str, Any]) -> None:
        event_type = payload.get('eventType')
        organization = self._ado_organization_from_payload(payload)
        project_name = self._ado_project_from_payload(payload)
        repository_id = self._ado_repository_id_from_payload(payload)
        with session_scope() as session:
            if not self.record_delivery(session, 'ado', delivery_id, event_type):
                logger.info('Ignoring duplicate Azure DevOps delivery %s', delivery_id)
                return
            if not organization or not project_name or not repository_id:
                logger.info(
                    'Azure DevOps webhook missing organization/project/repository context: %s',
                    event_type,
                )
                return
            pair = self.get_repo_pair_by_ado(session, organization, project_name, repository_id)
            if not pair:
                logger.info(
                    'No repo pair configured for Azure DevOps repo %s/%s/%s',
                    organization,
                    project_name,
                    repository_id,
                )
                return
            pair_id = pair.id
            pair_name = pair.name
            ado_org = pair.ado_organization
            ado_project = pair.ado_project
            ado_repo_id = pair.ado_repository_id

        logger.info('Handling Azure DevOps event=%s pair=%s', event_type, pair_name)

        self._dispatch_ado_event(event_type, pair_id, ado_org, ado_project, ado_repo_id, payload)

    def _dispatch_ado_event(
        self,
        event_type: str | None,
        pair_id: int,
        ado_org: str,
        ado_project: str,
        ado_repo_id: str,
        payload: dict[str, Any],
    ) -> None:
        if event_type == 'git.push':
            with session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.reconcile_refs(session, pair)
            return

        if event_type in {'git.pullrequest.created', 'git.pullrequest.updated'}:
            pr_id = int(
                deep_get(payload, 'resource', 'pullRequestId')
                or deep_get(payload, 'resource', 'pullRequest', 'pullRequestId')
            )
            with session_scope() as session:
                if self.consume_echo(session, 'ado', 'pr', str(pr_id)):
                    logger.debug('Ignored Azure DevOps PR echo for %s', pr_id)
                    return
            ado_pr = self.azure.get_pull_request(ado_org, ado_project, ado_repo_id, pr_id)
            with session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_ado_pr_to_github(session, pair, ado_pr)
            return

        if event_type == 'ms.vss-code.git-pullrequest-comment-event':
            # Marker check first: if the inbound comment body still carries our
            # `source: "gh"` marker, this event is just ADO acknowledging our own
            # GH→ADO mirror. Skip it before doing any DB lookups or PR-wide sync.
            # This is race-immune in a way the EchoOperation TTL is not -- the
            # marker is in the comment body itself, not in our local DB state.
            inbound_marker = extract_marker(deep_get(payload, 'resource', 'comment', 'content'))
            if inbound_marker and inbound_marker.get('source') == 'gh':
                logger.debug('Ignored Azure DevOps comment originating from GitHub (marker)')
                return
            thread_id = int(deep_get(payload, 'resource', 'comment', 'threadId') or 0)
            comment_id = int(deep_get(payload, 'resource', 'comment', 'id') or 0)
            with session_scope() as session:
                if thread_id and self.consume_echo(session, 'ado', 'thread', str(thread_id)):
                    logger.debug('Ignored Azure DevOps thread echo for %s', thread_id)
                    return
                if (
                    thread_id
                    and comment_id
                    and self.consume_echo(
                        session, 'ado', 'thread_comment', f'{thread_id}:{comment_id}'
                    )
                ):
                    logger.debug(
                        'Ignored Azure DevOps thread comment echo for %s:%s', thread_id, comment_id
                    )
                    return
            pr_id = int(deep_get(payload, 'resource', 'pullRequest', 'pullRequestId'))
            ado_pr = self.azure.get_pull_request(ado_org, ado_project, ado_repo_id, pr_id)
            with session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                if pair is None:
                    return
                self.sync_ado_pr_to_github(session, pair, ado_pr)
            return

    # ------------------------------------------------------------------
    # Reconciliation
    # ------------------------------------------------------------------
    def reconcile_all(self) -> None:
        # The pair list is read in a brief session so the connection is back in
        # the pool before any per-pair work starts. Each pair then gets its own
        # session via _reconcile_one_pair — this is the load-bearing change that
        # stops the reconcile worker from holding a single connection across the
        # entire pass (which previously starved the webhook path).
        with session_scope() as session:
            self.prune_echoes(session)
            if not self._startup_logged:
                self._log_exhausted_statuses_startup_summary(session)
                self._log_exhausted_ado_pr_statuses_startup_summary(session)
                self._startup_logged = True
            pair_ids = list(
                session.scalars(select(RepoPair.id).where(RepoPair.enabled.is_(True))).all()
            )

        for pair_id in pair_ids:
            try:
                self._reconcile_one_pair(pair_id)
            except (RateLimitedError, AzureRateLimitedError) as exc:
                reset = getattr(exc, 'reset_at_epoch', time.time() + 60)
                logger.warning(
                    'Reconcile cycle bailing out: pair_id=%s rate-limited until %s (sleep %ds, secondary=%s, resource=%s)',
                    pair_id,
                    datetime.fromtimestamp(reset, tz=UTC).isoformat(),
                    max(0, int(reset - time.time())),
                    getattr(exc, 'secondary', False),
                    getattr(exc, 'resource', None),
                )
                return
            except Exception as exc:
                logger.error(
                    'Reconcile failed for pair_id=%s: %s\n%s', pair_id, exc, traceback.format_exc()
                )

    def _reconcile_one_pair(self, pair_id: int) -> None:
        with session_scope() as session:
            pair = session.get(RepoPair, pair_id)
            if not pair or not pair.enabled:
                # Pair was disabled or removed between the snapshot read in
                # reconcile_all and now — silently skip; next cycle re-snapshots.
                return
            self.reconcile_repo_pair(session, pair)

    def reconcile_repo_pair(self, session: Session, pair: RepoPair) -> None:
        self.reconcile_refs(session, pair)

        ado_active = self.azure.list_pull_requests(
            pair.ado_organization, pair.ado_project, pair.ado_repository_id, status='active'
        )

        if self._fingerprint_indicates_clean(session, pair, ado_active):
            logger.debug('Fingerprint clean for %s; skipping full reconcile pass', pair.name)
            return

        seen_active_ids: set[int] = set()
        for ado_pr in ado_active:
            ado_pr_id = int(ado_pr.get('pullRequestId') or 0)
            if ado_pr_id == 0:
                continue
            seen_active_ids.add(ado_pr_id)
            try:
                self._reconcile_one_ado_pr(session, pair, ado_pr)
                session.commit()
            except Exception as exc:
                # Per-PR atomicity via explicit commit/rollback rather than
                # `session.begin_nested()`: the cheap-clean and completed-PR
                # paths use `detached(session)` deeper in the call tree to
                # release the DB connection during HTTP/git work, which is
                # incompatible with an active SAVEPOINT (see database.detached).
                # Idempotent reconciler — partial progress is recovered next cycle.
                session.rollback()
                logger.error('Failed syncing Azure PR %s to GitHub: %s', ado_pr_id, exc)

        stale_threshold = datetime.utcnow() - timedelta(
            seconds=self.settings.completed_pr_safety_seconds
        )
        pending_rows = session.scalars(
            select(PullRequestMap.ado_pull_request_id).where(
                PullRequestMap.repo_pair_id == pair.id,
                or_(PullRequestMap.ado_status.is_(None), PullRequestMap.ado_status == 'active'),
                or_(
                    PullRequestMap.last_synced_at.is_(None),
                    PullRequestMap.last_synced_at < stale_threshold,
                ),
            )
        ).all()
        for ado_pr_id in pending_rows:
            if ado_pr_id in seen_active_ids:
                continue
            try:
                ado_pr = self.azure.get_pull_request(
                    pair.ado_organization, pair.ado_project, pair.ado_repository_id, ado_pr_id
                )
            except Exception as exc:
                logger.warning('Could not fetch stale-active mapped ADO PR %s: %s', ado_pr_id, exc)
                continue
            try:
                self._reconcile_one_ado_pr(session, pair, ado_pr)
                session.commit()
            except Exception as exc:
                session.rollback()
                logger.error(
                    'Failed syncing stale-active Azure PR %s to GitHub: %s', ado_pr_id, exc
                )

        if pair.allow_github_pr_creation:
            installation_id = self.get_installation_id(session, pair)
            gh_prs = self.github.list_pulls(
                installation_id, pair.gh_owner, pair.gh_repo, state='open'
            )
            for gh_pr in gh_prs:
                try:
                    self.sync_github_pr_to_ado(session, pair, gh_pr, skip_refs=True)
                    session.commit()
                except Exception as exc:
                    session.rollback()
                    logger.error(
                        'Failed syncing GitHub PR %s to Azure DevOps: %s', gh_pr.get('number'), exc
                    )

        metadata = dict(pair.metadata_json or {})
        metadata['last_full_pass_at'] = datetime.utcnow().isoformat()
        pair.metadata_json = metadata
        session.add(pair)
        session.flush()

        self._prune_status_mirrors(session, pair, metadata)
        self._prune_ado_pr_status_mirrors(session, pair, metadata)

    def _prune_status_mirrors(
        self, session: Session, pair: RepoPair, metadata: dict[str, Any]
    ) -> None:
        # StatusMirror rows accumulate at ~ active SHAs × distinct contexts. Bound the
        # table by deleting rows older than 90 days that haven't been re-posted (i.e.
        # the PR head SHA has aged out of GitHub's working set). Keep `exhausted_at`
        # rows longer — losing them would re-introduce one wasted POST per SHA.
        # Run at most once per `full_reconcile_interval_seconds` to avoid hammering DB.
        last_prune_raw = metadata.get('last_status_mirror_prune_at')
        now = datetime.utcnow()
        if last_prune_raw:
            try:
                last_prune = datetime.fromisoformat(last_prune_raw)
            except (TypeError, ValueError):
                last_prune = None
            if (
                last_prune is not None
                and (now - last_prune).total_seconds()
                < self.settings.full_reconcile_interval_seconds
            ):
                return

        cutoff = now - timedelta(days=90)
        # synchronize_session=False bypasses SQLAlchemy's in-Python WHERE evaluator;
        # writers set last_posted_at via aware utcnow() while cutoff here is naive,
        # and the evaluator would compare aware-vs-naive on any in-session rows.
        result = session.execute(
            delete(StatusMirror).where(
                StatusMirror.repo_pair_id == pair.id,
                StatusMirror.exhausted_at.is_(None),
                StatusMirror.last_posted_at.is_not(None),
                StatusMirror.last_posted_at < cutoff,
            ),
            execution_options={'synchronize_session': False},
        )
        deleted = result.rowcount or 0
        metadata['last_status_mirror_prune_at'] = now.isoformat()
        pair.metadata_json = dict(metadata)
        session.add(pair)
        session.flush()
        if deleted:
            logger.info('Pruned %d stale status_mirrors row(s) for %s', deleted, pair.name)

    def _prune_ado_pr_status_mirrors(
        self, session: Session, pair: RepoPair, metadata: dict[str, Any]
    ) -> None:
        # AdoPrStatusMirror rows accumulate at ~ active SHAs × distinct (genre, name) per
        # PR. Bound the table by deleting rows older than 90 days that haven't been
        # re-posted (i.e. the PR head SHA has aged out). The PR-wide exhaustion flag lives
        # on PullRequestMap.metadata_json, NOT here, so there is no terminal row to
        # preserve — all aged rows are candidates for prune.
        # Run at most once per `full_reconcile_interval_seconds` to avoid hammering DB.
        last_prune_raw = metadata.get('last_ado_pr_status_mirror_prune_at')
        now = datetime.utcnow()
        if last_prune_raw:
            try:
                last_prune = datetime.fromisoformat(last_prune_raw)
            except (TypeError, ValueError):
                last_prune = None
            if (
                last_prune is not None
                and (now - last_prune).total_seconds()
                < self.settings.full_reconcile_interval_seconds
            ):
                return

        cutoff = now - timedelta(days=90)
        # synchronize_session=False — same reason as the GH-side prune above: avoid the
        # in-Python aware-vs-naive datetime comparison the evaluator would do.
        result = session.execute(
            delete(AdoPrStatusMirror).where(
                AdoPrStatusMirror.repo_pair_id == pair.id,
                AdoPrStatusMirror.last_posted_at.is_not(None),
                AdoPrStatusMirror.last_posted_at < cutoff,
            ),
            execution_options={'synchronize_session': False},
        )
        deleted = result.rowcount or 0
        metadata['last_ado_pr_status_mirror_prune_at'] = now.isoformat()
        pair.metadata_json = dict(metadata)
        session.add(pair)
        session.flush()
        if deleted:
            logger.info('Pruned %d stale ado_pr_status_mirrors row(s) for %s', deleted, pair.name)

    def _fingerprint_indicates_clean(
        self,
        session: Session,
        pair: RepoPair,
        ado_active: list[dict[str, Any]],
    ) -> bool:
        # ADO's `searchCriteria.minTime` cannot filter by `lastUpdatedDate` — its
        # `queryTimeRangeType` enum only offers `Created` (default) and `Closed`. So we can't
        # ask ADO "give me PRs updated since X" at the API level. Instead, we use the active
        # list the caller already fetched (always cheap, paginated) and Python-filter here.
        last_full_pass = _read_last_full_pass(pair)
        if last_full_pass is None:
            return False
        if (
            datetime.utcnow() - last_full_pass
        ).total_seconds() >= self.settings.full_reconcile_interval_seconds:
            return False
        invalidated = (
            session.scalar(
                select(func.count())
                .select_from(PullRequestMap)
                .where(
                    PullRequestMap.repo_pair_id == pair.id,
                    PullRequestMap.last_synced_at.is_(None),
                )
            )
            or 0
        )
        if invalidated > 0:
            return False
        last_seen_max = session.scalar(
            select(func.max(PullRequestMap.last_synced_ado_pr_updated_at)).where(
                PullRequestMap.repo_pair_id == pair.id
            )
        )
        if last_seen_max is None:
            return False
        fresh = [
            pr
            for pr in ado_active
            if (parse_ado_iso(pr.get('lastUpdatedDate')) or datetime.min) > last_seen_max
        ]
        return not fresh

    def _reconcile_one_ado_pr(
        self, session: Session, pair: RepoPair, ado_pr: dict[str, Any]
    ) -> None:
        ado_pr_id = int(ado_pr['pullRequestId'])
        mapping = self.find_pr_map_by_ado(session, pair, ado_pr_id)

        cheap_clean = (
            mapping is not None
            and self.settings.change_detection_enabled
            and mapping.last_synced_head_sha is not None
            and mapping.last_synced_ado_pr_updated_at is not None
            and mapping.last_synced_threads_revision is not None
            and mapping.ado_status is not None
            and mapping.last_synced_head_sha == ado_pr_head_sha(ado_pr)
            and mapping.ado_status == ado_pr_status_name(ado_pr)
            and mapping.last_synced_ado_pr_updated_at
            == parse_ado_iso(ado_pr.get('lastUpdatedDate'))
        )
        if not cheap_clean:
            self.sync_ado_pr_to_github(session, pair, ado_pr, skip_refs=True)
            return

        # Pure HTTP — release the connection while we wait on ADO. Capture the
        # column reads off `pair` first so the detached block doesn't have to
        # touch the (now closed) session.
        ado_org = pair.ado_organization
        ado_project = pair.ado_project
        ado_repo_id = pair.ado_repository_id
        with detached(session):
            threads = self.azure.list_threads(ado_org, ado_project, ado_repo_id, ado_pr_id)
        if should_skip_ado_pr_sync(
            mapping, ado_pr, _max_thread_revision(threads), feature_enabled=True
        ):
            logger.debug('Change-detection clean for ADO PR %s; skipping full sync', ado_pr_id)
            return
        self.sync_ado_pr_to_github(
            session, pair, ado_pr, skip_refs=True, prefetched_threads=threads
        )

    def reconcile_refs(self, session: Session, pair: RepoPair) -> None:
        # The expensive part of this method is `fetch_all` — two `git fetch
        # --prune` subprocesses that can take many seconds against a slow
        # remote. Holding the DB connection across them is what causes the
        # pool to drain under load. We compute the cheap things that need DB
        # (just the installation_id), release the connection during the git
        # work, and reattach for the per-ref state writes.
        installation_id = self.get_installation_id(session, pair)
        with detached(session):
            token = self.github.get_installation_token(installation_id)
            self.git.fetch_all(pair, token)
            ado_refs = self.git.list_all_refs(pair, 'ado')
            gh_refs = self.git.list_all_refs(pair, 'gh')
        ref_names = sorted(set(ado_refs) | set(gh_refs))

        for ref_name in ref_names:
            try:
                self._reconcile_single_ref(
                    session, pair, ref_name, ado_refs.get(ref_name), gh_refs.get(ref_name), token
                )
            except Exception as exc:
                logger.error('Ref reconciliation failed for %s %s: %s', pair.name, ref_name, exc)
                self.upsert_ref_state(
                    session,
                    pair,
                    ref_name,
                    ado_sha=ado_refs.get(ref_name),
                    gh_sha=gh_refs.get(ref_name),
                    divergence_detected=False,
                    last_error=truncate(str(exc), 1000),
                )

    def _reconcile_single_ref(
        self,
        session: Session,
        pair: RepoPair,
        ref_name: str,
        ado_sha: str | None,
        gh_sha: str | None,
        gh_token: str,
    ) -> None:
        patterns = self.get_protected_patterns(pair)
        protected = is_branch_ref(ref_name) and is_protected_ref(ref_name, patterns)
        allow_gh_pushes = pair.allow_github_feature_branch_pushes and not protected

        # Each network-touching git op (push to remote, delete on remote) is
        # wrapped in `detached(session)` so the DB connection returns to the
        # pool while we wait on the network. Local git ops (is_ancestor,
        # get_sha) are CPU-bound and fast — not worth detaching for.
        if ado_sha == gh_sha:
            self.upsert_ref_state(
                session,
                pair,
                ref_name,
                ado_sha=ado_sha,
                gh_sha=gh_sha,
                divergence_detected=False,
                last_error=None,
            )
            return

        # Azure DevOps deleted the ref; mirror delete to GitHub.
        if ado_sha is None and gh_sha is not None:
            with detached(session):
                self.git.delete_ref(pair, 'gh', ref_name, installation_token=gh_token)
            self.upsert_ref_state(
                session,
                pair,
                ref_name,
                ado_sha=None,
                gh_sha=None,
                divergence_detected=False,
                last_error=None,
            )
            return

        # GitHub lacks a ref Azure DevOps has. Azure DevOps is authoritative and never
        # receives destructive operations from this service, so we always mirror
        # ADO -> GitHub here regardless of protection or per-pair allow flags.
        # A snapshot diff cannot tell "GitHub user just deleted the branch" apart from
        # "GitHub never had this branch" (e.g. on a fresh sync), so we refuse to delete
        # on ADO either way.
        if gh_sha is None and ado_sha is not None:
            with detached(session):
                self.git.push_ref(pair, 'ado', 'gh', ref_name, installation_token=gh_token)
                new_gh_sha = self.git.get_sha(pair, 'gh', ref_name) or ado_sha
            self.upsert_ref_state(
                session,
                pair,
                ref_name,
                ado_sha=ado_sha,
                gh_sha=new_gh_sha,
                divergence_detected=False,
                last_error=None,
            )
            return

        if ado_sha and gh_sha:
            if protected:
                if self.git.is_ancestor(pair, gh_sha, ado_sha):
                    with detached(session):
                        self.git.push_ref(pair, 'ado', 'gh', ref_name, installation_token=gh_token)
                    self.upsert_ref_state(
                        session,
                        pair,
                        ref_name,
                        ado_sha=ado_sha,
                        gh_sha=ado_sha,
                        divergence_detected=False,
                        last_error=None,
                    )
                    return
                # Divergence on protected refs is resolved in favor of ADO.
                with detached(session):
                    self.git.push_ref(
                        pair, 'ado', 'gh', ref_name, installation_token=gh_token, force=True
                    )
                self.upsert_ref_state(
                    session,
                    pair,
                    ref_name,
                    ado_sha=ado_sha,
                    gh_sha=ado_sha,
                    divergence_detected=False,
                    last_error='Forced GitHub back to Azure DevOps authoritative state',
                )
                return

            if self.git.is_ancestor(pair, gh_sha, ado_sha):
                with detached(session):
                    self.git.push_ref(pair, 'ado', 'gh', ref_name, installation_token=gh_token)
                self.upsert_ref_state(
                    session,
                    pair,
                    ref_name,
                    ado_sha=ado_sha,
                    gh_sha=ado_sha,
                    divergence_detected=False,
                    last_error=None,
                )
                return
            if allow_gh_pushes and self.git.is_ancestor(pair, ado_sha, gh_sha):
                with detached(session):
                    self.git.push_ref(pair, 'gh', 'ado', ref_name)
                self.upsert_ref_state(
                    session,
                    pair,
                    ref_name,
                    ado_sha=gh_sha,
                    gh_sha=gh_sha,
                    divergence_detected=False,
                    last_error=None,
                )
                return

            self.upsert_ref_state(
                session,
                pair,
                ref_name,
                ado_sha=ado_sha,
                gh_sha=gh_sha,
                divergence_detected=True,
                last_error='Branch histories diverged; manual reconciliation required. Azure DevOps remains authoritative for protected refs.',
            )
            return

    # ------------------------------------------------------------------
    # Azure DevOps -> GitHub sync
    # ------------------------------------------------------------------
    def ado_pr_status_name(self, pr: dict[str, Any]) -> str:
        return ado_pr_status_name(pr)

    def sync_ado_pr_to_github(
        self,
        session: Session,
        pair: RepoPair,
        ado_pr: dict[str, Any],
        *,
        skip_refs: bool = False,
        prefetched_threads: list[dict[str, Any]] | None = None,
    ) -> PullRequestMap | None:
        installation_id = self.get_installation_id(session, pair)
        self.github.get_installation_token(installation_id)
        if not skip_refs:
            self.reconcile_refs(session, pair)

        source_ref = normalize_ref(ado_pr['sourceRefName'])
        target_ref = normalize_ref(ado_pr['targetRefName'])
        source_branch = short_ref(source_ref)
        target_branch = short_ref(target_ref)
        ado_pr_id = int(ado_pr['pullRequestId'])
        mapping = self.find_pr_map_by_ado(session, pair, ado_pr_id)

        # Active ADO PRs can outlive their source branch (ADO allows deleting the branch
        # without auto-abandoning the PR). After `reconcile_refs` above, if the source
        # branch is still missing on the GitHub remote it is missing on Azure DevOps too,
        # so a `POST /pulls` would 422 with `head invalid`. Don't error-loop on a state
        # the engine cannot make progress on without manual data intervention.
        if (
            not mapping
            and is_branch_ref(source_ref)
            and self.git.get_sha(pair, 'gh', source_ref) is None
        ):
            logger.warning(
                'Skipping Azure PR %s -> GitHub create for %s: source branch %s is missing on Azure DevOps '
                '(deleted on ADO while the PR remained active). Restore the branch on Azure DevOps to resume sync.',
                ado_pr_id,
                pair.name,
                source_branch,
            )
            return None

        if not mapping:
            existing = self._find_existing_gh_pull(
                installation_id, pair, source_branch, target_branch
            )
            if existing is not None:
                mapping = self.get_or_create_pr_map(
                    session,
                    pair,
                    ado_pull_request_id=ado_pr_id,
                    gh_pull_number=int(existing['number']),
                    source_ref=source_ref,
                    target_ref=target_ref,
                    origin='ado',
                )
                logger.info(
                    'Linked Azure PR %s to existing GitHub PR #%s (%s -> %s)',
                    ado_pr_id,
                    existing['number'],
                    source_branch,
                    target_branch,
                )
            else:
                created = self.github.create_pull(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    title=ado_pr.get('title') or f'Azure DevOps PR {ado_pr_id}',
                    head=source_branch,
                    base=target_branch,
                    body=render_pr_body_from_ado(ado_pr, pair.id),
                    draft=bool(ado_pr.get('isDraft')),
                )
                mapping = self.get_or_create_pr_map(
                    session,
                    pair,
                    ado_pull_request_id=ado_pr_id,
                    gh_pull_number=int(created['number']),
                    source_ref=source_ref,
                    target_ref=target_ref,
                    origin='ado',
                )
            self.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='pr',
                resource_key=str(mapping.gh_pull_number),
                repo_pair_id=pair.id,
            )
        else:
            gh_pr = self.github.get_pull(
                installation_id, pair.gh_owner, pair.gh_repo, mapping.gh_pull_number
            )
            current_base = (gh_pr.get('base') or {}).get('ref')
            # Content-only update here. State transitions are handled by the dedicated `status_name` branches below
            # so we do not 422 on reopen attempts when the head branch has been deleted.
            new_title = ado_pr.get('title') or gh_pr.get('title')
            new_body = render_pr_body_from_ado(ado_pr, pair.id)
            # Idempotency: only PATCH fields that actually differ. This stops
            # gratuitous reconciler-tick PATCHes (which otherwise bounce a
            # `pull_request` webhook back at us, eaten by the echo TTL but
            # wasteful) and -- combined with the one-way description policy --
            # is what prevents the stacked-preamble loop from re-emerging.
            update_fields: dict[str, Any] = {}
            if new_title is not None and new_title != gh_pr.get('title'):
                update_fields['title'] = new_title
            if new_body != (gh_pr.get('body') or ''):
                update_fields['body'] = new_body
            # GitHub rejects base changes on closed PRs. Only send `base` when it actually differs and the PR is open.
            if target_branch and target_branch != current_base and gh_pr.get('state') != 'closed':
                update_fields['base'] = target_branch
            if update_fields:
                gh_pr = self.github.update_pull(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    mapping.gh_pull_number,
                    **update_fields,
                )
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='pr',
                    resource_key=str(mapping.gh_pull_number),
                    repo_pair_id=pair.id,
                )

        mapping.source_ref = source_ref
        mapping.target_ref = target_ref
        mapping.ado_status = self.ado_pr_status_name(ado_pr)
        mapping.last_synced_head_sha = ado_pr_head_sha(ado_pr)
        mapping.last_synced_ado_pr_updated_at = parse_ado_iso(ado_pr.get('lastUpdatedDate'))
        mapping.last_synced_at = datetime.utcnow()
        mapping.completed_merge_strategy = merge_strategy_from_pr(ado_pr)
        session.add(mapping)
        session.flush()

        gh_pr = self.github.get_pull(
            installation_id, pair.gh_owner, pair.gh_repo, mapping.gh_pull_number
        )

        # Draft state cannot be toggled via REST PATCH on GitHub; the `draft` field is only
        # honored on create. Use the GraphQL mutations to converge the mirror to ADO's
        # `isDraft`. Closed PRs reject either mutation, so gate on state=='open'.
        ado_is_draft = bool(ado_pr.get('isDraft'))
        gh_is_draft = bool(gh_pr.get('draft'))
        gh_node_id = gh_pr.get('node_id')
        if ado_is_draft != gh_is_draft and gh_pr.get('state') == 'open' and gh_node_id:
            try:
                if ado_is_draft:
                    self.github.convert_pull_to_draft(installation_id, gh_node_id)
                else:
                    self.github.mark_pull_ready_for_review(installation_id, gh_node_id)
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='pr',
                    resource_key=str(mapping.gh_pull_number),
                    repo_pair_id=pair.id,
                )
                gh_pr = self.github.get_pull(
                    installation_id, pair.gh_owner, pair.gh_repo, mapping.gh_pull_number
                )
            except Exception as exc:
                logger.warning(
                    'Could not sync draft state for GitHub PR #%s (ADO isDraft=%s, GH draft=%s): %s',
                    mapping.gh_pull_number,
                    ado_is_draft,
                    gh_is_draft,
                    exc,
                )

        # Requested reviewers on GitHub for mapped users.
        gh_reviewers: list[str] = []
        for reviewer in ado_pr.get('reviewers') or []:
            user_map = self.find_user_mapping_by_ado(
                session,
                pair,
                ado_user_id=reviewer.get('id'),
                ado_unique_name=reviewer.get('uniqueName'),
            )
            if user_map and user_map.gh_login:
                gh_reviewers.append(user_map.gh_login)
        if gh_reviewers:
            try:
                self.github.request_reviewers(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    mapping.gh_pull_number,
                    reviewers=sorted(set(gh_reviewers)),
                )
            except Exception as exc:
                logger.warning(
                    'Could not request reviewers on GitHub for PR %s: %s',
                    mapping.gh_pull_number,
                    exc,
                )

        self.sync_ado_threads_to_github(
            session, pair, mapping, ado_pr, prefetched_threads=prefetched_threads
        )
        self.sync_ado_statuses_to_github(session, pair, mapping, ado_pr)
        self.sync_github_statuses_to_ado(session, pair, mapping, gh_pr)

        status_name = self.ado_pr_status_name(ado_pr)
        if status_name == 'completed':
            self.reconcile_refs(session, pair)
            merge_strategy = merge_strategy_from_pr(ado_pr) or 'noFastForward'
            gh_pr = self.github.get_pull(
                installation_id, pair.gh_owner, pair.gh_repo, mapping.gh_pull_number
            )
            if (
                merge_strategy in {'squash', 'rebase', 'rebaseMerge'}
                and gh_pr.get('state') != 'closed'
            ):
                body = (
                    f'Azure DevOps completed this PR authoritatively using merge strategy `{merge_strategy}`. '
                    'GitHub cannot represent this as a native merged PR without altering Git history, so the mirrored PR is being closed here.'
                )
                body = render_comment_from_ado(
                    {
                        'id': -1,
                        'content': body,
                        'author': {'displayName': 'Azure DevOps Sync'},
                        'createdDate': utcnow().isoformat(),
                    },
                    pair.id,
                    ado_pr_id,
                    0,
                    {'type': 'completion-note'},
                )
                comment = self.github.create_issue_comment(
                    installation_id, pair.gh_owner, pair.gh_repo, mapping.gh_pull_number, body
                )
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='issue_comment',
                    resource_key=str(comment['id']),
                    repo_pair_id=pair.id,
                )
                self.github.update_pull(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    mapping.gh_pull_number,
                    state='closed',
                )
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='pr',
                    resource_key=str(mapping.gh_pull_number),
                    repo_pair_id=pair.id,
                )
            elif merge_strategy == 'noFastForward':
                # GitHub can often detect indirect merge after authoritative ref sync.
                logger.info(
                    'ADO PR %s completed with noFastForward; allowing GitHub to infer merged state from mirrored refs',
                    ado_pr_id,
                )
        elif status_name == 'abandoned':
            if gh_pr.get('state') != 'closed':
                try:
                    self.github.update_pull(
                        installation_id,
                        pair.gh_owner,
                        pair.gh_repo,
                        mapping.gh_pull_number,
                        state='closed',
                    )
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='pr',
                        resource_key=str(mapping.gh_pull_number),
                        repo_pair_id=pair.id,
                    )
                except Exception as exc:
                    logger.warning(
                        'Could not close GitHub PR #%s for abandoned ADO PR %s: %s',
                        mapping.gh_pull_number,
                        ado_pr_id,
                        exc,
                    )
        elif (
            status_name == 'active'
            and gh_pr.get('state') == 'closed'
            and not gh_pr.get('merged_at')
        ):
            try:
                self.github.update_pull(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    mapping.gh_pull_number,
                    state='open',
                )
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='pr',
                    resource_key=str(mapping.gh_pull_number),
                    repo_pair_id=pair.id,
                )
            except Exception as exc:
                logger.warning(
                    'Could not reopen GitHub PR #%s for active ADO PR %s (head branch likely deleted): %s',
                    mapping.gh_pull_number,
                    ado_pr_id,
                    exc,
                )

        return mapping

    def sync_ado_threads_to_github(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        ado_pr: dict[str, Any],
        *,
        prefetched_threads: list[dict[str, Any]] | None = None,
    ) -> None:
        installation_id = self.get_installation_id(session, pair)
        if prefetched_threads is not None:
            threads = prefetched_threads
        else:
            # Pure HTTP call — release the DB connection while we wait on ADO.
            ado_org = pair.ado_organization
            ado_project = pair.ado_project
            ado_repo_id = pair.ado_repository_id
            pr_id = pr_map.ado_pull_request_id
            with detached(session):
                threads = self.azure.list_threads(ado_org, ado_project, ado_repo_id, pr_id)
        for thread in threads:
            self.sync_ado_thread_to_github(session, pair, pr_map, ado_pr, thread, installation_id)
        pr_map.last_synced_threads_revision = _max_thread_revision(threads)
        session.add(pr_map)
        session.flush()

    def _ado_thread_kind(self, thread: dict[str, Any]) -> str:
        return 'file' if (thread.get('threadContext') or {}).get('filePath') else 'general'

    def _ado_thread_root_comment(self, thread: dict[str, Any]) -> dict[str, Any] | None:
        comments = sorted(thread.get('comments') or [], key=lambda item: item.get('id', 0))
        for comment in comments:
            if comment.get('isDeleted'):
                continue
            return comment
        return None

    def _ado_thread_resolution_status(self, thread: dict[str, Any]) -> bool:
        return ado_status_name_to_thread_resolution(thread.get('status'))

    def sync_ado_thread_to_github(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        ado_pr: dict[str, Any],
        thread: dict[str, Any],
        installation_id: int,
    ) -> None:
        thread_id = int(thread['id'])
        thread_kind = self._ado_thread_kind(thread)
        thread_map = self.get_or_create_thread_map(session, pair, pr_map, thread_id, thread_kind)

        # Skip echo for GitHub-origin review summary threads already represented natively in GitHub.
        if thread_kind == 'general' and thread_map.gh_review_id:
            return

        if thread_kind == 'general':
            self._sync_ado_general_thread_to_github(
                session, pair, pr_map, thread_map, thread, installation_id
            )
            return
        self._sync_ado_file_thread_to_github(
            session, pair, pr_map, thread_map, thread, installation_id, ado_pr
        )

    def _sync_ado_general_thread_to_github(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        thread_map: ThreadMap,
        thread: dict[str, Any],
        installation_id: int,
    ) -> None:
        body = render_ado_general_thread_transcript(thread, pair.id, pr_map.ado_pull_request_id)
        # Empty body means every non-deleted comment in the thread was something we
        # ourselves mirrored from GitHub. Re-posting it would duplicate the user's
        # own GH comment as an "ADO thread mirror" transcript. Skip silently.
        if not body:
            return
        if not thread_map.gh_issue_comment_id:
            comment = self.github.create_issue_comment(
                installation_id, pair.gh_owner, pair.gh_repo, pr_map.gh_pull_number, body
            )
            thread_map.gh_issue_comment_id = int(comment['id'])
            session.add(thread_map)
            session.flush()
            self.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='issue_comment',
                resource_key=str(comment['id']),
                repo_pair_id=pair.id,
            )
        else:
            self.github.update_issue_comment(
                installation_id, pair.gh_owner, pair.gh_repo, thread_map.gh_issue_comment_id, body
            )
            self.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='issue_comment',
                resource_key=str(thread_map.gh_issue_comment_id),
                repo_pair_id=pair.id,
            )

    def _sync_ado_file_thread_to_github(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        thread_map: ThreadMap,
        thread: dict[str, Any],
        installation_id: int,
        ado_pr: dict[str, Any],
    ) -> None:
        root = self._ado_thread_root_comment(thread)
        if not root:
            return
        pr_head_sha = self._ado_pr_head_sha(ado_pr) or pr_map.last_synced_head_sha
        thread_context = thread.get('threadContext') or {}
        file_path = strip_leading_slash(thread_context.get('filePath') or '')
        line = deep_get(thread_context, 'rightFileStart', 'line') or deep_get(
            thread_context, 'leftFileStart', 'line'
        )
        side = 'RIGHT' if deep_get(thread_context, 'rightFileStart', 'line') else 'LEFT'

        # Create or update root comment.
        thread_metadata = thread_map.metadata_json or {}
        gh_origin_root = bool(thread_metadata.get('gh_origin_root'))
        # Once we have proven the file-position attempt is impossible for this thread (e.g. because the
        # commit isn't part of the PR's diff), we persist the decision so we don't spam the warning every cycle.
        use_issue_comment_only = bool(thread_metadata.get('use_issue_comment_only'))

        if (
            not thread_map.gh_review_comment_id
            and file_path
            and line
            and pr_head_sha
            and not use_issue_comment_only
        ):
            try:
                created = self.github.create_review_comment(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    pr_map.gh_pull_number,
                    body=render_comment_from_ado(
                        root,
                        pair.id,
                        pr_map.ado_pull_request_id,
                        thread_map.ado_thread_id,
                        {'type': 'file-root'},
                    ),
                    commit_id=pr_head_sha,
                    path=file_path,
                    line=int(line),
                    side=side,
                )
                thread_map.gh_review_comment_id = int(created['id'])
                session.add(thread_map)
                session.flush()
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='review_comment',
                    resource_key=str(created['id']),
                    repo_pair_id=pair.id,
                )
                thread_info = self.github.find_review_thread_by_root_comment(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    pr_map.gh_pull_number,
                    int(created['id']),
                )
                if thread_info:
                    thread_map.gh_review_thread_node_id = thread_info.get('id')
                    session.add(thread_map)
                    session.flush()
            except Exception as exc:
                logger.warning(
                    'Falling back to issue comment mirror for ADO file thread %s: %s',
                    thread_map.ado_thread_id,
                    exc,
                )
                thread_map.metadata_json = {
                    **(thread_map.metadata_json or {}),
                    'use_issue_comment_only': True,
                }
                body = render_file_thread_fallback_comment(
                    thread, pair.id, pr_map.ado_pull_request_id
                )
                if not thread_map.gh_issue_comment_id:
                    comment = self.github.create_issue_comment(
                        installation_id, pair.gh_owner, pair.gh_repo, pr_map.gh_pull_number, body
                    )
                    thread_map.gh_issue_comment_id = int(comment['id'])
                    session.add(thread_map)
                    session.flush()
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='issue_comment',
                        resource_key=str(comment['id']),
                        repo_pair_id=pair.id,
                    )
                else:
                    self.github.update_issue_comment(
                        installation_id,
                        pair.gh_owner,
                        pair.gh_repo,
                        thread_map.gh_issue_comment_id,
                        body,
                    )
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='issue_comment',
                        resource_key=str(thread_map.gh_issue_comment_id),
                        repo_pair_id=pair.id,
                    )
                session.add(thread_map)
                session.flush()
                return

        if thread_map.gh_issue_comment_id and not thread_map.gh_review_comment_id:
            body = render_file_thread_fallback_comment(thread, pair.id, pr_map.ado_pull_request_id)
            self.github.update_issue_comment(
                installation_id, pair.gh_owner, pair.gh_repo, thread_map.gh_issue_comment_id, body
            )
            self.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='issue_comment',
                resource_key=str(thread_map.gh_issue_comment_id),
                repo_pair_id=pair.id,
            )
            return

        # Update root comment if it already exists.
        if thread_map.gh_review_comment_id:
            body = render_comment_from_ado(
                root,
                pair.id,
                pr_map.ado_pull_request_id,
                thread_map.ado_thread_id,
                {'type': 'file-root'},
            )
            if not gh_origin_root:
                self.github.update_review_comment(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    thread_map.gh_review_comment_id,
                    body,
                )
                self.record_echo(
                    session,
                    source_system='ado',
                    target_system='gh',
                    category='review_comment',
                    resource_key=str(thread_map.gh_review_comment_id),
                    repo_pair_id=pair.id,
                )
            if not thread_map.gh_review_thread_node_id:
                thread_info = self.github.find_review_thread_by_root_comment(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    pr_map.gh_pull_number,
                    thread_map.gh_review_comment_id,
                )
                if thread_info:
                    thread_map.gh_review_thread_node_id = thread_info.get('id')
                    session.add(thread_map)
                    session.flush()

            # Mirror replies.
            root_ado_comment_id = int(root['id'])
            for comment in sorted(thread.get('comments') or [], key=lambda item: item.get('id', 0)):
                if int(comment.get('id', 0)) == root_ado_comment_id:
                    continue
                comment_map = self.get_comment_map_by_ado(
                    session, pair, int(comment['id']), thread_map_id=thread_map.id
                )
                body = render_comment_from_ado(
                    comment,
                    pair.id,
                    pr_map.ado_pull_request_id,
                    thread_map.ado_thread_id,
                    {'type': 'file-reply'},
                )
                if comment.get('isDeleted'):
                    if comment_map and not (comment_map.metadata_json or {}).get('gh_origin'):
                        try:
                            self.github.delete_review_comment(
                                installation_id,
                                pair.gh_owner,
                                pair.gh_repo,
                                comment_map.gh_comment_id,
                            )
                        finally:
                            self.record_echo(
                                session,
                                source_system='ado',
                                target_system='gh',
                                category='review_comment',
                                resource_key=str(comment_map.gh_comment_id),
                                repo_pair_id=pair.id,
                            )
                    continue
                if not comment_map:
                    created = self.github.create_review_comment(
                        installation_id,
                        pair.gh_owner,
                        pair.gh_repo,
                        pr_map.gh_pull_number,
                        body=body,
                        in_reply_to=thread_map.gh_review_comment_id,
                    )
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='review_comment',
                        resource_key=str(created['id']),
                        repo_pair_id=pair.id,
                    )
                    comment_map = CommentMap(
                        repo_pair_id=pair.id,
                        thread_map_id=thread_map.id,
                        ado_comment_id=int(comment['id']),
                        gh_comment_id=int(created['id']),
                        gh_comment_type='review',
                        is_root=False,
                        parent_ado_comment_id=int(
                            comment.get('parentCommentId') or root_ado_comment_id
                        ),
                        parent_gh_comment_id=thread_map.gh_review_comment_id,
                    )
                    session.add(comment_map)
                    session.flush()
                else:
                    if not (comment_map.metadata_json or {}).get('gh_origin'):
                        self.github.update_review_comment(
                            installation_id,
                            pair.gh_owner,
                            pair.gh_repo,
                            comment_map.gh_comment_id,
                            body,
                        )
                        self.record_echo(
                            session,
                            source_system='ado',
                            target_system='gh',
                            category='review_comment',
                            resource_key=str(comment_map.gh_comment_id),
                            repo_pair_id=pair.id,
                        )

            if thread_map.gh_review_thread_node_id:
                should_resolve = self._ado_thread_resolution_status(thread)
                try:
                    self.github.resolve_review_thread(
                        installation_id, thread_map.gh_review_thread_node_id, should_resolve
                    )
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='review_thread',
                        resource_key=str(thread_map.gh_review_thread_node_id),
                        repo_pair_id=pair.id,
                    )
                except Exception as exc:
                    logger.warning(
                        'Unable to set GitHub review thread resolution for thread %s: %s',
                        thread_map.ado_thread_id,
                        exc,
                    )
                    # If the GitHub review thread no longer exists (PR/branch deleted), forget the stale node id
                    # so we don't keep retrying the same impossible operation every reconcile cycle.
                    if 'NOT_FOUND' in str(exc):
                        thread_map.gh_review_thread_node_id = None
                        session.add(thread_map)
                        session.flush()

    def sync_ado_statuses_to_github(
        self, session: Session, pair: RepoPair, pr_map: PullRequestMap, ado_pr: dict[str, Any]
    ) -> None:
        if not self.settings.sync_pr_statuses:
            return
        installation_id = self.get_installation_id(session, pair)
        head_sha = self._ado_pr_head_sha(ado_pr) or pr_map.last_synced_head_sha
        if not head_sha:
            return

        # Skip status posts for SHAs we have already proven are not reachable on GitHub
        # (typically because the PR's head branch was deleted and the commit was garbage-collected).
        # Recorded once on the first 422 below; reset implicitly when head_sha changes.
        pr_metadata = pr_map.metadata_json or {}
        if pr_metadata.get('dead_head_sha') == head_sha:
            return

        def _mark_dead_sha() -> None:
            pr_map.metadata_json = {**(pr_map.metadata_json or {}), 'dead_head_sha': head_sha}
            session.add(pr_map)
            session.flush()

        def _post_with_dedup(
            gh_context: str,
            state: str,
            description: str | None,
            target_url: str | None,
        ) -> bool:
            # Returns True on benign continue (skip / handled), False if the caller
            # must abort the whole loop because the head SHA is dead on GitHub.
            mirror = self._get_status_mirror(session, pair, head_sha, gh_context)
            if mirror is not None and mirror.exhausted_at is not None:
                self._log_status_once(
                    head_sha,
                    gh_context,
                    'GitHub 1000-status cap reached; suppressing further updates',
                )
                return True
            if (
                mirror is not None
                and mirror.last_state == state
                and mirror.last_description == description
                and mirror.last_target_url == target_url
            ):
                return True
            try:
                self.github.create_commit_status(
                    installation_id,
                    pair.gh_owner,
                    pair.gh_repo,
                    head_sha,
                    state=state,
                    context=gh_context,
                    description=description,
                    target_url=target_url,
                )
            except GitHubError as exc:
                msg = str(exc)
                if 'maximum number of statuses' in msg.lower():
                    self._mark_status_exhausted(session, pair, head_sha, gh_context, mirror)
                    self._log_status_once(
                        head_sha,
                        gh_context,
                        'GitHub 1000-status cap reached; future updates suppressed',
                    )
                    return True
                if 'No commit found' in msg:
                    _mark_dead_sha()
                    return False
                logger.warning(
                    'Could not post ADO status %s for PR %s on SHA %s: %s',
                    gh_context,
                    pr_map.ado_pull_request_id,
                    head_sha,
                    exc,
                )
                # Don't update mirror on transient errors so the next cycle retries.
                return True
            except Exception as exc:
                logger.warning(
                    'Could not post ADO status %s for PR %s on SHA %s: %s',
                    gh_context,
                    pr_map.ado_pull_request_id,
                    head_sha,
                    exc,
                )
                return True
            self._upsert_status_mirror(
                session,
                pair,
                head_sha,
                gh_context,
                state=state,
                description=description,
                target_url=target_url,
            )
            self.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='status',
                resource_key=f'{pair.gh_owner}/{pair.gh_repo}/{head_sha}/{gh_context}',
                repo_pair_id=pair.id,
            )
            return True

        # Reviewer votes as GitHub commit statuses.
        for reviewer in ado_pr.get('reviewers') or []:
            actor = (
                reviewer.get('uniqueName')
                or reviewer.get('displayName')
                or reviewer.get('id')
                or 'reviewer'
            )
            state, description = map_ado_vote_to_github_status(int(reviewer.get('vote') or 0))
            gh_context = f'ado-review/{sanitize_context_component(str(actor))}'
            if not _post_with_dedup(gh_context, state, description, None):
                return

        # Native Azure DevOps PR statuses.
        #
        # ADO's `GET /pullRequests/{id}/statuses` returns the full *history* of every
        # POSTed status — one row per CI transition, not one row per (genre, name).
        # ADO does not expose a "latest-only" parameter. Walking the history and
        # posting each row to GitHub burns through the hard 1000-statuses-per-(SHA,
        # context) cap quickly, because the mirror dedup in `_post_with_dedup`
        # compares only against the previous write within this loop, not against
        # GitHub's current state — so each successive historical row appears
        # "different" and trips a fresh create_commit_status.
        #
        # Collapse to one row per sanitized GH context up front, picking max `id`
        # (per-PR monotonic integer assigned at POST time — durable across response
        # ordering, unlike `creationDate` whose ISO 8601 lex-compare is fragile).
        statuses = self.azure.list_pr_statuses(
            pair.ado_organization,
            pair.ado_project,
            pair.ado_repository_id,
            pr_map.ado_pull_request_id,
        )
        latest_by_context: dict[str, dict[str, Any]] = {}
        for status in statuses:
            context = status.get('context') or {}
            genre = context.get('genre') or 'ado'
            name = context.get('name') or 'status'
            if genre == 'github-sync':
                continue
            gh_context = (
                f'ado-status/{sanitize_context_component(genre)}/{sanitize_context_component(name)}'
            )
            incumbent = latest_by_context.get(gh_context)
            if incumbent is None or int(status.get('id') or 0) > int(incumbent.get('id') or 0):
                latest_by_context[gh_context] = status

        for gh_context, status in latest_by_context.items():
            if not _post_with_dedup(
                gh_context,
                map_ado_status_to_github_state(status.get('state') or 'pending'),
                truncate(status.get('description') or '', 140),
                status.get('targetUrl'),
            ):
                return

    def _ado_pr_head_sha(self, ado_pr: dict[str, Any]) -> str | None:
        return ado_pr_head_sha(ado_pr)

    # ------------------------------------------------------------------
    # GitHub -> Azure DevOps sync
    # ------------------------------------------------------------------
    def sync_github_pr_to_ado(
        self,
        session: Session,
        pair: RepoPair,
        gh_pr: dict[str, Any],
        *,
        skip_refs: bool = False,
    ) -> PullRequestMap:
        if deep_get(gh_pr, 'head', 'repo', 'full_name') not in {
            None,
            f'{pair.gh_owner}/{pair.gh_repo}',
        }:
            raise RuntimeError(
                'Fork-based pull requests are not supported by this reference implementation'
            )

        if not skip_refs:
            self.reconcile_refs(session, pair)
        number = int(gh_pr['number'])
        source_ref = normalize_ref(deep_get(gh_pr, 'head', 'ref'))
        target_ref = normalize_ref(deep_get(gh_pr, 'base', 'ref'))

        mapping = self.find_pr_map_by_gh(session, pair, number)
        ado_pr = None
        if mapping:
            ado_pr = self.azure.get_pull_request(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                mapping.ado_pull_request_id,
            )

        if not mapping:
            if not pair.allow_github_pr_creation:
                raise RuntimeError('GitHub PR creation is disabled for this repo pair')
            # Ensure the source ref has been mirrored to Azure DevOps if allowed.
            source_is_protected = is_protected_ref(source_ref, self.get_protected_patterns(pair))
            if source_is_protected or not pair.allow_github_feature_branch_pushes:
                raise RuntimeError('GitHub source branch pushes are not allowed for this ref')

            reviewers: list[dict[str, Any]] = []
            for reviewer in gh_pr.get('requested_reviewers') or []:
                mapping_user = self.find_user_mapping_by_gh(session, pair, reviewer.get('login'))
                if mapping_user and mapping_user.ado_user_id:
                    reviewers.append({'id': mapping_user.ado_user_id})
            # One-time verbatim seed of the description from GitHub at creation
            # only. Description sync is one-way ADO→GH after this; we never
            # write GH body changes back to ADO. ADO is authoritative for the
            # description from this point on.
            created = self.azure.create_pull_request(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                source_ref_name=source_ref,
                target_ref_name=target_ref,
                title=gh_pr.get('title') or f'GitHub PR {number}',
                description=gh_pr.get('body') or '',
                reviewers=reviewers,
                supports_iterations=True,
                is_draft=bool(gh_pr.get('draft')),
            )
            mapping = self.get_or_create_pr_map(
                session,
                pair,
                ado_pull_request_id=int(created['pullRequestId']),
                gh_pull_number=number,
                source_ref=source_ref,
                target_ref=target_ref,
                origin='gh',
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='pr',
                resource_key=str(mapping.ado_pull_request_id),
                repo_pair_id=pair.id,
            )
            ado_pr = created
        else:
            status_name = self.ado_pr_status_name(ado_pr or {})
            if status_name == 'active':
                # Description is intentionally omitted: GH→ADO description
                # sync is disabled (ADO is authoritative for descriptions).
                # Title stays bidirectional; base/target may shift.
                fields: dict[str, Any] = {
                    'title': gh_pr.get('title'),
                }
                if deep_get(gh_pr, 'base', 'ref') and target_ref != mapping.target_ref:
                    fields['targetRefName'] = target_ref
                ado_pr = self.azure.update_pull_request(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    mapping.ado_pull_request_id,
                    **fields,
                )
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='pr',
                    resource_key=str(mapping.ado_pull_request_id),
                    repo_pair_id=pair.id,
                )

        mapping.source_ref = source_ref
        mapping.target_ref = target_ref
        mapping.gh_state = gh_pr.get('state')
        mapping.last_synced_head_sha = deep_get(gh_pr, 'head', 'sha')
        session.add(mapping)
        session.flush()

        # Requested reviewers -> Azure reviewers.
        for reviewer in gh_pr.get('requested_reviewers') or []:
            user_map = self.find_user_mapping_by_gh(session, pair, reviewer.get('login'))
            if user_map and user_map.ado_user_id:
                try:
                    self.azure.add_or_update_reviewer(
                        pair.ado_organization,
                        pair.ado_project,
                        pair.ado_repository_id,
                        mapping.ado_pull_request_id,
                        user_map.ado_user_id,
                        vote=0,
                    )
                except Exception as exc:
                    logger.warning(
                        'Unable to mirror requested reviewer %s to Azure DevOps: %s',
                        reviewer.get('login'),
                        exc,
                    )

        # State handling.
        if gh_pr.get('merged') and not pair.allow_github_merge_to_ado:
            logger.warning(
                'GitHub PR %s was merged even though Azure DevOps is authoritative; protected branch policy should prevent this',
                gh_pr.get('number'),
            )
        elif gh_pr.get('state') == 'closed' and not gh_pr.get('merged'):
            if pair.allow_github_close_to_ado:
                self.azure.update_pull_request(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    mapping.ado_pull_request_id,
                    status='abandoned',
                )
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='pr',
                    resource_key=str(mapping.ado_pull_request_id),
                    repo_pair_id=pair.id,
                )
            else:
                # ADO is authoritative; reopen the mirror later from ADO if still active.
                ado_pr = self.azure.get_pull_request(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    mapping.ado_pull_request_id,
                )
                if self.ado_pr_status_name(ado_pr) == 'active':
                    installation_id = self.get_installation_id(session, pair)
                    self.github.update_pull(
                        installation_id, pair.gh_owner, pair.gh_repo, number, state='open'
                    )
                    self.record_echo(
                        session,
                        source_system='ado',
                        target_system='gh',
                        category='pr',
                        resource_key=str(number),
                        repo_pair_id=pair.id,
                    )

        self.sync_github_statuses_to_ado(session, pair, mapping, gh_pr)
        return mapping

    def sync_github_issue_comment_to_ado(
        self, session: Session, pair: RepoPair, payload: dict[str, Any]
    ) -> None:
        action = payload.get('action')
        comment = payload.get('comment') or {}
        issue = payload.get('issue') or {}
        number = int(issue['number'])
        marker = extract_marker(comment.get('body'))
        if marker:
            return
        if (
            self.settings.github_bot_login
            and deep_get(comment, 'user', 'login') == self.settings.github_bot_login
        ):
            return

        pr_map = self.find_pr_map_by_gh(session, pair, number)
        if not pr_map:
            gh_pr = self.github.get_pull(
                self.get_installation_id(session, pair), pair.gh_owner, pair.gh_repo, number
            )
            pr_map = self.sync_github_pr_to_ado(session, pair, gh_pr)

        command = parse_ado_thread_command(comment.get('body'))
        if command:
            self._apply_github_command_to_ado_thread(session, pair, pr_map, comment, command)
            return

        comment_map = self.get_comment_map_by_gh(session, pair, int(comment['id']), 'issue')
        if action == 'deleted':
            if comment_map:
                # ADO is authoritative and never receives deletes -- mirror the GitHub
                # delete as a tombstone update on the ADO comment instead.
                self.azure.update_thread_comment(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    pr_map.ado_pull_request_id,
                    comment_map.thread_map.ado_thread_id,
                    comment_map.ado_comment_id,
                    content='[deleted on GitHub]',
                )
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='thread_comment',
                    resource_key=f'{comment_map.thread_map.ado_thread_id}:{comment_map.ado_comment_id}',
                    repo_pair_id=pair.id,
                )
            return

        content = render_comment_from_github(
            comment, pair.id, pr_map.gh_pull_number, {'type': 'general-root'}
        )
        if not comment_map:
            created_thread = self.azure.create_thread(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                {
                    'comments': [{'content': content, 'commentType': 1}],
                    'status': ADO_THREAD_STATUS_ACTIVE,
                },
            )
            thread_map = self.get_or_create_thread_map(
                session, pair, pr_map, int(created_thread['id']), 'general'
            )
            root_comment = (
                self._ado_thread_root_comment(created_thread)
                or (created_thread.get('comments') or [])[0]
            )
            thread_map.metadata_json = {
                **(thread_map.metadata_json or {}),
                'gh_origin_root_issue_comment_id': int(comment['id']),
            }
            session.add(thread_map)
            session.flush()
            session.add(
                CommentMap(
                    repo_pair_id=pair.id,
                    thread_map_id=thread_map.id,
                    ado_comment_id=int(root_comment['id']),
                    gh_comment_id=int(comment['id']),
                    gh_comment_type='issue',
                    is_root=True,
                )
            )
            session.flush()
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread',
                resource_key=str(created_thread['id']),
                repo_pair_id=pair.id,
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread_comment',
                resource_key=f"{created_thread['id']}:{root_comment['id']}",
                repo_pair_id=pair.id,
            )
        else:
            self.azure.update_thread_comment(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                comment_map.thread_map.ado_thread_id,
                comment_map.ado_comment_id,
                content=content,
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread_comment',
                resource_key=f"{comment_map.thread_map.ado_thread_id}:{comment_map.ado_comment_id}",
                repo_pair_id=pair.id,
            )

    def _apply_github_command_to_ado_thread(
        self,
        session: Session,
        pair: RepoPair,
        pr_map: PullRequestMap,
        gh_comment: dict[str, Any],
        command: Command,
    ) -> None:
        thread = self.azure.get_thread(
            pair.ado_organization,
            pair.ado_project,
            pair.ado_repository_id,
            pr_map.ado_pull_request_id,
            command.thread_id,
        )
        if command.name == 'reply':
            if not command.body.strip():
                return
            root = self._ado_thread_root_comment(thread)
            parent = int(root['id']) if root else None
            created = self.azure.create_thread_comment(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                command.thread_id,
                content=render_comment_from_github(
                    gh_comment, pair.id, pr_map.gh_pull_number, {'type': 'command-reply'}
                ),
                parent_comment_id=parent,
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread_comment',
                resource_key=f'{command.thread_id}:{created["id"]}',
                repo_pair_id=pair.id,
            )
        elif command.name == 'resolve':
            status = (
                ADO_THREAD_STATUS_FIXED
                if self._ado_thread_kind(thread) == 'file'
                else ADO_THREAD_STATUS_CLOSED
            )
            self.azure.update_thread(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                command.thread_id,
                {'status': status},
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread',
                resource_key=str(command.thread_id),
                repo_pair_id=pair.id,
            )
        elif command.name == 'reopen':
            self.azure.update_thread(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                command.thread_id,
                {'status': ADO_THREAD_STATUS_ACTIVE},
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread',
                resource_key=str(command.thread_id),
                repo_pair_id=pair.id,
            )

    def sync_github_review_comment_to_ado(
        self, session: Session, pair: RepoPair, payload: dict[str, Any]
    ) -> None:
        action = payload.get('action')
        comment = payload.get('comment') or {}
        pr_number = int(deep_get(payload, 'pull_request', 'number') or payload.get('number'))
        if extract_marker(comment.get('body')):
            return
        if (
            self.settings.github_bot_login
            and deep_get(comment, 'user', 'login') == self.settings.github_bot_login
        ):
            return
        pr_map = self.find_pr_map_by_gh(session, pair, pr_number)
        if not pr_map:
            gh_pr = self.github.get_pull(
                self.get_installation_id(session, pair), pair.gh_owner, pair.gh_repo, pr_number
            )
            pr_map = self.sync_github_pr_to_ado(session, pair, gh_pr)

        comment_map = self.get_comment_map_by_gh(session, pair, int(comment['id']), 'review')
        if action == 'deleted':
            if comment_map:
                # ADO is authoritative and never receives deletes -- mirror the GitHub
                # delete as a tombstone update on the ADO comment instead.
                self.azure.update_thread_comment(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    pr_map.ado_pull_request_id,
                    comment_map.thread_map.ado_thread_id,
                    comment_map.ado_comment_id,
                    content='[deleted on GitHub]',
                )
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='thread_comment',
                    resource_key=f'{comment_map.thread_map.ado_thread_id}:{comment_map.ado_comment_id}',
                    repo_pair_id=pair.id,
                )
            return

        if comment_map:
            self.azure.update_thread_comment(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                comment_map.thread_map.ado_thread_id,
                comment_map.ado_comment_id,
                content=render_comment_from_github(
                    comment,
                    pair.id,
                    pr_map.gh_pull_number,
                    {'type': 'file-reply' if comment.get('in_reply_to_id') else 'file-root'},
                ),
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread_comment',
                resource_key=f'{comment_map.thread_map.ado_thread_id}:{comment_map.ado_comment_id}',
                repo_pair_id=pair.id,
            )
            return

        if comment.get('in_reply_to_id'):
            parent_map = self.get_comment_map_by_gh(
                session, pair, int(comment['in_reply_to_id']), 'review'
            )
            if not parent_map:
                raise RuntimeError(
                    f'No mapped parent review comment for GitHub reply {comment["id"]}'
                )
            created = self.azure.create_thread_comment(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                parent_map.thread_map.ado_thread_id,
                content=render_comment_from_github(
                    comment, pair.id, pr_map.gh_pull_number, {'type': 'file-reply'}
                ),
                parent_comment_id=parent_map.ado_comment_id,
            )
            session.add(
                CommentMap(
                    repo_pair_id=pair.id,
                    thread_map_id=parent_map.thread_map_id,
                    ado_comment_id=int(created['id']),
                    gh_comment_id=int(comment['id']),
                    gh_comment_type='review',
                    is_root=False,
                    parent_ado_comment_id=parent_map.ado_comment_id,
                    parent_gh_comment_id=int(comment['in_reply_to_id']),
                    metadata_json={'gh_origin': True},
                )
            )
            session.flush()
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='thread_comment',
                resource_key=f'{parent_map.thread_map.ado_thread_id}:{created["id"]}',
                repo_pair_id=pair.id,
            )
            return

        iteration_match = self._find_ado_change_tracking_id_for_path(
            pair, pr_map, comment.get('path')
        )
        content = render_comment_from_github(
            comment, pair.id, pr_map.gh_pull_number, {'type': 'file-root'}
        )
        payload_body: dict[str, Any] = {
            'comments': [{'content': content, 'commentType': 1}],
            'status': ADO_THREAD_STATUS_ACTIVE,
        }
        line = comment.get('line') or comment.get('original_line') or comment.get('position')
        side = (comment.get('side') or 'RIGHT').upper()
        file_path = ensure_leading_slash(comment.get('path') or '')

        if file_path and line:
            thread_context: dict[str, Any] = {'filePath': file_path}
            position = {'line': int(line), 'offset': 1}
            if side == 'LEFT':
                thread_context['leftFileStart'] = position
                thread_context['leftFileEnd'] = position
            else:
                thread_context['rightFileStart'] = position
                thread_context['rightFileEnd'] = position
            payload_body['threadContext'] = thread_context
            if iteration_match.change_tracking_id is not None:
                payload_body['pullRequestThreadContext'] = {
                    'changeTrackingId': iteration_match.change_tracking_id
                }
                if (
                    iteration_match.first_iteration is not None
                    and iteration_match.second_iteration is not None
                ):
                    payload_body['pullRequestThreadContext']['iterationContext'] = {
                        'firstComparingIteration': iteration_match.first_iteration,
                        'secondComparingIteration': iteration_match.second_iteration,
                    }

        try:
            created_thread = self.azure.create_thread(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                payload_body,
            )
        except Exception:
            fallback_body = {
                'comments': [
                    {
                        'content': render_comment_from_github(
                            comment,
                            pair.id,
                            pr_map.gh_pull_number,
                            {
                                'type': 'file-root-fallback',
                                'path': comment.get('path'),
                                'line': comment.get('line'),
                            },
                        ),
                        'commentType': 1,
                    }
                ],
                'status': ADO_THREAD_STATUS_ACTIVE,
            }
            created_thread = self.azure.create_thread(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                fallback_body,
            )
        thread_map = self.get_or_create_thread_map(
            session,
            pair,
            pr_map,
            int(created_thread['id']),
            'file' if payload_body.get('threadContext') else 'general',
        )
        thread_map.gh_review_comment_id = int(comment['id'])
        thread_map.gh_review_thread_node_id = comment.get('node_id')
        thread_map.metadata_json = {**(thread_map.metadata_json or {}), 'gh_origin_root': True}
        session.add(thread_map)
        session.flush()
        root_comment = (
            self._ado_thread_root_comment(created_thread)
            or (created_thread.get('comments') or [])[0]
        )
        session.add(
            CommentMap(
                repo_pair_id=pair.id,
                thread_map_id=thread_map.id,
                ado_comment_id=int(root_comment['id']),
                gh_comment_id=int(comment['id']),
                gh_comment_type='review',
                is_root=True,
                metadata_json={'gh_origin': True},
            )
        )
        session.flush()
        self.record_echo(
            session,
            source_system='gh',
            target_system='ado',
            category='thread',
            resource_key=str(created_thread['id']),
            repo_pair_id=pair.id,
        )
        self.record_echo(
            session,
            source_system='gh',
            target_system='ado',
            category='thread_comment',
            resource_key=f'{created_thread["id"]}:{root_comment["id"]}',
            repo_pair_id=pair.id,
        )

    def _find_ado_change_tracking_id_for_path(
        self, pair: RepoPair, pr_map: PullRequestMap, path: str | None
    ) -> AdoIterationMatch:
        normalized_path = ensure_leading_slash(path or '')
        iterations = self.azure.list_iterations(
            pair.ado_organization,
            pair.ado_project,
            pair.ado_repository_id,
            pr_map.ado_pull_request_id,
        )
        if not iterations:
            return AdoIterationMatch(None, None, None)
        latest = max(iterations, key=lambda item: item.get('id', 0))
        latest_id = int(latest['id'])
        previous_ids = [int(item['id']) for item in iterations if int(item['id']) < latest_id]
        previous_id = max(previous_ids) if previous_ids else 1
        changes = self.azure.get_iteration_changes(
            pair.ado_organization,
            pair.ado_project,
            pair.ado_repository_id,
            pr_map.ado_pull_request_id,
            latest_id,
            compare_to=previous_id,
        )
        for change in changes:
            item_path = deep_get(change, 'item', 'path')
            if item_path == normalized_path:
                return AdoIterationMatch(change.get('changeTrackingId'), previous_id, latest_id)
        return AdoIterationMatch(None, previous_id, latest_id)

    def sync_github_review_to_ado(
        self, session: Session, pair: RepoPair, payload: dict[str, Any]
    ) -> None:
        action = payload.get('action')
        review = payload.get('review') or {}
        pr = payload.get('pull_request') or {}
        pr_number = int(pr['number'])
        pr_map = self.find_pr_map_by_gh(session, pair, pr_number)
        if not pr_map:
            gh_pr = self.github.get_pull(
                self.get_installation_id(session, pair), pair.gh_owner, pair.gh_repo, pr_number
            )
            pr_map = self.sync_github_pr_to_ado(session, pair, gh_pr)

        reviewer_login = deep_get(review, 'user', 'login')
        user_map = (
            self.find_user_mapping_by_gh(session, pair, reviewer_login) if reviewer_login else None
        )
        if user_map and user_map.ado_user_id:
            state = (review.get('state') or '').lower()
            vote = 0
            if action == 'dismissed' or state == 'dismissed':
                vote = 0
            elif state == 'approved':
                vote = 10
            elif state == 'changes_requested':
                vote = -10
            elif state in {'commented', 'pending'}:
                vote = 0
            self.azure.add_or_update_reviewer(
                pair.ado_organization,
                pair.ado_project,
                pair.ado_repository_id,
                pr_map.ado_pull_request_id,
                user_map.ado_user_id,
                vote=vote,
            )
            self.record_echo(
                session,
                source_system='gh',
                target_system='ado',
                category='pr',
                resource_key=str(pr_map.ado_pull_request_id),
                repo_pair_id=pair.id,
            )

        body = strip_markers(review.get('body') or '')
        if body:
            # One Azure DevOps general thread per GitHub review summary.
            thread_map = session.scalar(
                select(ThreadMap).where(
                    ThreadMap.repo_pair_id == pair.id,
                    ThreadMap.pull_request_map_id == pr_map.id,
                    ThreadMap.gh_review_id == int(review['id']),
                )
            )
            content = render_comment_from_github(
                review,
                pair.id,
                pr_number,
                {'type': 'review-summary', 'gh_review_id': review.get('id')},
            )
            if not thread_map:
                created_thread = self.azure.create_thread(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    pr_map.ado_pull_request_id,
                    {
                        'comments': [{'content': content, 'commentType': 1}],
                        'status': ADO_THREAD_STATUS_ACTIVE,
                    },
                )
                thread_map = self.get_or_create_thread_map(
                    session, pair, pr_map, int(created_thread['id']), 'general'
                )
                thread_map.gh_review_id = int(review['id'])
                session.add(thread_map)
                session.flush()
                root_comment = (
                    self._ado_thread_root_comment(created_thread)
                    or (created_thread.get('comments') or [])[0]
                )
                session.add(
                    CommentMap(
                        repo_pair_id=pair.id,
                        thread_map_id=thread_map.id,
                        ado_comment_id=int(root_comment['id']),
                        gh_comment_id=int(review['id']),
                        gh_comment_type='review',
                        is_root=True,
                    )
                )
                session.flush()
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='thread',
                    resource_key=str(created_thread['id']),
                    repo_pair_id=pair.id,
                )
                self.record_echo(
                    session,
                    source_system='gh',
                    target_system='ado',
                    category='thread_comment',
                    resource_key=f'{created_thread["id"]}:{root_comment["id"]}',
                    repo_pair_id=pair.id,
                )
            else:
                comment_map = session.scalar(
                    select(CommentMap).where(
                        CommentMap.thread_map_id == thread_map.id, CommentMap.is_root.is_(True)
                    )
                )
                if comment_map:
                    self.azure.update_thread_comment(
                        pair.ado_organization,
                        pair.ado_project,
                        pair.ado_repository_id,
                        pr_map.ado_pull_request_id,
                        thread_map.ado_thread_id,
                        comment_map.ado_comment_id,
                        content=content,
                    )
                    self.record_echo(
                        session,
                        source_system='gh',
                        target_system='ado',
                        category='thread_comment',
                        resource_key=f'{thread_map.ado_thread_id}:{comment_map.ado_comment_id}',
                        repo_pair_id=pair.id,
                    )

    def sync_github_review_thread_to_ado(
        self, session: Session, pair: RepoPair, payload: dict[str, Any]
    ) -> None:
        thread = payload.get('thread') or {}
        node_id = thread.get('id')
        if not node_id:
            return
        thread_map = session.scalar(
            select(ThreadMap).where(
                ThreadMap.repo_pair_id == pair.id, ThreadMap.gh_review_thread_node_id == node_id
            )
        )
        if not thread_map:
            return
        pr_map = thread_map.pull_request_map
        resolved = bool(thread.get('is_resolved') or thread.get('resolved'))
        status = ADO_THREAD_STATUS_FIXED if resolved else ADO_THREAD_STATUS_ACTIVE
        self.azure.update_thread(
            pair.ado_organization,
            pair.ado_project,
            pair.ado_repository_id,
            pr_map.ado_pull_request_id,
            thread_map.ado_thread_id,
            {'status': status},
        )
        self.record_echo(
            session,
            source_system='gh',
            target_system='ado',
            category='thread',
            resource_key=str(thread_map.ado_thread_id),
            repo_pair_id=pair.id,
        )

    def sync_github_statuses_to_ado(
        self, session: Session, pair: RepoPair, pr_map: PullRequestMap, gh_pr: dict[str, Any]
    ) -> None:
        if not self.settings.sync_commit_statuses:
            return
        head_sha = deep_get(gh_pr, 'head', 'sha') or pr_map.last_synced_head_sha
        if not head_sha:
            return

        # PR-wide exhaustion: ADO returns 500 CodeReviewTooManyStatusRecords once a PR
        # crosses the 10000-statuses-per-review cap. ADO has no per-status delete and no
        # per-PR cap reset, so this short-circuit is permanent for an exhausted PR.
        # Checked here (not at the call site) so when sync_github_statuses_for_payload
        # fans out to multiple pr_maps sharing one head SHA, an exhausted PR doesn't
        # stop the healthy ones.
        if (pr_map.metadata_json or {}).get('ado_statuses_exhausted_at'):
            return

        installation_id = self.get_installation_id(session, pair)
        ado_pr_id = pr_map.ado_pull_request_id

        def _post_with_dedup(
            genre: str,
            name: str,
            state: str,
            description: str | None,
            target_url: str | None,
        ) -> bool:
            # Returns True on benign continue (skip / handled), False if this PR has
            # hit ADO's 10000-per-PR cap and the caller must abort the loop.
            mirror = self._get_ado_pr_status_mirror(session, pair, ado_pr_id, head_sha, genre, name)
            if (
                mirror is not None
                and mirror.last_state == state
                and mirror.last_description == description
                and mirror.last_target_url == target_url
            ):
                return True
            try:
                self.azure.create_pr_status(
                    pair.ado_organization,
                    pair.ado_project,
                    pair.ado_repository_id,
                    ado_pr_id,
                    state=state,
                    genre=genre,
                    name=name,
                    description=description,
                    target_url=target_url,
                )
            except AzureDevOpsError as exc:
                # ADO's typeKey 'CodeReviewTooManyStatusRecords' is the stable marker
                # for the 10000-per-PR cap — survives English-localization changes
                # and minor message rewordings across API versions. The body is
                # carried verbatim in the AzureDevOpsError message by
                # clients_azure._request, so substring match is the load-bearing
                # surface here.
                if 'CodeReviewTooManyStatusRecords' in str(exc):
                    self._mark_ado_pr_statuses_exhausted(session, pr_map)
                    self._log_ado_status_once(
                        ado_pr_id,
                        head_sha,
                        f'{genre}/{name}',
                        'ADO 10000-statuses-per-PR cap reached; future updates suppressed for this PR',
                    )
                    return False
                logger.warning(
                    'Could not post GitHub status %s/%s for ADO PR %s on SHA %s: %s',
                    genre,
                    name,
                    ado_pr_id,
                    head_sha,
                    exc,
                )
                # Don't update mirror on transient errors so the next cycle retries.
                return True
            except Exception as exc:
                logger.warning(
                    'Could not post GitHub status %s/%s for ADO PR %s on SHA %s: %s',
                    genre,
                    name,
                    ado_pr_id,
                    head_sha,
                    exc,
                )
                return True
            self._upsert_ado_pr_status_mirror(
                session,
                pair,
                ado_pr_id,
                head_sha,
                genre,
                name,
                state=state,
                description=description,
                target_url=target_url,
            )
            # No record_echo here: ADO has no symmetric webhook on status POSTs (status
            # changes are folded into git.pullrequest.updated, which we need for other
            # reasons). The mirror at sync_ado_statuses_to_github DOES record an echo
            # because GitHub fires a `status` webhook back on commit-status POSTs;
            # that's consumed at _dispatch_github_event. Don't reintroduce one here —
            # it would have no symmetric consumer and would just bloat echo_operations.
            return True

        # GitHub's /commits/{sha}/status returns one row per context (the latest).
        # Already collapsed — iterate directly.
        combined = self.github.get_combined_status(
            installation_id, pair.gh_owner, pair.gh_repo, head_sha
        )
        for status in combined.get('statuses') or []:
            context = status.get('context') or 'status'
            if context.startswith('ado-status/') or context.startswith('ado-review/'):
                continue
            if not _post_with_dedup(
                'github-sync',
                sanitize_context_component(context),
                map_github_conclusion_to_ado_state(
                    status.get('state') or 'pending', status.get('state')
                ),
                truncate(status.get('description') or '', 1000),
                status.get('target_url'),
            ):
                return

        # /commits/{sha}/check-runs returns multiple rows per check_run name when the
        # workflow is re-run (same name, different id). Walking history and POSTing
        # every row chews through the 10000-per-PR cap quickly. Collapse to one row
        # per sanitized name by max(id) — same pattern as the ADO->GH collapse in
        # sync_ado_statuses_to_github.
        latest_by_name: dict[str, dict[str, Any]] = {}
        for run in self.github.list_check_runs(
            installation_id, pair.gh_owner, pair.gh_repo, head_sha
        ):
            sanitized = sanitize_context_component(run.get('name') or 'check-run')
            incumbent = latest_by_name.get(sanitized)
            if incumbent is None or int(run.get('id') or 0) > int(incumbent.get('id') or 0):
                latest_by_name[sanitized] = run
        for sanitized, run in latest_by_name.items():
            if not _post_with_dedup(
                'github-sync',
                sanitized,
                map_github_conclusion_to_ado_state(run.get('status'), run.get('conclusion')),
                truncate(
                    (run.get('output') or {}).get('title') or run.get('conclusion') or '', 1000
                ),
                run.get('html_url') or run.get('details_url'),
            ):
                return

    def sync_github_statuses_for_payload(
        self, session: Session, pair: RepoPair, payload: dict[str, Any]
    ) -> None:
        sha = payload.get('sha') or deep_get(payload, 'check_run', 'head_sha')
        if not sha:
            return
        pr_maps = session.scalars(
            select(PullRequestMap).where(
                PullRequestMap.repo_pair_id == pair.id, PullRequestMap.last_synced_head_sha == sha
            )
        ).all()
        installation_id = self.get_installation_id(session, pair)
        for pr_map in pr_maps:
            gh_pr = self.github.get_pull(
                installation_id, pair.gh_owner, pair.gh_repo, pr_map.gh_pull_number
            )
            self.sync_github_statuses_to_ado(session, pair, pr_map, gh_pr)

    # ------------------------------------------------------------------
    # Azure DevOps webhook parsing helpers
    # ------------------------------------------------------------------
    def _ado_repository_id_from_payload(self, payload: dict[str, Any]) -> str | None:
        return (
            deep_get(payload, 'resource', 'repository', 'id')
            or deep_get(payload, 'resource', 'pullRequest', 'repository', 'id')
            or deep_get(payload, 'resource', 'resource', 'repository', 'id')
        )

    def _ado_project_from_payload(self, payload: dict[str, Any]) -> str | None:
        project_name = deep_get(payload, 'resource', 'repository', 'project', 'name') or deep_get(
            payload, 'resource', 'pullRequest', 'repository', 'project', 'name'
        )
        if project_name:
            return project_name
        project_url = deep_get(payload, 'resourceContainers', 'project', 'baseUrl')
        if project_url:
            return project_url.rstrip('/').split('/')[-1]
        return None

    def _ado_organization_from_payload(self, payload: dict[str, Any]) -> str | None:
        collection = deep_get(payload, 'resourceContainers', 'collection', 'baseUrl') or deep_get(
            payload, 'resourceContainers', 'account', 'baseUrl'
        )
        if collection:
            parts = collection.rstrip('/').split('/')
            return parts[-1]
        repo_url = deep_get(payload, 'resource', 'repository', 'url') or deep_get(
            payload, 'resource', 'pullRequest', 'repository', 'url'
        )
        if repo_url and 'dev.azure.com/' in repo_url:
            after = repo_url.split('dev.azure.com/', 1)[1]
            return after.split('/', 1)[0]
        return None

"""Regression tests for the adaptive-cadence fingerprint shortcut.

A reconcile cycle on a pair where nothing has changed should cost
exactly: 1 git fetch + 1 ADO list_pull_requests probe (often returning
[]). The probe uses ``searchCriteria.minTime`` keyed off the highest
``last_synced_ado_pr_updated_at`` we've recorded across that pair's PR
maps. When the probe returns no fresh PRs AND the last full pass is
within ``full_reconcile_interval_seconds``, the cycle short-circuits.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ado_gh_sync.config import Settings  # noqa: E402


class _IsolatedDatabaseMixin(unittest.TestCase):
    """Per-test in-memory SQLite + StaticPool so create_all and queries see the same schema."""

    def setUp(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import database
        from ado_gh_sync.database import Base

        self._test_engine = create_engine(
            'sqlite+pysqlite:///:memory:',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
            future=True,
        )
        self._original_engine = database.ENGINE
        self._original_session_local = database.SessionLocal
        database.ENGINE = self._test_engine
        database.SessionLocal = sessionmaker(
            bind=self._test_engine, autoflush=False, autocommit=False, expire_on_commit=False
        )
        Base.metadata.create_all(self._test_engine)

    def tearDown(self) -> None:
        from ado_gh_sync import database

        database.ENGINE = self._original_engine
        database.SessionLocal = self._original_session_local
        self._test_engine.dispose()


class AdaptiveCadenceTests(_IsolatedDatabaseMixin):
    def _make_pair_and_mapping(
        self, *, last_full_pass_at: str | None, last_synced_updated_at: datetime | None
    ):
        from ado_gh_sync import database
        from ado_gh_sync.models import PullRequestMap, RepoPair

        with database.session_scope() as session:
            pair = RepoPair(
                name='unit-test-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='repo-id',
                ado_repository_name='repo-name',
                allow_github_pr_creation=False,
                metadata_json={'last_full_pass_at': last_full_pass_at} if last_full_pass_at else {},
            )
            session.add(pair)
            session.flush()
            mapping = PullRequestMap(
                repo_pair_id=pair.id,
                ado_pull_request_id=42,
                gh_pull_number=7,
                source_ref='refs/heads/feature',
                target_ref='refs/heads/main',
                ado_status='active',
                last_synced_head_sha='abc' if last_synced_updated_at else None,
                last_synced_ado_pr_updated_at=last_synced_updated_at,
                last_synced_threads_revision=last_synced_updated_at,
                last_synced_at=last_synced_updated_at,
            )
            session.add(mapping)
            session.flush()
            return pair.id

    def test_clean_fingerprint_with_recent_full_pass_skips_full_reconcile(self) -> None:
        from ado_gh_sync import database
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        recent_full_pass = (datetime.utcnow() - timedelta(seconds=60)).isoformat()
        last_seen = datetime.utcnow() - timedelta(minutes=10)
        pair_id = self._make_pair_and_mapping(
            last_full_pass_at=recent_full_pass, last_synced_updated_at=last_seen
        )

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]) as mock_list,
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        # Exactly one ADO call: the active-PR list (shared by fingerprint + full pass).
        # The fingerprint Python-filters this list — no separate probe API call, since
        # ADO's searchCriteria.minTime only filters by created/closed, not lastUpdatedDate.
        self.assertEqual(mock_list.call_count, 1)
        kwargs = mock_list.call_args.kwargs
        self.assertEqual(kwargs.get('status'), 'active')
        self.assertNotIn('min_time', kwargs)

    def test_clean_fingerprint_with_stale_full_pass_does_full_pass(self) -> None:
        from ado_gh_sync import database
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        stale_full_pass = (datetime.utcnow() - timedelta(seconds=3600)).isoformat()  # > 1800s
        last_seen = datetime.utcnow() - timedelta(minutes=10)
        pair_id = self._make_pair_and_mapping(
            last_full_pass_at=stale_full_pass, last_synced_updated_at=last_seen
        )

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]) as mock_list,
            mock.patch.object(engine.azure, 'get_pull_request', return_value={}),
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        # Stale → no fingerprint shortcut. Full pass calls list_pull_requests once
        # without min_time (since we go straight to the full active query).
        self.assertEqual(mock_list.call_count, 1)
        kwargs = mock_list.call_args.kwargs
        self.assertEqual(kwargs.get('status'), 'active')
        self.assertNotIn('min_time', kwargs)

    def test_full_pass_persists_last_full_pass_at(self) -> None:
        from ado_gh_sync import database
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        pair_id = self._make_pair_and_mapping(last_full_pass_at=None, last_synced_updated_at=None)

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]),
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        with database.session_scope() as session:
            refreshed = session.get(RepoPair, pair_id)
            self.assertIn('last_full_pass_at', refreshed.metadata_json or {})
            stamp = datetime.fromisoformat(refreshed.metadata_json['last_full_pass_at'])
            self.assertLessEqual((datetime.utcnow() - stamp).total_seconds(), 5)

    def test_fingerprint_dirty_when_active_pr_updated_after_last_seen(self) -> None:
        """When ADO's active list contains a PR whose lastUpdatedDate exceeds last_seen_max, fingerprint must report dirty."""
        from ado_gh_sync import database
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        recent_full_pass = (datetime.utcnow() - timedelta(seconds=60)).isoformat()
        last_seen = datetime.utcnow() - timedelta(minutes=10)
        pair_id = self._make_pair_and_mapping(
            last_full_pass_at=recent_full_pass, last_synced_updated_at=last_seen
        )

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        moved_pr = {
            'pullRequestId': 42,
            'status': 'active',
            'lastUpdatedDate': (last_seen + timedelta(minutes=5)).isoformat(timespec='milliseconds')
            + 'Z',
            'sourceRefName': 'refs/heads/feature',
            'targetRefName': 'refs/heads/main',
            'lastMergeSourceCommit': {'commitId': 'newhead'},
        }
        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(
                engine.azure, 'list_pull_requests', return_value=[moved_pr]
            ) as mock_list,
            mock.patch.object(engine, '_reconcile_one_ado_pr', return_value=None) as mock_reconcile,
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        # Single fetch, no min_time, but fingerprint should NOT short-circuit because
        # the PR's lastUpdatedDate is newer than last_seen → full per-PR loop runs.
        self.assertEqual(mock_list.call_count, 1)
        self.assertNotIn('min_time', mock_list.call_args.kwargs)
        mock_reconcile.assert_called_once()

    def test_partial_force_sync_busts_fingerprint(self) -> None:
        """A single PR force-sync'd to NULL must NOT be hidden behind sibling PRs that vote clean.

        Regression: SQL MAX() skips NULL, so before the invalidated-row check was added,
        the forced PR could be skipped for up to ``full_reconcile_interval_seconds``
        because other PRs in the pair still produced a valid ``last_seen_max``.
        """
        from ado_gh_sync import database
        from ado_gh_sync.models import PullRequestMap, RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        recent_full_pass = (datetime.utcnow() - timedelta(seconds=60)).isoformat()
        synced_at = datetime.utcnow() - timedelta(minutes=10)
        with database.session_scope() as session:
            pair = RepoPair(
                name='unit-test-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='repo-id',
                ado_repository_name='repo-name',
                allow_github_pr_creation=False,
                metadata_json={'last_full_pass_at': recent_full_pass},
            )
            session.add(pair)
            session.flush()
            session.add(
                PullRequestMap(
                    repo_pair_id=pair.id,
                    ado_pull_request_id=1,
                    gh_pull_number=1,
                    source_ref='refs/heads/a',
                    target_ref='refs/heads/main',
                    ado_status='active',
                    last_synced_head_sha='aaa',
                    last_synced_ado_pr_updated_at=synced_at,
                    last_synced_threads_revision=synced_at,
                    last_synced_at=synced_at,
                )
            )
            session.add(
                PullRequestMap(
                    repo_pair_id=pair.id,
                    ado_pull_request_id=2,
                    gh_pull_number=2,
                    source_ref='refs/heads/b',
                    target_ref='refs/heads/main',
                    ado_status='active',
                    last_synced_head_sha=None,
                    last_synced_ado_pr_updated_at=None,
                    last_synced_threads_revision=None,
                    last_synced_at=None,
                )
            )
            session.flush()
            pair_id = pair.id

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]) as mock_list,
            mock.patch.object(
                engine.azure,
                'get_pull_request',
                return_value={'pullRequestId': 2, 'status': 'active'},
            ),
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        # If the fingerprint had erroneously fired, mock_list would be called once with min_time.
        # With the fix, the fingerprint is bypassed, so the call is the full active query (no min_time).
        self.assertGreaterEqual(mock_list.call_count, 1)
        for call in mock_list.call_args_list:
            self.assertNotIn('min_time', call.kwargs)

    def test_clean_skip_does_not_persist_last_full_pass_at(self) -> None:
        from ado_gh_sync import database
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        original_stamp = (datetime.utcnow() - timedelta(seconds=30)).isoformat()
        last_seen = datetime.utcnow() - timedelta(minutes=10)
        pair_id = self._make_pair_and_mapping(
            last_full_pass_at=original_stamp, last_synced_updated_at=last_seen
        )

        settings = Settings(_env_file=None, azdo_pat='dummy', full_reconcile_interval_seconds=1800)
        engine = SyncEngine(settings)

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]),
        ):
            with database.session_scope() as session:
                pair = session.get(RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        with database.session_scope() as session:
            refreshed = session.get(RepoPair, pair_id)
            self.assertEqual(refreshed.metadata_json.get('last_full_pass_at'), original_stamp)


if __name__ == '__main__':
    unittest.main()

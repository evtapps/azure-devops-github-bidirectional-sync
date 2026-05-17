"""Regression tests for the `detached()` / `begin_nested()` interaction bug.

Background
----------
Commit 7a2a2e5 added two things at once:

  1. A `detached(session)` context manager (`database.detached`) that releases
     the underlying DB connection during long HTTP/git work by issuing
     `session.commit()` + `session.close()`.
  2. `with session.begin_nested():` wrappers in `reconcile_repo_pair`'s
     per-PR loops, intended to give per-PR error isolation.

The two are structurally incompatible. SQLAlchemy 2.x's `Session.commit()`
always commits the topmost transaction, so calling `commit()` inside
`with session.begin_nested():` invalidates the wrapper's SessionTransaction
handle. The wrapper then raises:

    Can't operate on closed transaction inside context manager.
    Please complete the context manager before emitting further commands.

In production this fired on every cheap-clean PR (the steady-state path:
`_reconcile_one_ado_pr` -> `with detached(session): list_threads()`),
producing the recurring `Failed syncing Azure PR ... to GitHub` errors.

The fix replaces the savepoint wrappers with explicit `session.commit()` /
`session.rollback()` per PR, and adds a runtime guard inside `detached()`
so this can't silently regress.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(REPO_ROOT / '.test-mirror-root'))


class _BaseDB(unittest.TestCase):
    """Shared in-memory-SQLite scaffolding. Each test gets a fresh schema."""

    def setUp(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import (
            database,
            models,  # noqa: F401  (registers tables)
        )
        from ado_gh_sync.database import Base

        self._test_engine = create_engine(
            'sqlite+pysqlite:///:memory:',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(self._test_engine)
        self._original_engine = database.ENGINE
        self._original_session_local = database.SessionLocal
        database.ENGINE = self._test_engine
        database.SessionLocal = sessionmaker(
            bind=self._test_engine,
            autoflush=False,
            autocommit=False,
            expire_on_commit=False,
        )
        self._database = database

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()


class DetachedGuardTests(_BaseDB):
    """The runtime guard inside `detached()` rejects a SAVEPOINT-active caller."""

    def test_detached_inside_savepoint_raises_runtime_error(self) -> None:
        from ado_gh_sync.database import detached, session_scope

        with session_scope() as session:
            # Force a real transaction so begin_nested() has something to nest under.
            from ado_gh_sync.models import RepoPair

            session.add(
                RepoPair(
                    name='guard-test',
                    gh_owner='o',
                    gh_repo='r',
                    ado_organization='org',
                    ado_project='proj',
                    ado_repository_id='rid',
                    ado_repository_name='rname',
                )
            )
            session.flush()
            with session.begin_nested():
                with self.assertRaises(RuntimeError) as ctx, detached(session):
                    pass
                self.assertIn('SAVEPOINT', str(ctx.exception))

    def test_detached_outside_savepoint_releases_connection_and_session_reusable(self) -> None:
        from ado_gh_sync.database import detached, session_scope
        from ado_gh_sync.models import RepoPair

        with session_scope() as session:
            session.add(
                RepoPair(
                    name='happy-path',
                    gh_owner='o',
                    gh_repo='r',
                    ado_organization='org',
                    ado_project='proj',
                    ado_repository_id='rid',
                    ado_repository_name='rname',
                )
            )
            session.flush()

            with detached(session):
                # Inside detached(), the connection has been released. The HTTP
                # work would happen here in production. For the test, we just
                # verify control flow.
                pass

            # After detached, the session must still be usable. The next ORM op
            # auto-begins a fresh transaction with a fresh connection.
            from sqlalchemy import select

            row = session.scalar(select(RepoPair).where(RepoPair.name == 'happy-path'))
            self.assertIsNotNone(row)
            # And the pre-detached write must have been committed (the whole
            # point of detached: pending writes survive).
            self.assertEqual(row.name, 'happy-path')


class ReconcileOneAdoPrCheapCleanTests(_BaseDB):
    """The exact production failure: cheap-clean PR sync was raising every cycle."""

    def setUp(self) -> None:
        super().setUp()
        from ado_gh_sync.config import Settings
        from ado_gh_sync.models import PullRequestMap, RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        self._RepoPair = RepoPair
        self._PullRequestMap = PullRequestMap

        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.engine = SyncEngine(self.settings)

        # The cheap-clean predicate compares `mapping.last_synced_*` to the
        # ADO PR fields. Seed a mapping that matches a canned ADO PR.
        self.head_sha = 'abc1234567890'
        self.last_updated = datetime(2026, 4, 28, 12, 0, 0)
        self.thread_revision = datetime(2026, 4, 28, 11, 0, 0)

        with self._database.session_scope() as session:
            pair = RepoPair(
                name='cheap-clean-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='rid',
                ado_repository_name='rname',
            )
            session.add(pair)
            session.flush()
            self.pair_id = pair.id
            session.add(
                PullRequestMap(
                    repo_pair_id=pair.id,
                    ado_pull_request_id=18567,
                    gh_pull_number=18567,
                    source_ref='refs/heads/feature',
                    target_ref='refs/heads/main',
                    ado_status='active',
                    last_synced_head_sha=self.head_sha,
                    last_synced_ado_pr_updated_at=self.last_updated,
                    last_synced_threads_revision=self.thread_revision,
                )
            )

    def _ado_pr(self):
        return {
            'pullRequestId': 18567,
            'status': 'active',
            'lastUpdatedDate': self.last_updated.isoformat() + 'Z',
            'lastMergeSourceCommit': {'commitId': self.head_sha},
            'sourceRefName': 'refs/heads/feature',
            'targetRefName': 'refs/heads/main',
            'reviewers': [],
        }

    def test_cheap_clean_path_completes_without_transaction_error(self) -> None:
        # `should_skip_ado_pr_sync` requires EXACT equality between
        # mapping.last_synced_threads_revision and _max_thread_revision(threads)
        # (sync_engine.should_skip_ado_pr_sync). Mirror the cached value back so
        # the predicate returns True and the engine returns early without
        # touching the (real) GitHub client. Before the fix this would still
        # raise the SQLAlchemy CM error on the return path.
        thread_iso = self.thread_revision.isoformat() + 'Z'
        threads = [
            {
                'id': 1,
                'comments': [{'id': 1, 'lastUpdatedDate': thread_iso}],
                'lastUpdatedDate': thread_iso,
            }
        ]
        fake_azure = mock.Mock()
        fake_azure.list_threads.return_value = threads

        with mock.patch.object(self.engine, 'azure', fake_azure):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                # Direct exercise of the previously-failing code path.
                self.engine._reconcile_one_ado_pr(session, pair, self._ado_pr())

        fake_azure.list_threads.assert_called_once()


class ReconcileRepoPairLoopIsolationTests(_BaseDB):
    """The new per-PR commit/rollback pattern must isolate failures."""

    def setUp(self) -> None:
        super().setUp()
        from ado_gh_sync.config import Settings
        from ado_gh_sync.models import PullRequestMap, RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        self._RepoPair = RepoPair
        self._PullRequestMap = PullRequestMap

        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.engine = SyncEngine(self.settings)

        with self._database.session_scope() as session:
            pair = RepoPair(
                name='iso-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='rid',
                ado_repository_name='rname',
                allow_github_pr_creation=False,  # skip the GitHub-PR loop
            )
            session.add(pair)
            session.flush()
            self.pair_id = pair.id

    def test_failing_pr_rolls_back_only_its_own_writes(self) -> None:
        # Two ADO PRs; the engine's per-PR handler will write a marker row for
        # the first but raise after the write, then succeed cleanly for the
        # second. After the loop, the first PR's write must be absent
        # (rolled back) and the second's must be present (committed).
        from ado_gh_sync.models import PullRequestMap, RepoPair

        ado_prs = [
            {
                'pullRequestId': 18874,
                'sourceRefName': 'refs/heads/a',
                'targetRefName': 'refs/heads/main',
            },
            {
                'pullRequestId': 18028,
                'sourceRefName': 'refs/heads/b',
                'targetRefName': 'refs/heads/main',
            },
        ]

        def fake_one_pr(session, pair, ado_pr):
            # Write a row, then fail for PR 18874 only.
            session.add(
                PullRequestMap(
                    repo_pair_id=pair.id,
                    ado_pull_request_id=int(ado_pr['pullRequestId']),
                    gh_pull_number=int(ado_pr['pullRequestId']),
                    source_ref=ado_pr['sourceRefName'],
                    target_ref=ado_pr['targetRefName'],
                )
            )
            session.flush()
            if int(ado_pr['pullRequestId']) == 18874:
                raise RuntimeError('simulated mid-sync failure')

        fake_azure = mock.Mock()
        fake_azure.list_pull_requests.return_value = ado_prs

        with (
            mock.patch.object(self.engine, 'azure', fake_azure),
            mock.patch.object(self.engine, 'reconcile_refs', return_value=None),
            mock.patch.object(self.engine, '_reconcile_one_ado_pr', side_effect=fake_one_pr),
            mock.patch.object(self.engine, '_fingerprint_indicates_clean', return_value=False),
            mock.patch.object(self.engine, '_prune_status_mirrors', return_value=None),
        ):
            with self._database.session_scope() as session:
                pair = session.get(RepoPair, self.pair_id)
                self.engine.reconcile_repo_pair(session, pair)

        with self._database.session_scope() as session:
            from sqlalchemy import select

            mapped_ids = set(
                session.scalars(
                    select(PullRequestMap.ado_pull_request_id).where(
                        PullRequestMap.repo_pair_id == self.pair_id,
                    )
                ).all()
            )

        # 18874 raised after a flush -> commit/rollback pattern must have
        # rolled it back. 18028 succeeded -> committed.
        self.assertNotIn(18874, mapped_ids, 'failed PR write must be rolled back')
        self.assertIn(18028, mapped_ids, 'succeeded PR write must be committed')

    def test_loop_continues_after_individual_failure(self) -> None:
        # Even when the first PR raises, the second must still be attempted.
        from ado_gh_sync.models import RepoPair

        ado_prs = [
            {
                'pullRequestId': 100,
                'sourceRefName': 'refs/heads/a',
                'targetRefName': 'refs/heads/main',
            },
            {
                'pullRequestId': 200,
                'sourceRefName': 'refs/heads/b',
                'targetRefName': 'refs/heads/main',
            },
            {
                'pullRequestId': 300,
                'sourceRefName': 'refs/heads/c',
                'targetRefName': 'refs/heads/main',
            },
        ]
        attempted: list[int] = []

        def fake_one_pr(session, pair, ado_pr):
            attempted.append(int(ado_pr['pullRequestId']))
            if int(ado_pr['pullRequestId']) == 200:
                raise RuntimeError('simulated mid-sync failure')

        fake_azure = mock.Mock()
        fake_azure.list_pull_requests.return_value = ado_prs

        with (
            mock.patch.object(self.engine, 'azure', fake_azure),
            mock.patch.object(self.engine, 'reconcile_refs', return_value=None),
            mock.patch.object(self.engine, '_reconcile_one_ado_pr', side_effect=fake_one_pr),
            mock.patch.object(self.engine, '_fingerprint_indicates_clean', return_value=False),
            mock.patch.object(self.engine, '_prune_status_mirrors', return_value=None),
        ):
            with self._database.session_scope() as session:
                pair = session.get(RepoPair, self.pair_id)
                self.engine.reconcile_repo_pair(session, pair)

        self.assertEqual(attempted, [100, 200, 300])


if __name__ == '__main__':
    unittest.main()

"""Regression tests for the reconciler's ADO PR list filter and pagination.

These pin two related changes:

1. ``AzureDevOpsClient.list_pull_requests`` paginates via ``$skip``/``$top``
   instead of silently truncating at 1000 (the prior behavior was a hard
   data-loss bug for repos with >1000 PRs of any status).

2. ``SyncEngine.reconcile_repo_pair`` filters at the source with
   ``status='active'`` rather than walking all-time history every cycle.
   Walking ``status='all'`` was the dominant cost driver and the reason the
   service exhausted GitHub's rate-limit budget with only 2 repo pairs.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

# Steer Settings at import-time toward an in-memory database so tests
# don't depend on /data being writable.
os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(REPO_ROOT / '.test-mirror-root'))

from ado_gh_sync.clients_azure import AzureDevOpsClient  # noqa: E402
from ado_gh_sync.config import Settings  # noqa: E402


def _fake_response(items: list[dict]) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=200,
        json=lambda items=items: {'value': items},
    )


class AzureListPullRequestsPaginationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.client = AzureDevOpsClient(self.settings)

    def test_passes_status_filter_through_to_request(self) -> None:
        with mock.patch.object(self.client, '_request', return_value=_fake_response([])) as patched:
            self.client.list_pull_requests('org', 'proj', 'repo-id', status='active')
        self.assertEqual(patched.call_count, 1)
        kwargs = patched.call_args.kwargs
        self.assertEqual(kwargs['params']['searchCriteria.status'], 'active')
        self.assertEqual(kwargs['params']['$top'], 100)
        self.assertEqual(kwargs['params']['$skip'], 0)

    def test_terminates_on_partial_batch(self) -> None:
        # 50 items < page_size=100 → single request, no second page.
        with mock.patch.object(
            self.client,
            '_request',
            return_value=_fake_response([{'pullRequestId': i} for i in range(50)]),
        ) as patched:
            items = self.client.list_pull_requests('org', 'proj', 'repo-id', status='active')
        self.assertEqual(len(items), 50)
        self.assertEqual(patched.call_count, 1)

    def test_paginates_when_full_batch_returned(self) -> None:
        full_batch = [{'pullRequestId': i} for i in range(100)]
        partial_batch = [{'pullRequestId': i} for i in range(100, 130)]
        responses = [_fake_response(full_batch), _fake_response(partial_batch)]
        with mock.patch.object(self.client, '_request', side_effect=responses) as patched:
            items = self.client.list_pull_requests('org', 'proj', 'repo-id', status='active')
        self.assertEqual(len(items), 130)
        self.assertEqual(patched.call_count, 2)
        first_skip = patched.call_args_list[0].kwargs['params']['$skip']
        second_skip = patched.call_args_list[1].kwargs['params']['$skip']
        self.assertEqual(first_skip, 0)
        self.assertEqual(second_skip, 100)

    def test_continues_paging_until_partial(self) -> None:
        # Three full batches then a small one.
        batches = [
            _fake_response([{'pullRequestId': i} for i in range(100)]),
            _fake_response([{'pullRequestId': i} for i in range(100, 200)]),
            _fake_response([{'pullRequestId': i} for i in range(200, 300)]),
            _fake_response([{'pullRequestId': i} for i in range(300, 305)]),
        ]
        with mock.patch.object(self.client, '_request', side_effect=batches) as patched:
            items = self.client.list_pull_requests('org', 'proj', 'repo-id', status='active')
        self.assertEqual(len(items), 305)
        self.assertEqual(patched.call_count, 4)
        skips = [c.kwargs['params']['$skip'] for c in patched.call_args_list]
        self.assertEqual(skips, [0, 100, 200, 300])


class ReconcilerFilterTests(unittest.TestCase):
    """Asserts the reconciler asks ADO for active PRs only, not all-time history."""

    def setUp(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import database
        from ado_gh_sync.database import Base
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

        # Rebind ENGINE/SessionLocal to a per-test in-memory sqlite that
        # SHARES one connection across all sessions (StaticPool), so
        # `Base.metadata.create_all` and subsequent session.adds see the
        # same schema.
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

        self._RepoPair = RepoPair
        self._SyncEngine = SyncEngine
        Base.metadata.create_all(self._test_engine)
        self.settings = Settings(_env_file=None, azdo_pat='dummy')

    def tearDown(self) -> None:
        from ado_gh_sync import database

        database.ENGINE = self._original_engine
        database.SessionLocal = self._original_session_local
        self._test_engine.dispose()

    def test_reconcile_repo_pair_filters_to_active(self) -> None:
        from ado_gh_sync import database

        engine = self._SyncEngine(self.settings)

        with database.session_scope() as session:
            pair = self._RepoPair(
                name='unit-test-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='repo-id',
                ado_repository_name='repo-name',
                allow_github_pr_creation=False,
            )
            session.add(pair)
            session.flush()
            pair_id = pair.id

        with (
            mock.patch.object(engine, 'reconcile_refs', return_value=None),
            mock.patch.object(engine.azure, 'list_pull_requests', return_value=[]) as mock_list,
        ):
            with database.session_scope() as session:
                pair = session.get(self._RepoPair, pair_id)
                engine.reconcile_repo_pair(session, pair)

        self.assertTrue(mock_list.called)
        kwargs = mock_list.call_args.kwargs
        self.assertEqual(kwargs.get('status'), 'active')


if __name__ == '__main__':
    unittest.main()

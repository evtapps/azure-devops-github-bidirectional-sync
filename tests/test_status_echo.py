"""Regression tests for the inbound GitHub `status` echo guard.

The bug context: every outbound ``create_commit_status`` POST causes GitHub to
fire a `status` webhook back at the service. Previously the inbound handler
processed this immediately, doing redundant work and giving every outbound POST
a useless inbound counterpart. The fix records an echo on outbound success and
consumes it on the inbound `status` event.

These tests pin both the consume-on-inbound path and the prefix-filter
defense-in-depth at ``sync_github_statuses_to_ado``.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(REPO_ROOT / '.test-mirror-root'))


class InboundStatusEchoTests(unittest.TestCase):
    def setUp(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import (
            database,
            models,  # noqa: F401
        )
        from ado_gh_sync.config import Settings
        from ado_gh_sync.database import Base
        from ado_gh_sync.models import RepoPair
        from ado_gh_sync.sync_engine import SyncEngine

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
        self._RepoPair = RepoPair
        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.engine = SyncEngine(self.settings)

        with database.session_scope() as session:
            pair = RepoPair(
                name='unit-test-pair',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='repo-id',
                ado_repository_name='rname',
            )
            session.add(pair)
            session.flush()
            self.pair_id = pair.id

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()

    def _payload(self, *, sha='abc123', context='ado-status/codecoverage/codecoverage'):
        return {
            'sha': sha,
            'context': context,
            'state': 'success',
            'repository': {'owner': {'login': 'o'}, 'name': 'r'},
        }

    def _handle_status(self, payload, *, delivery_id='d1'):
        return self.engine.handle_github('status', delivery_id, payload)

    def test_status_event_with_recorded_echo_is_dropped(self) -> None:
        with self._database.session_scope() as session:
            self.engine.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='status',
                resource_key='o/r/abc123/ado-status/codecoverage/codecoverage',
                repo_pair_id=self.pair_id,
            )

        with mock.patch.object(self.engine, 'sync_github_statuses_for_payload') as mock_sync:
            self._handle_status(self._payload())

        mock_sync.assert_not_called()

    def test_status_event_without_echo_proceeds(self) -> None:
        with mock.patch.object(self.engine, 'sync_github_statuses_for_payload') as mock_sync:
            self._handle_status(self._payload())
        mock_sync.assert_called_once()

    def test_check_run_event_does_not_consume_status_echo(self) -> None:
        # Pre-record a `status`-category echo. A `check_run` event must NOT consume it,
        # because check_runs are native GitHub events we don't generate.
        with self._database.session_scope() as session:
            self.engine.record_echo(
                session,
                source_system='ado',
                target_system='gh',
                category='status',
                resource_key='o/r/abc123/ado-status/codecoverage/codecoverage',
                repo_pair_id=self.pair_id,
            )

        check_run_payload = {
            'check_run': {'head_sha': 'abc123', 'name': 'CI'},
            'action': 'completed',
            'repository': {'owner': {'login': 'o'}, 'name': 'r'},
        }
        with mock.patch.object(self.engine, 'sync_github_statuses_for_payload') as mock_sync:
            self.engine.handle_github('check_run', 'd-cr', check_run_payload)
        mock_sync.assert_called_once()

        # And the status echo is still present afterwards (i.e. wasn't accidentally consumed).
        from sqlalchemy import select

        from ado_gh_sync.models import EchoOperation

        with self._database.session_scope() as session:
            remaining = session.scalars(
                select(EchoOperation).where(EchoOperation.category == 'status')
            ).all()
        self.assertEqual(len(remaining), 1)

    def test_ado_status_prefix_still_filtered_in_inbound_to_ado(self) -> None:
        # Defense in depth: even if the echo TTL expires before the inbound webhook
        # arrives, ``sync_github_statuses_to_ado`` must still skip our own contexts.
        from ado_gh_sync.models import PullRequestMap

        with self._database.session_scope() as session:
            pr_map = PullRequestMap(
                repo_pair_id=self.pair_id,
                ado_pull_request_id=1,
                gh_pull_number=1,
                source_ref='refs/heads/feature',
                target_ref='refs/heads/main',
                last_synced_head_sha='abc123',
            )
            session.add(pr_map)
            session.flush()
            pr_map_id = pr_map.id

        gh_pr = {'head': {'sha': 'abc123'}}
        combined = {
            'statuses': [
                {'context': 'ado-status/codecoverage/codecoverage', 'state': 'success'},
                {'context': 'ado-review/me', 'state': 'success'},
                {'context': 'native-ci/build', 'state': 'success'},
            ]
        }

        recorded: list[str] = []

        def _create_pr_status(*_args, **kwargs):
            recorded.append(kwargs.get('name'))

        with (
            mock.patch.object(self.engine.github, 'get_combined_status', return_value=combined),
            mock.patch.object(self.engine.github, 'list_check_runs', return_value=[]),
            mock.patch.object(self.engine, 'get_installation_id', return_value=12345),
            mock.patch.object(self.engine.azure, 'create_pr_status', side_effect=_create_pr_status),
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                pr_map = session.get(PullRequestMap, pr_map_id)
                self.engine.sync_github_statuses_to_ado(session, pair, pr_map, gh_pr)

        # Only the non-prefixed `native-ci/build` should be mirrored back to ADO.
        # `sanitize_context_component` preserves `/`; only disallowed chars become `-`.
        self.assertEqual(recorded, ['native-ci/build'])

    def test_per_pr_exhaustion_does_not_cross_contaminate_when_pr_maps_share_sha(self) -> None:
        # When `sync_github_statuses_for_payload` fans out to multiple PRs sharing
        # one head SHA, an exhausted PR (via PullRequestMap.metadata_json) must
        # not stop the healthy ones. The exhaustion check lives INSIDE
        # `sync_github_statuses_to_ado`, per-pr_map, NOT at the fan-out site.
        from datetime import datetime

        from ado_gh_sync.models import PullRequestMap

        head_sha = 'shared_head_sha_abc123'
        with self._database.session_scope() as session:
            pr_exhausted = PullRequestMap(
                repo_pair_id=self.pair_id,
                ado_pull_request_id=19113,
                gh_pull_number=4,
                source_ref='refs/heads/a',
                target_ref='refs/heads/main',
                last_synced_head_sha=head_sha,
                metadata_json={'ado_statuses_exhausted_at': datetime.utcnow().isoformat()},
            )
            pr_healthy = PullRequestMap(
                repo_pair_id=self.pair_id,
                ado_pull_request_id=19120,
                gh_pull_number=5,
                source_ref='refs/heads/b',
                target_ref='refs/heads/main',
                last_synced_head_sha=head_sha,
            )
            session.add_all([pr_exhausted, pr_healthy])
            session.flush()
            exhausted_id = pr_exhausted.id
            healthy_id = pr_healthy.id

        combined = {
            'statuses': [
                {
                    'context': 'Cursor-Bugbot',
                    'state': 'success',
                    'description': 'ok',
                    'target_url': 'https://gh/check/1',
                }
            ]
        }
        gh_pr_exhausted = {'number': 4, 'head': {'sha': head_sha, 'repo': {'full_name': 'o/r'}}}
        gh_pr_healthy = {'number': 5, 'head': {'sha': head_sha, 'repo': {'full_name': 'o/r'}}}

        recorded_pr_ids: list[int] = []

        def _create_pr_status(*_args, **kwargs):
            recorded_pr_ids.append(_args[3] if len(_args) >= 4 else kwargs.get('pull_request_id'))

        with (
            mock.patch.object(self.engine.github, 'get_combined_status', return_value=combined),
            mock.patch.object(self.engine.github, 'list_check_runs', return_value=[]),
            mock.patch.object(self.engine, 'get_installation_id', return_value=12345),
            mock.patch.object(self.engine.azure, 'create_pr_status', side_effect=_create_pr_status),
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                self.engine.sync_github_statuses_to_ado(
                    session,
                    pair,
                    session.get(PullRequestMap, exhausted_id),
                    gh_pr_exhausted,
                )
                self.engine.sync_github_statuses_to_ado(
                    session,
                    pair,
                    session.get(PullRequestMap, healthy_id),
                    gh_pr_healthy,
                )

        # Only the healthy PR was posted; the exhausted PR short-circuited.
        self.assertEqual(recorded_pr_ids, [19120])


if __name__ == '__main__':
    unittest.main()

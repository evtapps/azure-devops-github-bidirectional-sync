"""Regression tests for the GitHub commit-status flood fix.

The bug: ``sync_ado_statuses_to_github`` re-POSTed every ADO status to GitHub on
every reconcile cycle without dedup. Long-lived PRs accumulated identical
statuses on the same head SHA + context, eventually hitting GitHub's hard
1000-statuses-per-(SHA, context) cap and 422-failing forever, with the warning
re-emitted dozens of times per minute.

The fix: dedup at the POST site against ``StatusMirror`` (last successful
state/description/target_url), and treat the 422 ``"maximum number of statuses"``
body as terminal by setting ``StatusMirror.exhausted_at``.

These tests pin both halves.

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


class _FakeAzure:
    def __init__(self, statuses: list[dict]):
        self.statuses = statuses

    def list_pr_statuses(self, *_args, **_kwargs):
        return list(self.statuses)


class _StatusTestBase(unittest.TestCase):
    def setUp(self) -> None:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import (
            database,
            models,  # noqa: F401  (registers tables)
        )
        from ado_gh_sync.config import Settings
        from ado_gh_sync.database import Base
        from ado_gh_sync.models import PullRequestMap, RepoPair, StatusMirror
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
        self._PullRequestMap = PullRequestMap
        self._StatusMirror = StatusMirror

        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.engine = SyncEngine(self.settings)
        # Avoid the GitHub installation token round-trip.
        mock.patch.object(self.engine, 'get_installation_id', return_value=12345).start()
        self.addCleanup(mock.patch.stopall)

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
            pr_map = PullRequestMap(
                repo_pair_id=pair.id,
                ado_pull_request_id=17968,
                gh_pull_number=42,
                source_ref='refs/heads/feature',
                target_ref='refs/heads/main',
                last_synced_head_sha='46a7d10e642d239d94fb48581e6a567f60ff9ba5',
            )
            session.add(pr_map)
            session.flush()
            self.pr_map_id = pr_map.id

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()

    def _ado_pr(self, *, head_sha: str = '46a7d10e642d239d94fb48581e6a567f60ff9ba5'):
        return {
            'pullRequestId': 17968,
            'lastMergeSourceCommit': {'commitId': head_sha},
            'reviewers': [],
        }

    def _ado_status(
        self,
        name='codecoverage',
        state='succeeded',
        description='ok',
        target_url='https://ado/build/1',
        *,
        id=None,
        genre=None,
    ):
        payload = {
            'state': state,
            'description': description,
            'targetUrl': target_url,
            'context': {'genre': genre if genre is not None else name, 'name': name},
        }
        if id is not None:
            payload['id'] = id
        return payload

    def _run_sync(self, ado_pr, ado_statuses, *, create_side_effect=None):

        fake_azure = _FakeAzure(ado_statuses)
        post_calls: list[dict] = []

        def _create(
            installation_id, owner, repo, sha, *, state, context, description=None, target_url=None
        ):
            post_calls.append(
                {
                    'sha': sha,
                    'context': context,
                    'state': state,
                    'description': description,
                    'target_url': target_url,
                }
            )
            if create_side_effect is not None:
                exc = create_side_effect(post_calls)
                if exc is not None:
                    raise exc
            return {'id': len(post_calls)}

        with (
            mock.patch.object(self.engine, 'azure', fake_azure),
            mock.patch.object(
                self.engine.github, 'create_commit_status', side_effect=_create
            ) as mock_create,
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                pr_map = session.get(self._PullRequestMap, self.pr_map_id)
                self.engine.sync_ado_statuses_to_github(session, pair, pr_map, ado_pr)
        return post_calls, mock_create

    def _mirrors(self):
        from sqlalchemy import select

        with self._database.session_scope() as session:
            return session.scalars(select(self._StatusMirror)).all()


class StatusDedupTests(_StatusTestBase):
    # ---------------- Tests ----------------

    def test_first_post_seeds_mirror_and_calls_create_commit_status(self) -> None:
        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status()]

        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(mock_create.call_count, 1)
        mirrors = self._mirrors()
        self.assertEqual(len(mirrors), 1)
        m = mirrors[0]
        self.assertEqual(m.context, 'ado-status/codecoverage/codecoverage')
        self.assertEqual(m.last_state, 'success')
        self.assertEqual(m.last_description, 'ok')
        self.assertEqual(m.last_target_url, 'https://ado/build/1')
        self.assertIsNone(m.exhausted_at)

    def test_identical_repost_is_skipped(self) -> None:
        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status()]

        self._run_sync(ado_pr, ado_statuses)  # seed
        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(post_calls, [])
        self.assertEqual(mock_create.call_count, 0)

    def test_state_drift_reposts(self) -> None:
        ado_pr = self._ado_pr()
        self._run_sync(ado_pr, [self._ado_status(state='succeeded')])
        post_calls, _ = self._run_sync(ado_pr, [self._ado_status(state='failed')])
        self.assertEqual(len(post_calls), 1)
        # Confirm the mirror reflects the new state.
        m = self._mirrors()[0]
        self.assertEqual(m.last_state, 'failure')

    def test_description_drift_reposts(self) -> None:
        ado_pr = self._ado_pr()
        self._run_sync(ado_pr, [self._ado_status(description='86%')])
        post_calls, _ = self._run_sync(ado_pr, [self._ado_status(description='87%')])
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(self._mirrors()[0].last_description, '87%')

    def test_target_url_drift_reposts(self) -> None:
        ado_pr = self._ado_pr()
        self._run_sync(ado_pr, [self._ado_status(target_url='https://ado/build/1')])
        post_calls, _ = self._run_sync(ado_pr, [self._ado_status(target_url='https://ado/build/2')])
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(self._mirrors()[0].last_target_url, 'https://ado/build/2')

    def test_max_statuses_422_sets_exhausted_at_and_no_op_next_call(self) -> None:
        from ado_gh_sync.clients_github import GitHubError

        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status()]
        body = (
            'GitHub API POST /repos/o/r/statuses/46a7d10e642d239d94fb48581e6a567f60ff9ba5 failed: '
            '422 {"message":"Validation Failed","errors":"Validation failed: '
            'This SHA and context has reached the maximum number of statuses."}'
        )
        post_calls, _ = self._run_sync(
            ado_pr,
            ado_statuses,
            create_side_effect=lambda calls: GitHubError(body),
        )
        self.assertEqual(len(post_calls), 1)
        mirrors = self._mirrors()
        self.assertEqual(len(mirrors), 1)
        self.assertIsNotNone(mirrors[0].exhausted_at)

        # Next call must be a no-op.
        post_calls_2, mock_create_2 = self._run_sync(ado_pr, ado_statuses)
        self.assertEqual(post_calls_2, [])
        self.assertEqual(mock_create_2.call_count, 0)

    def test_no_commit_found_422_preserves_existing_dead_sha_path(self) -> None:
        from ado_gh_sync.clients_github import GitHubError

        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status(name='a'), self._ado_status(name='b')]
        body = (
            'GitHub API POST /repos/o/r/statuses/46a7d10e642d239d94fb48581e6a567f60ff9ba5 failed: '
            '422 {"message":"Validation Failed","errors":"No commit found for SHA: 46a7..."}'
        )
        post_calls, _ = self._run_sync(
            ado_pr,
            ado_statuses,
            create_side_effect=lambda calls: GitHubError(body),
        )
        # First POST raises "No commit found" → loop short-circuits, second status not attempted.
        self.assertEqual(len(post_calls), 1)
        # PullRequestMap.metadata_json should now hold dead_head_sha.
        with self._database.session_scope() as session:
            pr_map = session.get(self._PullRequestMap, self.pr_map_id)
            self.assertEqual(
                (pr_map.metadata_json or {}).get('dead_head_sha'),
                '46a7d10e642d239d94fb48581e6a567f60ff9ba5',
            )

    def test_other_4xx_does_not_update_mirror(self) -> None:
        from ado_gh_sync.clients_github import GitHubError

        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status()]
        body = (
            'GitHub API POST /repos/o/r/statuses/46a7d10e642d239d94fb48581e6a567f60ff9ba5 failed: '
            '500 {"message":"Server Error"}'
        )
        post_calls, _ = self._run_sync(
            ado_pr,
            ado_statuses,
            create_side_effect=lambda calls: GitHubError(body),
        )
        self.assertEqual(len(post_calls), 1)
        # No mirror row was created — next cycle must retry.
        self.assertEqual(self._mirrors(), [])

    def test_echo_recorded_after_successful_post(self) -> None:
        from sqlalchemy import select

        from ado_gh_sync.models import EchoOperation

        ado_pr = self._ado_pr()
        ado_statuses = [self._ado_status()]
        self._run_sync(ado_pr, ado_statuses)

        with self._database.session_scope() as session:
            echoes = session.scalars(
                select(EchoOperation).where(EchoOperation.category == 'status')
            ).all()
        self.assertEqual(len(echoes), 1)
        self.assertEqual(echoes[0].source_system, 'ado')
        self.assertEqual(echoes[0].target_system, 'gh')
        self.assertIn('46a7d10e642d239d94fb48581e6a567f60ff9ba5', echoes[0].resource_key)
        self.assertIn('ado-status/codecoverage/codecoverage', echoes[0].resource_key)


class HistoryCollapseTests(_StatusTestBase):
    """ADO's `GET /pullRequests/{id}/statuses` returns full history (one row per POST).

    Without a client-side collapse-to-latest-per-context step, walking the history
    re-POSTs to GitHub on every iteration: the `_post_with_dedup` mirror reflects only
    the *previous write*, so each successive historical row appears "different" and
    trips a fresh create_commit_status. Long-lived PRs hit GitHub's 1000-cap per
    (commit SHA, context) and the status badge freezes for the life of the commit.

    These tests pin the collapse: latest row (by ADO `id`, per-PR monotonic integer)
    per sanitized GH context wins; everything else is dropped before the post loop.
    """

    def test_multi_row_history_collapses_to_one_post(self) -> None:
        ado_pr = self._ado_pr()
        ado_statuses = [
            self._ado_status(
                id=1, state='pending', description='start', target_url='https://ado/build/1'
            ),
            self._ado_status(
                id=2, state='succeeded', description='73.1%', target_url='https://ado/build/1'
            ),
            self._ado_status(
                id=3, state='succeeded', description='73.4%', target_url='https://ado/build/2'
            ),
        ]

        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0]['state'], 'success')
        self.assertEqual(post_calls[0]['description'], '73.4%')
        self.assertEqual(post_calls[0]['target_url'], 'https://ado/build/2')
        mirrors = self._mirrors()
        self.assertEqual(len(mirrors), 1)
        self.assertEqual(mirrors[0].last_description, '73.4%')
        self.assertEqual(mirrors[0].last_target_url, 'https://ado/build/2')

    def test_max_id_wins_regardless_of_list_order(self) -> None:
        # ADO does not guarantee response sort order; the collapse must not assume
        # statuses[-1] is the latest.
        ado_pr = self._ado_pr()
        ado_statuses = [
            self._ado_status(
                id=3, state='succeeded', description='final', target_url='https://ado/build/3'
            ),
            self._ado_status(
                id=1, state='pending', description='start', target_url='https://ado/build/1'
            ),
            self._ado_status(
                id=2, state='succeeded', description='middle', target_url='https://ado/build/2'
            ),
        ]

        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(post_calls[0]['description'], 'final')
        self.assertEqual(post_calls[0]['target_url'], 'https://ado/build/3')

    def test_sanitization_collision_collapses_to_one_post(self) -> None:
        # `sanitize_context_component` maps `foo:bar` and `foo-bar` both to `foo-bar`.
        # Two raw ADO tuples that collide on the GH context must collapse before the
        # post loop, otherwise both writes hit the same GH context and overwrite each
        # other on every cycle — the same bug class at smaller scale.
        ado_pr = self._ado_pr()
        ado_statuses = [
            self._ado_status(id=1, genre='foo:bar', name='x', description='older'),
            self._ado_status(id=2, genre='foo-bar', name='x', description='newer'),
        ]

        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(post_calls[0]['context'], 'ado-status/foo-bar/x')
        self.assertEqual(post_calls[0]['description'], 'newer')

    def test_missing_id_treated_as_zero(self) -> None:
        # Defensive: real ADO always returns `id`, but a missing/None id must lose
        # against any present id rather than crashing or arbitrarily winning.
        ado_pr = self._ado_pr()
        ado_statuses = [
            self._ado_status(state='succeeded', description='no-id'),  # id omitted
            self._ado_status(id=1, state='succeeded', description='with-id'),
        ]

        post_calls, mock_create = self._run_sync(ado_pr, ado_statuses)

        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(post_calls[0]['description'], 'with-id')


if __name__ == '__main__':
    unittest.main()

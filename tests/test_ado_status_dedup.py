"""Regression tests for the ADO PR-status flood fix (GH->ADO direction).

The bug: ``sync_github_statuses_to_ado`` re-POSTed every GitHub combined-status
and check-run to ADO on every reconcile cycle and webhook trigger without
dedup. Long-lived PRs accumulated identical statuses on the same head SHA +
context, eventually hitting ADO's hard 10000-statuses-per-pull-request cap and
500-failing forever with the warning re-emitted dozens of times per minute:

    Failed syncing Azure PR ... CodeReviewTooManyStatusRecords ...
    'Cursor-Bugbot' ... Maximum count of statuses per review is 10000.

The fix: dedup at the POST site against ``AdoPrStatusMirror`` (last successful
state/description/target_url), treat the 500 ``CodeReviewTooManyStatusRecords``
body as terminal by setting ``PullRequestMap.metadata_json['ado_statuses_exhausted_at']``,
and collapse multi-row check_run history to one row per sanitized name by
max(id) before the post loop. These tests pin all of those.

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


class _FakeGitHub:
    def __init__(self, combined_statuses: list[dict], check_runs: list[dict]):
        self.combined = {'statuses': combined_statuses}
        self.check_runs = list(check_runs)

    def get_combined_status(self, *_args, **_kwargs):
        return dict(self.combined)

    def list_check_runs(self, *_args, **_kwargs):
        return list(self.check_runs)


class _AdoStatusTestBase(unittest.TestCase):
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
        from ado_gh_sync.models import AdoPrStatusMirror, PullRequestMap, RepoPair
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
        self._AdoPrStatusMirror = AdoPrStatusMirror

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
                ado_pull_request_id=19113,
                gh_pull_number=4,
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

    def _gh_pr(self, *, head_sha: str = '46a7d10e642d239d94fb48581e6a567f60ff9ba5'):
        return {
            'number': 4,
            'head': {'sha': head_sha, 'repo': {'full_name': 'o/r'}},
        }

    def _gh_status(
        self,
        context='Cursor-Bugbot',
        state='success',
        description='ok',
        target_url='https://gh/check/1',
    ):
        return {
            'context': context,
            'state': state,
            'description': description,
            'target_url': target_url,
        }

    def _gh_check_run(
        self,
        name='ci-build',
        id=1,
        status='completed',
        conclusion='success',
        title='ok',
        html_url='https://gh/run/1',
        details_url=None,
    ):
        return {
            'id': id,
            'name': name,
            'status': status,
            'conclusion': conclusion,
            'output': {'title': title},
            'html_url': html_url,
            'details_url': details_url,
        }

    def _run_sync(self, *, combined_statuses=None, check_runs=None, create_side_effect=None):
        fake_github = _FakeGitHub(combined_statuses or [], check_runs or [])
        post_calls: list[dict] = []

        def _create(
            organization,
            project,
            repository_id,
            pull_request_id,
            *,
            state,
            genre,
            name,
            description=None,
            target_url=None,
        ):
            post_calls.append(
                {
                    'pr_id': pull_request_id,
                    'state': state,
                    'genre': genre,
                    'name': name,
                    'description': description,
                    'target_url': target_url,
                }
            )
            if create_side_effect is not None:
                exc = create_side_effect(post_calls)
                if exc is not None:
                    raise exc
            return {'id': len(post_calls)}

        gh_pr = self._gh_pr()
        with (
            mock.patch.object(self.engine, 'github', fake_github),
            mock.patch.object(
                self.engine.azure, 'create_pr_status', side_effect=_create
            ) as mock_create,
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                pr_map = session.get(self._PullRequestMap, self.pr_map_id)
                self.engine.sync_github_statuses_to_ado(session, pair, pr_map, gh_pr)
        return post_calls, mock_create

    def _mirrors(self):
        from sqlalchemy import select

        with self._database.session_scope() as session:
            return session.scalars(select(self._AdoPrStatusMirror)).all()

    def _pr_metadata(self):
        with self._database.session_scope() as session:
            pr_map = session.get(self._PullRequestMap, self.pr_map_id)
            return dict(pr_map.metadata_json or {})


class AdoStatusDedupTests(_AdoStatusTestBase):
    def test_first_post_seeds_mirror_and_calls_create_pr_status(self) -> None:
        post_calls, mock_create = self._run_sync(combined_statuses=[self._gh_status()])

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(mock_create.call_count, 1)
        mirrors = self._mirrors()
        self.assertEqual(len(mirrors), 1)
        m = mirrors[0]
        self.assertEqual(m.context_genre, 'github-sync')
        self.assertEqual(m.context_name, 'Cursor-Bugbot')
        self.assertEqual(
            m.last_state, 'succeeded'
        )  # map_github_conclusion_to_ado_state('success', 'success')
        self.assertEqual(m.last_description, 'ok')
        self.assertEqual(m.last_target_url, 'https://gh/check/1')

    def test_identical_repost_is_skipped(self) -> None:
        self._run_sync(combined_statuses=[self._gh_status()])  # seed
        post_calls, mock_create = self._run_sync(combined_statuses=[self._gh_status()])

        self.assertEqual(post_calls, [])
        self.assertEqual(mock_create.call_count, 0)

    def test_state_drift_reposts(self) -> None:
        self._run_sync(combined_statuses=[self._gh_status(state='success')])
        post_calls, _ = self._run_sync(combined_statuses=[self._gh_status(state='failure')])
        self.assertEqual(len(post_calls), 1)
        # Confirm the mirror reflects the new state.
        m = self._mirrors()[0]
        self.assertEqual(m.last_state, 'failed')  # map_github_conclusion_to_ado_state mapping

    def test_description_drift_reposts(self) -> None:
        self._run_sync(combined_statuses=[self._gh_status(description='73%')])
        post_calls, _ = self._run_sync(combined_statuses=[self._gh_status(description='74%')])
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(self._mirrors()[0].last_description, '74%')

    def test_target_url_drift_reposts(self) -> None:
        self._run_sync(combined_statuses=[self._gh_status(target_url='https://gh/check/1')])
        post_calls, _ = self._run_sync(
            combined_statuses=[self._gh_status(target_url='https://gh/check/2')]
        )
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(self._mirrors()[0].last_target_url, 'https://gh/check/2')

    def test_max_statuses_500_sets_exhausted_at_on_pr_map_and_no_op_next_call(self) -> None:
        from ado_gh_sync.clients_azure import AzureDevOpsError

        body = (
            'Azure DevOps API POST git/repositories/a4b4d078/pullRequests/19113/statuses '
            'failed: 500 {"$id":"1","innerException":null,"message":"Unable to create new '
            'status with name \'Cursor-Bugbot\' for the review with ID \'19113\'. Maximum '
            'count of statuses per review is 10000.","typeName":"Microsoft.VisualStudio.'
            'Services.CodeReview.Server.CodeReviewTooManyStatusRecords, '
            'Microsoft.VisualStudio.Services.CodeReview.Server",'
            '"typeKey":"CodeReviewTooManyStatusRecords","errorCode":0,"eventId":3000}'
        )
        post_calls, _ = self._run_sync(
            combined_statuses=[self._gh_status()],
            create_side_effect=lambda calls: AzureDevOpsError(body),
        )
        self.assertEqual(len(post_calls), 1)
        # Mirror was NOT updated (failure path).
        self.assertEqual(self._mirrors(), [])
        # PR-wide exhaustion flag was set.
        self.assertIsNotNone(self._pr_metadata().get('ado_statuses_exhausted_at'))

        # Next call must be a no-op.
        post_calls_2, mock_create_2 = self._run_sync(combined_statuses=[self._gh_status()])
        self.assertEqual(post_calls_2, [])
        self.assertEqual(mock_create_2.call_count, 0)

    def test_max_statuses_500_aborts_remaining_posts_in_same_cycle(self) -> None:
        from ado_gh_sync.clients_azure import AzureDevOpsError

        body = '500 ... CodeReviewTooManyStatusRecords ... Maximum count of statuses per review is 10000.'
        post_calls, _ = self._run_sync(
            combined_statuses=[
                self._gh_status(context='Cursor-Bugbot'),
                self._gh_status(context='lint'),
                self._gh_status(context='tests'),
            ],
            create_side_effect=lambda calls: AzureDevOpsError(body),
        )
        # Only one POST attempted; the closure returned False and aborted the loop.
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0]['name'], 'Cursor-Bugbot')
        # Exhaustion flag set after the first failure.
        self.assertIsNotNone(self._pr_metadata().get('ado_statuses_exhausted_at'))

    def test_other_500_does_not_update_mirror_or_set_exhausted(self) -> None:
        from ado_gh_sync.clients_azure import AzureDevOpsError

        body = 'Azure DevOps API POST .../statuses failed: 500 {"message":"Server Error"}'
        post_calls, _ = self._run_sync(
            combined_statuses=[self._gh_status()],
            create_side_effect=lambda calls: AzureDevOpsError(body),
        )
        self.assertEqual(len(post_calls), 1)
        # No mirror row (transient retry path).
        self.assertEqual(self._mirrors(), [])
        # No exhaustion flag (generic 500, not the typeKey).
        self.assertNotIn('ado_statuses_exhausted_at', self._pr_metadata())

    def test_skips_ado_status_and_ado_review_prefixed_contexts(self) -> None:
        # These prefixes are owned by the reverse-direction mirror — re-mirroring them
        # back to ADO would loop. The filter must run BEFORE _post_with_dedup.
        post_calls, _ = self._run_sync(
            combined_statuses=[
                self._gh_status(context='ado-status/codecoverage/codecoverage'),
                self._gh_status(context='ado-review/me'),
                self._gh_status(context='Cursor-Bugbot'),
            ]
        )
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0]['name'], 'Cursor-Bugbot')

    def test_no_echo_recorded_after_successful_post(self) -> None:
        # Pin the no-echo invariant. ADO has no symmetric webhook on status POSTs
        # (status changes flow as part of git.pullrequest.updated, which we need for
        # other reasons), so an echo recorded here would have no symmetric consumer
        # and would just bloat echo_operations. A future contributor must not
        # casually add record_echo to this path.
        from sqlalchemy import select

        from ado_gh_sync.models import EchoOperation

        self._run_sync(combined_statuses=[self._gh_status()])

        with self._database.session_scope() as session:
            echoes = session.scalars(
                select(EchoOperation).where(
                    EchoOperation.source_system == 'gh',
                    EchoOperation.target_system == 'ado',
                    EchoOperation.category == 'status',
                )
            ).all()
        self.assertEqual(echoes, [])

    def test_does_not_post_when_pr_already_exhausted(self) -> None:
        # Set the flag directly, then run sync — no GitHub fetch and no POST should
        # happen. This is the steady-state path for an exhausted PR.
        from datetime import datetime

        with self._database.session_scope() as session:
            pr_map = session.get(self._PullRequestMap, self.pr_map_id)
            pr_map.metadata_json = {'ado_statuses_exhausted_at': datetime.utcnow().isoformat()}
            session.add(pr_map)

        post_calls, mock_create = self._run_sync(combined_statuses=[self._gh_status()])
        self.assertEqual(post_calls, [])
        self.assertEqual(mock_create.call_count, 0)


class CheckRunCollapseTests(_AdoStatusTestBase):
    """GitHub /commits/{sha}/check-runs returns multiple rows per name when a workflow
    is re-run (same name, different id). Walking history and POSTing every row chews
    through ADO's 10000-per-PR cap quickly. These tests pin the collapse: latest row
    (by GitHub `id`, per-PR monotonic) per sanitized name wins.
    """

    def test_multi_row_check_run_history_collapses_to_one_post_per_name(self) -> None:
        post_calls, mock_create = self._run_sync(
            check_runs=[
                self._gh_check_run(name='ci-build', id=1, conclusion='failure', title='attempt-1'),
                self._gh_check_run(name='ci-build', id=2, conclusion='failure', title='attempt-2'),
                self._gh_check_run(name='ci-build', id=3, conclusion='success', title='final'),
            ]
        )
        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0]['name'], 'ci-build')
        self.assertEqual(post_calls[0]['description'], 'final')

    def test_check_run_collapse_max_id_wins_regardless_of_list_order(self) -> None:
        # GitHub does not guarantee response sort order; the collapse must not assume
        # check_runs[-1] is the latest.
        post_calls, mock_create = self._run_sync(
            check_runs=[
                self._gh_check_run(name='ci-build', id=3, conclusion='success', title='final'),
                self._gh_check_run(name='ci-build', id=1, conclusion='failure', title='attempt-1'),
                self._gh_check_run(name='ci-build', id=2, conclusion='failure', title='attempt-2'),
            ]
        )
        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(post_calls[0]['description'], 'final')

    def test_check_run_collapse_after_sanitization_collision(self) -> None:
        # `sanitize_context_component` may map two distinct raw names to the same GH
        # context (e.g. 'foo:bar' and 'foo-bar' both -> 'foo-bar'). The collapse runs
        # on the sanitized name so a single POST wins.
        post_calls, mock_create = self._run_sync(
            check_runs=[
                self._gh_check_run(name='foo:bar', id=1, title='older'),
                self._gh_check_run(name='foo-bar', id=2, title='newer'),
            ]
        )
        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(post_calls[0]['name'], 'foo-bar')
        self.assertEqual(post_calls[0]['description'], 'newer')


if __name__ == '__main__':
    unittest.main()

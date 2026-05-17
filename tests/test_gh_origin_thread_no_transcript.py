"""Regression tests for the GH-origin thread echo loop.

The bug: a plain GitHub PR comment was correctly mirrored to ADO as a new
general thread, but then the same content was mirrored *back* to GitHub as
an "Azure DevOps thread mirror" transcript -- duplicating the user's own
comment. Two paths could produce this duplicate:

1. The inbound ADO ``ms.vss-code.git-pullrequest-comment-event`` webhook,
   when the EchoOperation row hadn't committed yet (race) or had expired.
2. The periodic reconciler, which bypasses the dispatcher entirely and
   walks every thread on every PR via ``sync_ado_thread_to_github``.

The fix has two layers, both pinned here:

* ``markers.render_ado_general_thread_transcript`` filters out comments
  whose body still carries our ``source: "gh"`` marker. If every non-deleted
  comment is GH-origin, the renderer returns ``''``.
* ``_sync_ado_general_thread_to_github`` bails out when the rendered body
  is empty -- no GitHub issue comment is created or updated.
* ``_dispatch_ado_event`` extracts the marker from
  ``resource.comment.content`` and short-circuits before any DB lookup or
  ADO REST call when the marker says ``source: "gh"``.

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


class _Base(unittest.TestCase):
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
        from ado_gh_sync.models import PullRequestMap, RepoPair, ThreadMap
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
        self._ThreadMap = ThreadMap

        self.settings = Settings(_env_file=None, azdo_pat='dummy')
        self.engine = SyncEngine(self.settings)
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
                last_synced_head_sha='abc123',
            )
            session.add(pr_map)
            session.flush()
            self.pr_map_id = pr_map.id
            thread_map = ThreadMap(
                repo_pair_id=pair.id,
                pull_request_map_id=pr_map.id,
                ado_thread_id=10894,
                ado_thread_kind='general',
            )
            session.add(thread_map)
            session.flush()
            self.thread_map_id = thread_map.id

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()


class TranscriptRendererFilterTests(_Base):
    """Direct tests on ``render_ado_general_thread_transcript``."""

    def _gh_marked_comment(self, comment_id: int = 1, body: str = 'bugbot run'):
        # Reuse the production renderer so the marker shape stays in sync.
        from ado_gh_sync.markers import render_comment_from_github

        rendered = render_comment_from_github(
            comment={
                'id': 9001,
                'user': {'login': 'bot-mirror'},
                'body': body,
                'created_at': '2026-04-28T14:14:04Z',
            },
            repo_pair_id=self.pair_id,
            pr_number=42,
            extra={'type': 'general-root'},
        )
        return {
            'id': comment_id,
            'author': {'displayName': 'Bot Mirror', 'uniqueName': 'bot-mirror'},
            'publishedDate': '2026-04-28T14:14:27Z',
            'content': rendered,
        }

    def _ado_native_comment(self, comment_id: int = 2, body: str = 'looks good to me'):
        return {
            'id': comment_id,
            'author': {'displayName': 'ADO Reviewer', 'uniqueName': 'reviewer@example.com'},
            'publishedDate': '2026-04-28T14:20:00Z',
            'content': body,
        }

    def test_pure_gh_origin_thread_returns_empty(self) -> None:
        from ado_gh_sync.markers import render_ado_general_thread_transcript

        thread = {
            'id': 10894,
            'status': 'active',
            'comments': [self._gh_marked_comment()],
        }
        body = render_ado_general_thread_transcript(thread, self.pair_id, 17968)
        self.assertEqual(body, '')

    def test_mixed_thread_filters_gh_marked_comment(self) -> None:
        from ado_gh_sync.markers import render_ado_general_thread_transcript

        thread = {
            'id': 10894,
            'status': 'active',
            'comments': [
                self._gh_marked_comment(comment_id=1, body='bugbot run'),
                self._ado_native_comment(comment_id=2, body='ack, kicking the bot'),
            ],
        }
        body = render_ado_general_thread_transcript(thread, self.pair_id, 17968)
        self.assertNotEqual(body, '')
        self.assertIn('Azure DevOps thread mirror', body)
        self.assertIn('ack, kicking the bot', body)
        # The original GH content must NOT be re-emitted onto GitHub.
        self.assertNotIn('bugbot run', body)
        self.assertNotIn('Mirrored from GitHub', body)

    def test_pure_ado_thread_renders_normally(self) -> None:
        from ado_gh_sync.markers import render_ado_general_thread_transcript

        thread = {
            'id': 10894,
            'status': 'active',
            'comments': [
                self._ado_native_comment(comment_id=1, body='first ado comment'),
                self._ado_native_comment(comment_id=2, body='second ado comment'),
            ],
        }
        body = render_ado_general_thread_transcript(thread, self.pair_id, 17968)
        self.assertIn('first ado comment', body)
        self.assertIn('second ado comment', body)

    def test_deleted_gh_marked_comment_does_not_count(self) -> None:
        from ado_gh_sync.markers import render_ado_general_thread_transcript

        gh = self._gh_marked_comment()
        gh['isDeleted'] = True
        thread = {'id': 10894, 'status': 'active', 'comments': [gh]}
        body = render_ado_general_thread_transcript(thread, self.pair_id, 17968)
        # No non-deleted comments at all -> empty body.
        self.assertEqual(body, '')


class GeneralThreadSyncGuardTests(_Base):
    """Tests that ``_sync_ado_general_thread_to_github`` no-ops when the
    rendered body is empty (i.e. every comment was a GH-origin mirror)."""

    def _gh_marked_comment(self, comment_id: int = 1):
        from ado_gh_sync.markers import render_comment_from_github

        return {
            'id': comment_id,
            'author': {'displayName': 'Bot Mirror', 'uniqueName': 'bot-mirror'},
            'publishedDate': '2026-04-28T14:14:27Z',
            'content': render_comment_from_github(
                comment={
                    'id': 9001,
                    'user': {'login': 'bot-mirror'},
                    'body': 'bugbot run',
                    'created_at': '2026-04-28T14:14:04Z',
                },
                repo_pair_id=self.pair_id,
                pr_number=42,
                extra={'type': 'general-root'},
            ),
        }

    def _ado_native_comment(self, comment_id: int = 2, body: str = 'native'):
        return {
            'id': comment_id,
            'author': {'displayName': 'ADO Reviewer', 'uniqueName': 'reviewer@example.com'},
            'publishedDate': '2026-04-28T14:20:00Z',
            'content': body,
        }

    def _run(self, thread: dict):
        with (
            mock.patch.object(self.engine.github, 'create_issue_comment') as create_mock,
            mock.patch.object(self.engine.github, 'update_issue_comment') as update_mock,
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                pr_map = session.get(self._PullRequestMap, self.pr_map_id)
                thread_map = session.get(self._ThreadMap, self.thread_map_id)
                self.engine._sync_ado_general_thread_to_github(
                    session,
                    pair,
                    pr_map,
                    thread_map,
                    thread,
                    installation_id=12345,
                )
        return create_mock, update_mock

    def test_pure_gh_origin_thread_does_not_create_transcript(self) -> None:
        thread = {'id': 10894, 'status': 1, 'comments': [self._gh_marked_comment()]}
        create_mock, update_mock = self._run(thread)
        create_mock.assert_not_called()
        update_mock.assert_not_called()

        # And the thread_map.gh_issue_comment_id is still unset.
        with self._database.session_scope() as session:
            tm = session.get(self._ThreadMap, self.thread_map_id)
            self.assertIsNone(tm.gh_issue_comment_id)

    def test_mixed_thread_creates_transcript_without_duplicate_root(self) -> None:
        thread = {
            'id': 10894,
            'status': 1,
            'comments': [
                self._gh_marked_comment(comment_id=1),
                self._ado_native_comment(comment_id=2, body='ack, kicking the bot'),
            ],
        }

        def _fake_create(installation_id, owner, repo, pr_number, body):
            return {'id': 555, '_body': body}

        with mock.patch.object(
            self.engine.github, 'create_issue_comment', side_effect=_fake_create
        ) as create_mock:
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                pr_map = session.get(self._PullRequestMap, self.pr_map_id)
                thread_map = session.get(self._ThreadMap, self.thread_map_id)
                self.engine._sync_ado_general_thread_to_github(
                    session,
                    pair,
                    pr_map,
                    thread_map,
                    thread,
                    installation_id=12345,
                )
        create_mock.assert_called_once()
        body = create_mock.call_args.args[4]
        self.assertIn('ack, kicking the bot', body)
        self.assertNotIn('bugbot run', body)
        with self._database.session_scope() as session:
            tm = session.get(self._ThreadMap, self.thread_map_id)
            self.assertEqual(tm.gh_issue_comment_id, 555)


class DispatcherMarkerGateTests(_Base):
    """Tests that ``_dispatch_ado_event`` short-circuits on a GH-origin marker
    *before* doing any DB work or ADO REST round-trips."""

    def _payload(self, content: str):
        return {
            'resource': {
                'comment': {
                    'id': 7,
                    'threadId': 10894,
                    'content': content,
                },
                'pullRequest': {'pullRequestId': 17968},
            },
        }

    def test_gh_marker_short_circuits(self) -> None:
        from ado_gh_sync.markers import render_comment_from_github

        body = render_comment_from_github(
            comment={
                'id': 9001,
                'user': {'login': 'bot-mirror'},
                'body': 'bugbot run',
                'created_at': '2026-04-28T14:14:04Z',
            },
            repo_pair_id=self.pair_id,
            pr_number=42,
        )
        with (
            mock.patch.object(self.engine.azure, 'get_pull_request') as get_pr_mock,
            mock.patch.object(self.engine, 'sync_ado_pr_to_github') as sync_mock,
        ):
            self.engine._dispatch_ado_event(
                'ms.vss-code.git-pullrequest-comment-event',
                self.pair_id,
                'org',
                'proj',
                'repo-id',
                self._payload(body),
            )
        get_pr_mock.assert_not_called()
        sync_mock.assert_not_called()

    def test_ado_native_comment_proceeds(self) -> None:
        with (
            mock.patch.object(
                self.engine.azure, 'get_pull_request', return_value={'pullRequestId': 17968}
            ) as get_pr_mock,
            mock.patch.object(self.engine, 'sync_ado_pr_to_github') as sync_mock,
        ):
            self.engine._dispatch_ado_event(
                'ms.vss-code.git-pullrequest-comment-event',
                self.pair_id,
                'org',
                'proj',
                'repo-id',
                self._payload('plain ado-native comment, no marker'),
            )
        get_pr_mock.assert_called_once()
        sync_mock.assert_called_once()


if __name__ == '__main__':
    unittest.main()

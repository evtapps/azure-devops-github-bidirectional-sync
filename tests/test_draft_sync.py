"""Regression tests for ADO -> GitHub draft state synchronization.

Bug context: when an ADO PR transitions between draft and ready-for-review,
the GitHub mirror was not updated. GitHub's REST PATCH does not toggle the
`draft` field after creation; only the GraphQL mutations
`markPullRequestReadyForReview` and `convertPullRequestToDraft` can. These
tests pin that the engine emits the right mutation for every relevant
(ado.isDraft, gh.draft, gh.state) combination.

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


class DraftSyncTests(unittest.TestCase):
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
        from ado_gh_sync.models import PullRequestMap, RepoPair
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
            session.add(
                PullRequestMap(
                    repo_pair_id=self.pair_id,
                    ado_pull_request_id=42,
                    gh_pull_number=7,
                    source_ref='refs/heads/feature',
                    target_ref='refs/heads/main',
                    ado_status='active',
                )
            )
            session.flush()

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()

    def _ado_pr(self, *, is_draft: bool, status: str = 'active') -> dict:
        return {
            'pullRequestId': 42,
            'title': 'Test PR',
            'status': status,
            'isDraft': is_draft,
            'sourceRefName': 'refs/heads/feature',
            'targetRefName': 'refs/heads/main',
            'lastUpdatedDate': '2026-04-27T18:30:06.447Z',
            'lastMergeSourceCommit': {'commitId': 'abc123'},
            'description': 'body',
        }

    def _gh_pr(self, *, draft: bool, state: str = 'open') -> dict:
        return {
            'number': 7,
            'node_id': 'PR_node_xyz',
            'title': 'Test PR',
            'body': '<!-- placeholder -->',
            'draft': draft,
            'state': state,
            'merged_at': None,
            'base': {'ref': 'main'},
            'head': {'ref': 'feature', 'sha': 'abc123'},
        }

    def _drive_sync(self, ado_pr, gh_pr):
        """Run sync_ado_pr_to_github with engine collaborators stubbed.

        Returns ``(mark_ready_mock, convert_draft_mock)``.
        """
        with (
            mock.patch.object(self.engine, 'get_installation_id', return_value=12345),
            mock.patch.object(self.engine, 'reconcile_refs'),
            mock.patch.object(self.engine, 'sync_ado_threads_to_github'),
            mock.patch.object(self.engine, 'sync_ado_statuses_to_github'),
            mock.patch.object(self.engine, 'sync_github_statuses_to_ado'),
            mock.patch.object(self.engine.github, 'get_installation_token', return_value='token'),
            mock.patch.object(self.engine.github, 'get_pull', return_value=gh_pr),
            mock.patch.object(self.engine.github, 'update_pull', return_value=gh_pr),
            mock.patch.object(self.engine.github, 'mark_pull_ready_for_review') as mock_mark_ready,
            mock.patch.object(self.engine.github, 'convert_pull_to_draft') as mock_convert_draft,
            mock.patch.object(self.engine.github, 'request_reviewers'),
        ):
            with self._database.session_scope() as session:
                pair = session.get(self._RepoPair, self.pair_id)
                self.engine.sync_ado_pr_to_github(session, pair, ado_pr)
        return mock_mark_ready, mock_convert_draft

    def test_ado_ready_gh_draft_marks_pull_ready(self) -> None:
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=False),
            self._gh_pr(draft=True),
        )
        mark_ready.assert_called_once_with(12345, 'PR_node_xyz')
        convert_draft.assert_not_called()

    def test_ado_draft_gh_ready_converts_to_draft(self) -> None:
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=True),
            self._gh_pr(draft=False),
        )
        convert_draft.assert_called_once_with(12345, 'PR_node_xyz')
        mark_ready.assert_not_called()

    def test_both_draft_no_mutation(self) -> None:
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=True),
            self._gh_pr(draft=True),
        )
        mark_ready.assert_not_called()
        convert_draft.assert_not_called()

    def test_both_ready_no_mutation(self) -> None:
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=False),
            self._gh_pr(draft=False),
        )
        mark_ready.assert_not_called()
        convert_draft.assert_not_called()

    def test_closed_pr_skipped_even_when_drift(self) -> None:
        # Even when ADO says ready and the mirror is still draft, a closed GitHub PR
        # rejects either mutation, so the block must be a no-op.
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=False),
            self._gh_pr(draft=True, state='closed'),
        )
        mark_ready.assert_not_called()
        convert_draft.assert_not_called()

    def test_missing_node_id_skipped(self) -> None:
        # Defensive: if GitHub's response is missing node_id for any reason,
        # don't NPE — log and skip.
        gh_pr = self._gh_pr(draft=True)
        gh_pr.pop('node_id')
        mark_ready, convert_draft = self._drive_sync(
            self._ado_pr(is_draft=False),
            gh_pr,
        )
        mark_ready.assert_not_called()
        convert_draft.assert_not_called()


if __name__ == '__main__':
    unittest.main()

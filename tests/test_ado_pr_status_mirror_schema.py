"""Regression tests for the ``ado_pr_status_mirrors`` table schema.

The ADO PR-status flood incident: the engine was re-POSTing identical statuses
to ADO every reconcile cycle, accumulating against ADO's 10000-per-PR cap and
500-failing forever. ``AdoPrStatusMirror`` is the persistent dedup record for
the GH->ADO direction. These tests pin the schema contract.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(REPO_ROOT / '.test-mirror-root'))


class AdoPrStatusMirrorSchemaTests(unittest.TestCase):
    def setUp(self) -> None:
        from sqlalchemy import create_engine, inspect
        from sqlalchemy.pool import StaticPool

        from ado_gh_sync import models  # noqa: F401  (populates Base.metadata)
        from ado_gh_sync.database import Base

        self._sqlalchemy_inspect = inspect
        self._engine = create_engine(
            'sqlite+pysqlite:///:memory:',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(self._engine)

    def tearDown(self) -> None:
        self._engine.dispose()

    def test_create_all_creates_ado_pr_status_mirrors_table(self) -> None:
        inspector = self._sqlalchemy_inspect(self._engine)
        self.assertIn('ado_pr_status_mirrors', inspector.get_table_names())
        cols = {c['name'] for c in inspector.get_columns('ado_pr_status_mirrors')}
        for required in {
            'id',
            'repo_pair_id',
            'ado_pull_request_id',
            'sha',
            'context_genre',
            'context_name',
            'last_state',
            'last_description',
            'last_target_url',
            'last_posted_at',
            'created_at',
            'updated_at',
        }:
            self.assertIn(required, cols)

    def test_apply_pending_migrations_is_no_op_for_new_table(self) -> None:
        from ado_gh_sync.database import apply_pending_migrations

        before = {
            c['name']
            for c in self._sqlalchemy_inspect(self._engine).get_columns('ado_pr_status_mirrors')
        }
        apply_pending_migrations(self._engine)
        after = {
            c['name']
            for c in self._sqlalchemy_inspect(self._engine).get_columns('ado_pr_status_mirrors')
        }
        self.assertEqual(before, after)

    def test_unique_constraint_blocks_duplicate_natural_key(self) -> None:
        from sqlalchemy.exc import IntegrityError
        from sqlalchemy.orm import sessionmaker

        from ado_gh_sync.models import AdoPrStatusMirror, RepoPair

        Session = sessionmaker(bind=self._engine, future=True)
        with Session() as session:
            session.add(
                RepoPair(
                    id=1,
                    name='p',
                    gh_owner='o',
                    gh_repo='r',
                    ado_organization='org',
                    ado_project='proj',
                    ado_repository_id='repo-id',
                    ado_repository_name='rname',
                )
            )
            session.flush()
            session.add(
                AdoPrStatusMirror(
                    repo_pair_id=1,
                    ado_pull_request_id=19113,
                    sha='abc123',
                    context_genre='github-sync',
                    context_name='Cursor-Bugbot',
                    last_state='succeeded',
                    last_posted_at=datetime.utcnow(),
                )
            )
            session.commit()

        with Session() as session:
            session.add(
                AdoPrStatusMirror(
                    repo_pair_id=1,
                    ado_pull_request_id=19113,
                    sha='abc123',
                    context_genre='github-sync',
                    context_name='Cursor-Bugbot',
                    last_state='failed',
                    last_posted_at=datetime.utcnow(),
                )
            )
            with self.assertRaises(IntegrityError):
                session.commit()

    def test_repo_pair_cascade_deletes_ado_pr_status_mirrors(self) -> None:
        from sqlalchemy import select
        from sqlalchemy.orm import sessionmaker

        from ado_gh_sync.models import AdoPrStatusMirror, RepoPair

        Session = sessionmaker(bind=self._engine, future=True)
        with Session() as session:
            pair = RepoPair(
                id=1,
                name='p',
                gh_owner='o',
                gh_repo='r',
                ado_organization='org',
                ado_project='proj',
                ado_repository_id='repo-id',
                ado_repository_name='rname',
            )
            session.add(pair)
            session.flush()
            session.add(
                AdoPrStatusMirror(
                    repo_pair_id=1,
                    ado_pull_request_id=19113,
                    sha='abc123',
                    context_genre='github-sync',
                    context_name='Cursor-Bugbot',
                    last_state='succeeded',
                )
            )
            session.commit()

        # SQLite needs PRAGMA foreign_keys=ON for cascade. Open a fresh connection
        # with the pragma set so we exercise the same cascade semantics Postgres uses.
        with self._engine.connect() as conn:
            conn.exec_driver_sql('PRAGMA foreign_keys = ON')
            conn.exec_driver_sql('DELETE FROM repo_pairs WHERE id = 1')
            conn.commit()

        with Session() as session:
            remaining = session.scalars(select(AdoPrStatusMirror)).all()
        self.assertEqual(remaining, [])


if __name__ == '__main__':
    unittest.main()

"""Regression tests for ``apply_pending_migrations``.

The 2026-04-28 production incident: a release added three nullable columns to
``pull_request_maps`` (``last_synced_ado_pr_updated_at`` etc.). Operators ran
``python -m ado_gh_sync init-db`` per the deploy doc, but ``Base.metadata.create_all``
is a no-op for tables that already exist — the columns were never added, and every
reconcile cycle errored with::

    psycopg.errors.UndefinedColumn: column pull_request_maps.last_synced_at does not exist

These tests pin the contract that ``apply_pending_migrations`` brings the live
schema into line with the ORM by ALTER-TABLE-ADD-COLUMN-ing missing nullable
columns, and that re-running it on an already-migrated database is a no-op.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


class ApplyPendingMigrationsTests(unittest.TestCase):
    def setUp(self) -> None:
        from sqlalchemy import create_engine, inspect
        from sqlalchemy.pool import StaticPool

        self._sqlalchemy_inspect = inspect
        self._engine = create_engine(
            'sqlite+pysqlite:///:memory:',
            connect_args={'check_same_thread': False},
            poolclass=StaticPool,
            future=True,
        )
        # Pretend the production DB is on the *old* schema by creating
        # `pull_request_maps` without the three columns added in the 2026-04
        # release. Columns we keep are the ones that existed before.
        with self._engine.begin() as conn:
            conn.exec_driver_sql(
                """
                CREATE TABLE repo_pairs (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    gh_owner VARCHAR(255) NOT NULL,
                    gh_repo VARCHAR(255) NOT NULL,
                    gh_installation_id BIGINT,
                    ado_organization VARCHAR(255) NOT NULL,
                    ado_project VARCHAR(255) NOT NULL,
                    ado_repository_id VARCHAR(255) NOT NULL,
                    ado_repository_name VARCHAR(255) NOT NULL,
                    default_branch VARCHAR(255) NOT NULL DEFAULT 'refs/heads/main',
                    protected_branch_patterns_json JSON NOT NULL DEFAULT '[]',
                    allow_github_feature_branch_pushes BOOLEAN NOT NULL DEFAULT 1,
                    allow_github_pr_creation BOOLEAN NOT NULL DEFAULT 1,
                    allow_github_close_to_ado BOOLEAN NOT NULL DEFAULT 0,
                    allow_github_merge_to_ado BOOLEAN NOT NULL DEFAULT 0,
                    enabled BOOLEAN NOT NULL DEFAULT 1,
                    metadata_json JSON NOT NULL DEFAULT '{}',
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
            conn.exec_driver_sql(
                """
                CREATE TABLE pull_request_maps (
                    id INTEGER PRIMARY KEY,
                    repo_pair_id INTEGER NOT NULL REFERENCES repo_pairs(id) ON DELETE CASCADE,
                    ado_pull_request_id BIGINT NOT NULL,
                    gh_pull_number BIGINT NOT NULL,
                    origin VARCHAR(32) NOT NULL DEFAULT 'ado',
                    source_ref VARCHAR(255) NOT NULL,
                    target_ref VARCHAR(255) NOT NULL,
                    ado_status VARCHAR(64),
                    gh_state VARCHAR(64),
                    last_synced_head_sha VARCHAR(64),
                    last_note TEXT,
                    completed_merge_strategy VARCHAR(64),
                    metadata_json JSON NOT NULL DEFAULT '{}',
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL
                )
                """
            )
            # Insert one realistic pre-migration row so we exercise the path
            # where ALTER TABLE has to coexist with existing data.
            conn.exec_driver_sql(
                """
                INSERT INTO repo_pairs (
                    id, name, gh_owner, gh_repo, ado_organization, ado_project,
                    ado_repository_id, ado_repository_name, created_at, updated_at
                ) VALUES (1, 'p', 'o', 'r', 'org', 'proj', 'repo-id', 'rname', '2026-04-01 00:00:00', '2026-04-01 00:00:00')
                """
            )
            conn.exec_driver_sql(
                """
                INSERT INTO pull_request_maps (
                    id, repo_pair_id, ado_pull_request_id, gh_pull_number,
                    source_ref, target_ref, ado_status, last_synced_head_sha,
                    created_at, updated_at
                ) VALUES (1, 1, 18873, 7, 'refs/heads/feature', 'refs/heads/main', 'active', 'abc123',
                          '2026-04-01 00:00:00', '2026-04-01 00:00:00')
                """
            )

        # Confirm the new columns are absent before migration — this is the bug condition.
        cols = {
            c['name']
            for c in self._sqlalchemy_inspect(self._engine).get_columns('pull_request_maps')
        }
        self.assertNotIn('last_synced_ado_pr_updated_at', cols)
        self.assertNotIn('last_synced_threads_revision', cols)
        self.assertNotIn('last_synced_at', cols)

    def tearDown(self) -> None:
        self._engine.dispose()

    def test_adds_missing_nullable_columns(self) -> None:
        from ado_gh_sync.database import apply_pending_migrations

        apply_pending_migrations(self._engine)

        cols = {
            c['name']
            for c in self._sqlalchemy_inspect(self._engine).get_columns('pull_request_maps')
        }
        self.assertIn('last_synced_ado_pr_updated_at', cols)
        self.assertIn('last_synced_threads_revision', cols)
        self.assertIn('last_synced_at', cols)

    def test_existing_rows_preserved_with_null_for_new_columns(self) -> None:
        from ado_gh_sync.database import apply_pending_migrations

        apply_pending_migrations(self._engine)

        with self._engine.connect() as conn:
            row = conn.exec_driver_sql(
                'SELECT ado_pull_request_id, last_synced_head_sha, '
                'last_synced_ado_pr_updated_at, last_synced_threads_revision, last_synced_at '
                'FROM pull_request_maps WHERE id = 1'
            ).one()
        self.assertEqual(row[0], 18873)
        self.assertEqual(row[1], 'abc123')
        self.assertIsNone(row[2])
        self.assertIsNone(row[3])
        self.assertIsNone(row[4])

    def test_idempotent_on_second_run(self) -> None:
        from ado_gh_sync.database import apply_pending_migrations

        apply_pending_migrations(self._engine)
        # Second run should be a no-op — no errors, no changes.
        apply_pending_migrations(self._engine)

        cols = {
            c['name']
            for c in self._sqlalchemy_inspect(self._engine).get_columns('pull_request_maps')
        }
        self.assertIn('last_synced_at', cols)

    def test_skips_tables_that_dont_exist_yet(self) -> None:
        # If a table is missing entirely, create_all should handle it; the migration
        # helper must not crash when iterating.
        from ado_gh_sync.database import apply_pending_migrations

        with self._engine.begin() as conn:
            conn.exec_driver_sql('DROP TABLE pull_request_maps')

        apply_pending_migrations(self._engine)  # no-op for the missing table; must not raise

        cols = {c['name'] for c in self._sqlalchemy_inspect(self._engine).get_columns('repo_pairs')}
        self.assertIn('id', cols)


if __name__ == '__main__':
    unittest.main()

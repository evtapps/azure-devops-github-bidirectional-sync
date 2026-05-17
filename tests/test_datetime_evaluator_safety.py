"""Regression tests for the SQLAlchemy `synchronize_session='evaluate'` aware/naive
datetime mismatch.

Production failure: `Reconcile failed for pair_id=1: can't compare offset-naive
and offset-aware datetimes`, raised inside SQLAlchemy's in-Python WHERE
evaluator (`bulk_persistence` -> `evaluator.evaluate`) — *not* inside Postgres.
SQL never executed.

Mechanism: writers (`_persist_status_mirror`, `_mark_status_exhausted`,
`record_echo`) set datetime columns via aware `utils.utcnow()` and the in-memory
ORM attribute is aware. Pruners (`_prune_status_mirrors`, `prune_echoes`) issued
bulk DELETEs whose default `synchronize_session='evaluate'` walked the identity
map and Python-compared each row's aware attribute against a naive cutoff -> TypeError.

Fix: pass `execution_options={'synchronize_session': False}` so the evaluator is
skipped and the comparison happens in SQL.

These tests pin the contract by reproducing the exact in-session conditions and
asserting the prune call does not raise.
"""

from __future__ import annotations

import os
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(REPO_ROOT / '.test-mirror-root'))


def _aware_now() -> datetime:
    return datetime.now(UTC)


def _naive_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class _BaseInMemoryDB(unittest.TestCase):
    """Spin up a fresh in-memory SQLite + SyncEngine, swap database.ENGINE so any
    `database.session_scope()` calls go through the test DB. Mirrors the pattern
    already used by `test_status_dedup.py`.
    """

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
            expire_on_commit=False,  # mirrors production; means aware attrs stay aware mid-session
        )
        self._database = database
        self._RepoPair = RepoPair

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

    def tearDown(self) -> None:
        self._database.ENGINE = self._original_engine
        self._database.SessionLocal = self._original_session_local
        self._test_engine.dispose()


class PruneStatusMirrorsTests(_BaseInMemoryDB):
    """`SyncEngine._prune_status_mirrors` must not raise when in-session
    StatusMirror rows have aware `last_posted_at` values, which is the actual
    state after `_persist_status_mirror` has run earlier in the same cycle.
    """

    def _insert_mirror(self, sha: str, *, last_posted_at, exhausted_at=None, state='success'):
        from ado_gh_sync.models import StatusMirror

        with self._database.session_scope() as session:
            session.add(
                StatusMirror(
                    repo_pair_id=self.pair_id,
                    gh_owner='o',
                    gh_repo='r',
                    sha=sha,
                    context=f'ctx-{sha}',
                    last_state=state,
                    last_posted_at=last_posted_at,
                    exhausted_at=exhausted_at,
                )
            )

    def _all_mirrors(self):
        from sqlalchemy import select

        from ado_gh_sync.models import StatusMirror

        with self._database.session_scope() as session:
            return [m.sha for m in session.scalars(select(StatusMirror)).all()]

    def _run_prune(self, *, in_session_aware_writes: bool):
        """Optionally simulate an in-cycle aware write, then run the prune.
        Returns the metadata dict used so callers can assert on its mutations.
        """
        from ado_gh_sync.models import StatusMirror

        with self._database.session_scope() as session:
            pair = session.get(self._RepoPair, self.pair_id)
            # CRITICAL: SQLAlchemy's session.identity_map holds weak references.
            # Without a strong reference here, freshly-added rows get GC'd before
            # the evaluator walks them — and the bug only fires when the evaluator
            # finds a StatusMirror with an aware `last_posted_at` in the identity
            # map. Production reproduces this naturally because real call paths
            # (`_persist_status_mirror`) keep references to the mirror via
            # local variables and the surrounding method frame.
            held_refs = []
            if in_session_aware_writes:
                # Mirrors what _persist_status_mirror does: sets last_posted_at
                # to an aware datetime via utils.utcnow(). The instance lands in
                # the identity map with an aware Python attribute.
                m = StatusMirror(
                    repo_pair_id=pair.id,
                    gh_owner='o',
                    gh_repo='r',
                    sha='in-session',
                    context='ctx-in-session',
                    last_state='success',
                    last_posted_at=_aware_now(),
                )
                session.add(m)
                held_refs.append(m)
                session.flush()
            metadata = dict(pair.metadata_json or {})
            # Ensure the time-based throttle does not skip the prune.
            metadata.pop('last_status_mirror_prune_at', None)
            self.engine._prune_status_mirrors(session, pair, metadata)
            return metadata

    # ---------------- Regression: the failing path ----------------

    def test_prune_does_not_raise_when_in_session_mirror_has_aware_last_posted_at(self) -> None:
        # This is the exact production scenario: a reconcile cycle posted a status
        # (writer assigned aware utcnow() to last_posted_at), then reached the
        # prune step. Without the fix, SQLAlchemy's in-Python evaluator compares
        # aware-vs-naive and raises TypeError.
        # With the fix (synchronize_session=False), the DELETE goes straight to SQL.
        old = _aware_now() - timedelta(days=120)
        self._insert_mirror('old-aware', last_posted_at=old)

        # Should not raise. In-session aware row + naive cutoff would have raised
        # under the default synchronize_session='evaluate'.
        self._run_prune(in_session_aware_writes=True)

        remaining = set(self._all_mirrors())
        self.assertIn('in-session', remaining)
        self.assertNotIn('old-aware', remaining)

    def test_prune_does_not_raise_with_naive_last_posted_at(self) -> None:
        # Belt-and-suspenders: when prior cycles persisted last_posted_at and the
        # session re-reads them naive (because the column is TIMESTAMP WITHOUT
        # TIME ZONE), prune should still be fine. SQLite gives us back whatever
        # we wrote, which is a useful negative control even though the real
        # production driver is psycopg.
        self._insert_mirror('old-naive', last_posted_at=_naive_now() - timedelta(days=120))
        self._insert_mirror('fresh-naive', last_posted_at=_naive_now() - timedelta(days=1))

        self._run_prune(in_session_aware_writes=False)

        remaining = set(self._all_mirrors())
        self.assertIn('fresh-naive', remaining)
        self.assertNotIn('old-naive', remaining)

    # ---------------- WHERE-clause correctness ----------------

    def test_prune_skips_rows_with_null_last_posted_at(self) -> None:
        # exhausted_at-only rows (set by _mark_status_exhausted before any post
        # ever succeeded) have NULL last_posted_at. They must survive prune so
        # we keep suppressing future POSTs to the dead (sha, context).
        self._insert_mirror('null-last-posted', last_posted_at=None, exhausted_at=_aware_now())

        self._run_prune(in_session_aware_writes=False)

        self.assertIn('null-last-posted', set(self._all_mirrors()))

    def test_prune_skips_rows_where_exhausted_at_is_set(self) -> None:
        # Rows whose terminal 422 fired (exhausted_at != NULL) should be kept
        # regardless of age — losing them re-introduces one wasted POST per SHA.
        # The WHERE filters `exhausted_at IS NULL`, so an exhausted row with an
        # ancient last_posted_at must survive.
        self._insert_mirror(
            'exhausted-old',
            last_posted_at=_aware_now() - timedelta(days=400),
            exhausted_at=_aware_now() - timedelta(days=300),
        )

        self._run_prune(in_session_aware_writes=False)

        self.assertIn('exhausted-old', set(self._all_mirrors()))

    def test_prune_keeps_rows_within_90_days(self) -> None:
        self._insert_mirror('day-1', last_posted_at=_aware_now() - timedelta(days=1))
        self._insert_mirror('day-89', last_posted_at=_aware_now() - timedelta(days=89))

        self._run_prune(in_session_aware_writes=False)

        remaining = set(self._all_mirrors())
        self.assertEqual(remaining, {'day-1', 'day-89'})

    def test_prune_throttled_by_full_reconcile_interval(self) -> None:
        # If `last_status_mirror_prune_at` is set within
        # `full_reconcile_interval_seconds`, the function returns early without
        # issuing a DELETE.
        self._insert_mirror('old', last_posted_at=_aware_now() - timedelta(days=400))

        with self._database.session_scope() as session:
            pair = session.get(self._RepoPair, self.pair_id)
            # Pretend we pruned 1 second ago. The default
            # `full_reconcile_interval_seconds` is 1800, so this should throttle.
            metadata = dict(pair.metadata_json or {})
            metadata['last_status_mirror_prune_at'] = (
                _naive_now() - timedelta(seconds=1)
            ).isoformat()
            pair.metadata_json = metadata
            session.add(pair)
            self.engine._prune_status_mirrors(session, pair, metadata)

        # The old row was NOT deleted because the throttle skipped the prune.
        self.assertIn('old', set(self._all_mirrors()))

    def test_prune_records_metadata_timestamp(self) -> None:
        # After a non-throttled run, metadata['last_status_mirror_prune_at'] must
        # be set so the next call observes the throttle.
        self._insert_mirror('any', last_posted_at=_aware_now() - timedelta(days=1))

        with self._database.session_scope() as session:
            pair = session.get(self._RepoPair, self.pair_id)
            metadata = dict(pair.metadata_json or {})
            metadata.pop('last_status_mirror_prune_at', None)
            self.engine._prune_status_mirrors(session, pair, metadata)
            self.assertIn('last_status_mirror_prune_at', metadata)
            # Round-trip the iso string to confirm it's parseable.
            ts = metadata['last_status_mirror_prune_at']
            datetime.fromisoformat(ts)


class PruneEchoesTests(_BaseInMemoryDB):
    """`SyncEngine.prune_echoes` is the second site that delete-evaluates a
    datetime column (`EchoOperation.expires_at`). `record_echo` writes an aware
    `expires_at` via `ttl_deadline` -> `utcnow()`, so the in-session attribute
    is aware; the previous default `synchronize_session='evaluate'` would compare
    aware-vs-aware in same session (works) but aware-vs-naive after the row had
    been re-read from a naive Postgres column in a later session — same TypeError
    class. Fix is symmetric: `synchronize_session=False`.
    """

    def _insert_echo(self, key: str, *, expires_at):
        from ado_gh_sync.models import EchoOperation

        with self._database.session_scope() as session:
            session.add(
                EchoOperation(
                    source_system='ado',
                    target_system='gh',
                    category='comment',
                    resource_key=key,
                    repo_pair_id=self.pair_id,
                    expires_at=expires_at,
                )
            )

    def _all_echo_keys(self):
        from sqlalchemy import select

        from ado_gh_sync.models import EchoOperation

        with self._database.session_scope() as session:
            return [e.resource_key for e in session.scalars(select(EchoOperation)).all()]

    # ---------------- Regression: the failing path ----------------

    def test_prune_does_not_raise_when_in_session_echo_has_aware_expires_at(self) -> None:
        # Reproduces the failing path: prune_echoes does
        # `delete(EchoOperation).where(EchoOperation.expires_at < utcnow())`
        # where utcnow() is aware. If the identity map contains an EchoOperation
        # whose `expires_at` is naive (because it was previously persisted to a
        # `TIMESTAMP WITHOUT TIME ZONE` column and re-read this session), the
        # default `synchronize_session='evaluate'` walks that row and compares
        # naive-vs-aware -> TypeError.
        # We trigger that here by inserting+committing the echo in one session
        # (so the underlying SQLite DateTime column strips tz), then in a fresh
        # session we explicitly LOAD it (`session.scalars(...).first()`), keep a
        # strong reference (identity_map is weak), then call prune_echoes.
        from sqlalchemy import select

        from ado_gh_sync.models import EchoOperation

        self._insert_echo('expired-1', expires_at=_aware_now() - timedelta(seconds=600))

        with self._database.session_scope() as session:
            # Explicitly load the previously-committed row so it sits in the
            # identity_map with a NAIVE expires_at (SQLite, like Postgres
            # TIMESTAMP WITHOUT TIME ZONE, drops tz on roundtrip).
            loaded = session.scalars(
                select(EchoOperation).where(EchoOperation.resource_key == 'expired-1')
            ).first()
            self.assertIsNotNone(loaded)
            assert loaded.expires_at.tzinfo is None  # confirms the precondition for the bug

            self.engine.prune_echoes(session)
            # Reference loaded after the call so weak-ref GC cannot drop it before
            # the evaluator would have walked it.
            del loaded

        keys = set(self._all_echo_keys())
        self.assertNotIn('expired-1', keys)

    def test_prune_keeps_unexpired_echoes(self) -> None:
        self._insert_echo('fresh-1', expires_at=_aware_now() + timedelta(seconds=600))
        self._insert_echo('fresh-2', expires_at=_aware_now() + timedelta(seconds=600))

        with self._database.session_scope() as session:
            self.engine.prune_echoes(session)

        self.assertEqual(set(self._all_echo_keys()), {'fresh-1', 'fresh-2'})

    def test_prune_handles_naive_expires_at_without_typeerror(self) -> None:
        # Defends against the symmetric SQLite-naive case (mimics what real
        # Postgres returns from a TIMESTAMP WITHOUT TIME ZONE column).
        self._insert_echo('expired-naive', expires_at=_naive_now() - timedelta(seconds=600))

        with self._database.session_scope() as session:
            self.engine.prune_echoes(session)

        self.assertNotIn('expired-naive', set(self._all_echo_keys()))


class SynchronizeSessionFalseContractTests(_BaseInMemoryDB):
    """Belt-and-suspenders: assert the production source explicitly opts out of
    `synchronize_session='evaluate'` for the two known failing sites, so a
    future refactor cannot silently re-introduce the bug class.

    These are source-level tests because the runtime tests above already cover
    behavior; this one prevents a refactor that "looks fine" but quietly removes
    the execution_options.
    """

    def test_prune_status_mirrors_uses_synchronize_session_false(self) -> None:
        from pathlib import Path

        src = Path(__file__).resolve().parent.parent / 'src' / 'ado_gh_sync' / 'sync_engine.py'
        text = src.read_text()
        # Window the search to the function body to avoid cross-function false matches.
        marker = 'def _prune_status_mirrors('
        body = text[text.index(marker) : text.index('def ', text.index(marker) + len(marker))]
        self.assertIn('StatusMirror', body)
        self.assertIn("'synchronize_session': False", body)

    def test_prune_echoes_uses_synchronize_session_false(self) -> None:
        from pathlib import Path

        src = Path(__file__).resolve().parent.parent / 'src' / 'ado_gh_sync' / 'sync_engine.py'
        text = src.read_text()
        marker = 'def prune_echoes('
        body = text[text.index(marker) : text.index('def ', text.index(marker) + len(marker))]
        self.assertIn('EchoOperation', body)
        self.assertIn("'synchronize_session': False", body)


if __name__ == '__main__':
    unittest.main()

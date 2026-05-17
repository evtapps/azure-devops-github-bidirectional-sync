"""Regression tests for the per-PR change-detection skip predicate.

The predicate `should_skip_ado_pr_sync` is what lets the periodic
reconciler avoid re-issuing ~10–30 GitHub API calls per cycle for PRs
that haven't actually changed. A bug here either causes API budget
exhaustion (false-negative: never skips) or stale mirrors
(false-positive: skips when state genuinely drifted).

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

from ado_gh_sync.models import PullRequestMap  # noqa: E402
from ado_gh_sync.sync_engine import parse_ado_iso, should_skip_ado_pr_sync  # noqa: E402


def _make_mapping(**overrides) -> PullRequestMap:
    base = dict(
        repo_pair_id=1,
        ado_pull_request_id=42,
        gh_pull_number=7,
        source_ref='refs/heads/feature',
        target_ref='refs/heads/main',
        ado_status='active',
        last_synced_head_sha='abc123',
        last_synced_ado_pr_updated_at=parse_ado_iso('2026-04-27T18:30:06.447Z'),
        last_synced_threads_revision=parse_ado_iso('2026-04-27T18:00:00.000Z'),
    )
    base.update(overrides)
    return PullRequestMap(**base)


def _make_ado_pr(**overrides) -> dict:
    base = {
        'pullRequestId': 42,
        'status': 'active',
        'lastUpdatedDate': '2026-04-27T18:30:06.447Z',
        'lastMergeSourceCommit': {'commitId': 'abc123'},
    }
    base.update(overrides)
    return base


class ShouldSkipAdoPrSyncTests(unittest.TestCase):
    def test_all_signals_match_returns_clean(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertTrue(should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True))

    def test_feature_flag_disabled_always_dirty(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=False)
        )

    def test_no_mapping_is_dirty(self) -> None:
        ado_pr = _make_ado_pr()
        self.assertFalse(should_skip_ado_pr_sync(None, ado_pr, None, feature_enabled=True))

    def test_null_cached_head_sha_is_dirty(self) -> None:
        mapping = _make_mapping(last_synced_head_sha=None)
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_null_cached_pr_updated_at_is_dirty(self) -> None:
        mapping = _make_mapping(last_synced_ado_pr_updated_at=None)
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_null_cached_threads_revision_is_dirty(self) -> None:
        mapping = _make_mapping(last_synced_threads_revision=None)
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_null_cached_status_is_dirty(self) -> None:
        mapping = _make_mapping(ado_status=None)
        ado_pr = _make_ado_pr()
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_head_sha_drifted_is_dirty(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr(lastMergeSourceCommit={'commitId': 'def456'})
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_status_drifted_is_dirty(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr(status='completed')
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_pr_updated_at_drifted_is_dirty(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr(lastUpdatedDate='2026-04-27T19:00:00.000Z')
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True)
        )

    def test_threads_revision_drifted_is_dirty(self) -> None:
        mapping = _make_mapping()
        ado_pr = _make_ado_pr()
        drifted_rev = parse_ado_iso('2026-04-27T19:30:00.000Z')
        self.assertFalse(
            should_skip_ado_pr_sync(mapping, ado_pr, drifted_rev, feature_enabled=True)
        )

    def test_lastmergecommit_falls_back_when_lastmergesourcecommit_missing(self) -> None:
        mapping = _make_mapping(last_synced_head_sha='zzz999')
        ado_pr = _make_ado_pr(lastMergeSourceCommit=None, lastMergeCommit={'commitId': 'zzz999'})
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertTrue(should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True))

    def test_status_int_to_string_normalization(self) -> None:
        mapping = _make_mapping(ado_status='active')
        ado_pr = _make_ado_pr(status=1)  # ADO sometimes returns int 1
        threads_rev = parse_ado_iso('2026-04-27T18:00:00.000Z')
        self.assertTrue(should_skip_ado_pr_sync(mapping, ado_pr, threads_rev, feature_enabled=True))


class ParseAdoIsoTests(unittest.TestCase):
    def test_parses_z_suffixed_timestamp(self) -> None:
        result = parse_ado_iso('2026-04-27T18:30:06.447Z')
        self.assertIsNotNone(result)
        self.assertIsNone(result.tzinfo)
        self.assertEqual(result.year, 2026)
        self.assertEqual(result.hour, 18)

    def test_returns_none_on_garbage(self) -> None:
        self.assertIsNone(parse_ado_iso('not-a-date'))
        self.assertIsNone(parse_ado_iso(None))
        self.assertIsNone(parse_ado_iso(''))

    def test_two_z_strings_with_same_instant_are_equal(self) -> None:
        a = parse_ado_iso('2026-04-27T18:30:06.447Z')
        b = parse_ado_iso('2026-04-27T18:30:06.447+00:00')
        self.assertEqual(a, b)


if __name__ == '__main__':
    unittest.main()

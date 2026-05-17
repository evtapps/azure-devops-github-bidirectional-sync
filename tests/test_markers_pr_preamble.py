"""Regression tests for the PR-description self-healing strip.

The previous render pipeline only stripped the `<!-- ado-gh-sync ... -->`
HTML-comment marker; the visible italic preamble (`---\\n_Mirrored from..._`)
survived round-trips, so each ADO↔GH webhook bounce stacked another preamble
on top of the description and eventually consumed the user's content.

These tests pin the new strip helper and the render function that uses it.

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

from ado_gh_sync.markers import (  # noqa: E402
    PR_PREAMBLE_PATTERN,
    render_pr_body_from_ado,
    strip_pr_mirror_artifacts,
)

ADO_PREAMBLE = (
    '---\n'
    '_Mirrored from Azure DevOps PR #19110. Azure DevOps is the authoritative system for PR state, approvals, '
    'branch policy, and merge completion._'
)
GH_PREAMBLE = (
    '---\n'
    '_Mirrored from GitHub PR #5. Azure DevOps remains authoritative for protected branches '
    'and merge completion._'
)
ADO_MARKER = '<!-- ado-gh-sync {"v":1,"type":"pr","source":"ado","repo_pair_id":1,"ado_pull_request_id":19110} -->'
GH_MARKER = (
    '<!-- ado-gh-sync {"v":1,"type":"pr","source":"gh","repo_pair_id":1,"gh_pull_number":5} -->'
)


class StripPrMirrorArtifactsTests(unittest.TestCase):
    def test_empty_input_returns_empty(self) -> None:
        self.assertEqual(strip_pr_mirror_artifacts(None), '')
        self.assertEqual(strip_pr_mirror_artifacts(''), '')

    def test_single_ado_preamble_with_marker_strips_to_original(self) -> None:
        original = 'Hello world\n\nLook here'
        body = f'{original}\n\n{ADO_PREAMBLE}\n\n{ADO_MARKER}'
        self.assertEqual(strip_pr_mirror_artifacts(body), original)

    def test_single_gh_preamble_with_marker_strips_to_original(self) -> None:
        original = 'Hello world'
        body = f'{original}\n\n{GH_PREAMBLE}\n\n{GH_MARKER}'
        self.assertEqual(strip_pr_mirror_artifacts(body), original)

    def test_stacked_screenshot_state_strips_to_original(self) -> None:
        # Mirrors the visible state in the !19110 screenshot: original content
        # was lost and replaced by 4 stacked preambles that round-tripped while
        # the GH→ADO description path was active. After the fix, this whole
        # body should collapse back to whatever non-preamble content remains
        # (here we keep the user's content prefixed to verify positional
        # safety).
        original = 'Original user description\nwith two lines.'
        body = (
            f'{original}\n\n'
            f'{ADO_PREAMBLE}\n\n'
            f'{GH_PREAMBLE}\n\n'
            f'{ADO_PREAMBLE}\n\n'
            f'{GH_PREAMBLE}\n\n'
            f'{ADO_MARKER}'
        )
        self.assertEqual(strip_pr_mirror_artifacts(body), original)

    def test_marker_only_with_no_preamble_strips_marker(self) -> None:
        body = f'Some content\n\n{ADO_MARKER}'
        self.assertEqual(strip_pr_mirror_artifacts(body), 'Some content')

    def test_user_authored_italic_does_not_match(self) -> None:
        # User content that resembles but is NOT our preamble must survive.
        # Anchor: the regex requires `---\\n_Mirrored from `; without that
        # exact prefix, italic content is left alone.
        user_text = 'Notes:\n\n---\n_This is my own italic line._\n\nMore content'
        self.assertEqual(strip_pr_mirror_artifacts(user_text), user_text)

    def test_user_text_starting_with_horizontal_rule_survives(self) -> None:
        user_text = '---\n# Heading\n\nUser content'
        self.assertEqual(strip_pr_mirror_artifacts(user_text), user_text)


class RenderPrBodyFromAdoIdempotencyTests(unittest.TestCase):
    """`render_pr_body_from_ado` must produce the same output regardless of
    whether the ADO description it reads is clean or already polluted by a
    prior preamble. This is the property that lets the system self-heal after
    the operator manually cleans a stacked PR description back to original.
    """

    def test_clean_description_renders_with_one_preamble(self) -> None:
        ado_pr = {'pullRequestId': 19110, 'description': 'Hello world'}
        rendered = render_pr_body_from_ado(ado_pr, repo_pair_id=1)
        self.assertEqual(rendered.count('_Mirrored from Azure DevOps PR #'), 1)
        self.assertIn('Hello world', rendered)
        self.assertIn('<!-- ado-gh-sync', rendered)

    def test_polluted_description_renders_with_one_preamble(self) -> None:
        # Simulate an ADO description that still has a stale preamble + marker
        # (e.g. a partially-cleaned PR, or one mid-recovery). The render
        # output must contain exactly one preamble, not two.
        ado_pr = {
            'pullRequestId': 19110,
            'description': f'Hello world\n\n{GH_PREAMBLE}\n\n{GH_MARKER}',
        }
        rendered = render_pr_body_from_ado(ado_pr, repo_pair_id=1)
        self.assertEqual(rendered.count('_Mirrored from'), 1)
        self.assertEqual(rendered.count('_Mirrored from Azure DevOps PR #'), 1)
        self.assertIn('Hello world', rendered)
        self.assertNotIn('GitHub PR', rendered)

    def test_render_is_fixed_point_under_repeated_application(self) -> None:
        # The key property: re-rendering against an output that was previously
        # rendered must produce an identical body. This is what stops the
        # reconciler/webhook loop from accumulating preambles even if the
        # idempotency check at the call site ever regresses.
        ado_pr = {'pullRequestId': 19110, 'description': 'Hello world'}
        first = render_pr_body_from_ado(ado_pr, repo_pair_id=1)

        # Pretend the rendered body somehow ended up back in the ADO
        # description field (which is the loop scenario).
        ado_pr2 = {'pullRequestId': 19110, 'description': first}
        second = render_pr_body_from_ado(ado_pr2, repo_pair_id=1)

        self.assertEqual(first, second)


class PrPreamblePatternTests(unittest.TestCase):
    def test_pattern_matches_ado_variant(self) -> None:
        body = f'Body\n\n{ADO_PREAMBLE}\n'
        self.assertIsNotNone(PR_PREAMBLE_PATTERN.search(body))

    def test_pattern_matches_gh_variant(self) -> None:
        body = f'Body\n\n{GH_PREAMBLE}\n'
        self.assertIsNotNone(PR_PREAMBLE_PATTERN.search(body))

    def test_pattern_does_not_match_user_italic_without_anchor(self) -> None:
        body = '---\n_My own italics._\n'
        self.assertIsNone(PR_PREAMBLE_PATTERN.search(body))


if __name__ == '__main__':
    unittest.main()

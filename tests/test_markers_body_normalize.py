"""Regression tests for the body-normalization pipeline.

Covers ``ado_gh_sync.body_normalize`` (rule pipeline + three rules) and the
single integration touchpoint in ``ado_gh_sync.markers.render_comment_from_github``
where the GH→ADO normalize call is wired in.

Running these tests::

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ado_gh_sync.body_normalize import (  # noqa: E402
    normalize_for_ado,
    normalize_for_github,
)
from ado_gh_sync.markers import (  # noqa: E402
    extract_marker,
    render_comment_from_github,
)

# The full body the user reported in the bug, minus the trailing marker (which
# is stripped before normalization runs).
CURSOR_SAMPLE = (
    '<!-- BUGBOT_REVIEW -->\n'
    'Cursor Bugbot has reviewed your changes and found 2 potential issues.\n\n\n\n'
    '<!-- BUGBOT_FIX_ALL -->\n'
    '<a href="https://cursor.com/open?data=eyJhbGciOiJSUzI1NiJ9.JWT" target="_blank" rel="noopener noreferrer">'
    '<picture>'
    '<source media="(prefers-color-scheme: dark)" srcset="https://cursor.com/assets/images/fix-in-cursor-dark.png">'
    '<source media="(prefers-color-scheme: light)" srcset="https://cursor.com/assets/images/fix-in-cursor-light.png">'
    '<img alt="Fix All in Cursor" width="115" height="28" src="https://cursor.com/assets/images/fix-in-cursor-dark.png">'
    '</picture></a>\n'
    '<!-- /BUGBOT_FIX_ALL -->\n\n'
    '<!-- BUGBOT_AUTOFIX_REVIEW_FOOTNOTE_BEGIN -->\n'
    '<sup>❌ Bugbot Autofix is OFF. To automatically fix reported issues with cloud agents, '
    'enable autofix in the [Cursor dashboard](https://www.cursor.com/dashboard/bugbot).</sup>\n'
    '<!-- BUGBOT_AUTOFIX_REVIEW_FOOTNOTE_END -->\n\n'
    '<sup>Reviewed by [Cursor Bugbot](https://cursor.com/bugbot) for commit '
    '9ca551efa2eaaf0c09c4372bf4e2c1583cdf4e46. Configure '
    '[here](https://www.cursor.com/dashboard/bugbot).</sup>'
)


class PictureCollapseTests(unittest.TestCase):
    def test_bare_picture_with_inner_img_collapses(self) -> None:
        body = '<picture><img src="x.png" alt="X"></picture>'
        self.assertEqual(normalize_for_ado(body), '<img src="x.png" alt="X">')

    def test_attributes_on_picture_tag_still_collapse(self) -> None:
        body = '<picture class="hero" data-x="1"><img src="x.png"></picture>'
        self.assertEqual(normalize_for_ado(body), '<img src="x.png">')

    def test_self_closing_source_and_img_handled(self) -> None:
        body = '<picture><source srcset="a.png"/><img src="x.png" /></picture>'
        # Inner <img/> is preferred over <source>; raw text is preserved.
        self.assertEqual(normalize_for_ado(body), '<img src="x.png" />')

    def test_no_img_synthesizes_from_first_source_srcset(self) -> None:
        body = (
            '<picture>'
            '<source media="(prefers-color-scheme: dark)" srcset="dark.png">'
            '<source media="(prefers-color-scheme: light)" srcset="light.png">'
            '</picture>'
        )
        self.assertEqual(normalize_for_ado(body), '<img alt="" src="dark.png">')

    def test_srcset_with_density_descriptors_takes_first_url(self) -> None:
        body = '<picture><source srcset="a.png 1x, b.png 2x"></picture>'
        self.assertEqual(normalize_for_ado(body), '<img alt="" src="a.png">')

    def test_empty_picture_left_alone(self) -> None:
        body = '<picture></picture>'
        self.assertEqual(normalize_for_ado(body), body)

    def test_multiple_picture_blocks_all_collapse(self) -> None:
        body = '<picture><img src="a.png"></picture> middle <picture><img src="b.png"></picture>'
        self.assertEqual(
            normalize_for_ado(body),
            '<img src="a.png"> middle <img src="b.png">',
        )

    def test_outer_anchor_preserved_around_collapsed_picture(self) -> None:
        body = '<a href="https://x"><picture><img src="b.png" alt="Btn"></picture></a>'
        self.assertEqual(
            normalize_for_ado(body),
            '<a href="https://x"><img src="b.png" alt="Btn"></a>',
        )

    def test_full_cursor_sample_collapses_cleanly(self) -> None:
        out = normalize_for_ado(CURSOR_SAMPLE)
        self.assertNotIn('<picture', out)
        self.assertNotIn('</picture', out)
        self.assertNotIn('<source ', out)
        self.assertIn('<img alt="Fix All in Cursor"', out)
        self.assertIn('<a href="https://cursor.com/open?data=', out)
        # Surrounding prose, sup tags, markdown links, and HTML comments are
        # untouched.
        self.assertIn('<!-- BUGBOT_REVIEW -->', out)
        self.assertIn('<sup>❌ Bugbot Autofix is OFF.', out)
        self.assertIn('[Cursor dashboard](https://www.cursor.com/dashboard/bugbot)', out)

    def test_idempotent_on_cursor_sample(self) -> None:
        once = normalize_for_ado(CURSOR_SAMPLE)
        twice = normalize_for_ado(once)
        self.assertEqual(once, twice)

    def test_picture_inside_fenced_code_block_left_alone(self) -> None:
        body = 'before\n```html\n<picture><img src="x.png"></picture>\n```\nafter'
        self.assertEqual(normalize_for_ado(body), body)

    def test_picture_inside_tilde_fence_left_alone(self) -> None:
        body = '~~~\n<picture><img src="x.png"></picture>\n~~~'
        self.assertEqual(normalize_for_ado(body), body)

    def test_no_picture_short_circuits_unchanged(self) -> None:
        body = 'plain prose with no markup\n\nsecond paragraph'
        self.assertEqual(normalize_for_ado(body), body)


class GithubAlertsTests(unittest.TestCase):
    def test_note_alert_rewritten(self) -> None:
        body = '> [!NOTE]\n> Body line'
        self.assertEqual(normalize_for_ado(body), '> **Note:** Body line')

    def test_all_alert_types(self) -> None:
        cases = [
            ('NOTE', 'Note'),
            ('TIP', 'Tip'),
            ('IMPORTANT', 'Important'),
            ('WARNING', 'Warning'),
            ('CAUTION', 'Caution'),
        ]
        for raw, label in cases:
            with self.subTest(raw=raw):
                body = f'> [!{raw}]\n> body'
                self.assertEqual(normalize_for_ado(body), f'> **{label}:** body')

    def test_alert_marker_is_case_insensitive(self) -> None:
        body = '> [!note]\n> body'
        self.assertEqual(normalize_for_ado(body), '> **Note:** body')

    def test_multi_line_body_preserves_subsequent_lines(self) -> None:
        body = '> [!WARNING]\n> first line\n> second line\n> third line'
        self.assertEqual(
            normalize_for_ado(body),
            '> **Warning:** first line\n> second line\n> third line',
        )

    def test_alert_marker_alone_with_no_body_left_alone(self) -> None:
        body = '> [!NOTE]\n\nfollowup paragraph'
        self.assertEqual(normalize_for_ado(body), body)

    def test_prose_containing_bracket_bang_text_left_alone(self) -> None:
        body = 'I wrote [!NOTE] inline somewhere.'
        self.assertEqual(normalize_for_ado(body), body)

    def test_alert_inside_fenced_code_block_left_alone(self) -> None:
        body = '```\n> [!NOTE]\n> body\n```'
        self.assertEqual(normalize_for_ado(body), body)

    def test_alert_idempotent(self) -> None:
        body = '> [!CAUTION]\n> proceed carefully'
        once = normalize_for_ado(body)
        twice = normalize_for_ado(once)
        self.assertEqual(once, twice)

    def test_alert_indentation_up_to_three_spaces_preserved(self) -> None:
        body = '   > [!TIP]\n   > use this'
        self.assertEqual(normalize_for_ado(body), '   > **Tip:** use this')

    def test_alert_with_crlf_line_ending(self) -> None:
        body = '> [!NOTE]\r\n> body'
        self.assertEqual(normalize_for_ado(body), '> **Note:** body')


class DetailsSummaryFlattenTests(unittest.TestCase):
    def test_summary_and_body_flattened(self) -> None:
        body = '<details><summary>Click to expand</summary>\nHidden body\n</details>'
        self.assertEqual(
            normalize_for_ado(body),
            '**Click to expand**\n\nHidden body',
        )

    def test_no_summary_emits_just_body(self) -> None:
        body = '<details>just the body</details>'
        self.assertEqual(normalize_for_ado(body), 'just the body')

    def test_empty_details_emits_empty_string(self) -> None:
        body = 'before<details></details>after'
        self.assertEqual(normalize_for_ado(body), 'beforeafter')

    def test_summary_only_no_body_emits_just_bolded_summary(self) -> None:
        body = '<details><summary>Just a header</summary></details>'
        self.assertEqual(normalize_for_ado(body), '**Just a header**')

    def test_summary_already_bold_not_double_wrapped(self) -> None:
        body = '<details><summary>**already bold**</summary>body</details>'
        self.assertEqual(normalize_for_ado(body), '**already bold**\n\nbody')

    def test_nested_html_in_body_preserved(self) -> None:
        body = '<details><summary>S</summary>\nhas <em>emphasis</em> inside\n</details>'
        self.assertEqual(
            normalize_for_ado(body),
            '**S**\n\nhas <em>emphasis</em> inside',
        )

    def test_details_inside_fenced_code_block_left_alone(self) -> None:
        body = '```html\n<details><summary>S</summary>B</details>\n```'
        self.assertEqual(normalize_for_ado(body), body)

    def test_details_idempotent(self) -> None:
        body = '<details><summary>X</summary>Y</details>'
        once = normalize_for_ado(body)
        twice = normalize_for_ado(once)
        self.assertEqual(once, twice)


class PipelineDisableTests(unittest.TestCase):
    def test_disable_picture_rule_keeps_picture_block(self) -> None:
        body = '<picture><img src="x.png"></picture>'
        with patch.dict('os.environ', {'BODY_NORMALIZE_DISABLE': 'collapse-picture-to-img'}):
            self.assertEqual(normalize_for_ado(body), body)

    def test_disable_alerts_rule_only(self) -> None:
        alert = '> [!NOTE]\n> body'
        picture = '<picture><img src="x.png"></picture>'
        body = f'{picture}\n\n{alert}'
        with patch.dict('os.environ', {'BODY_NORMALIZE_DISABLE': 'github-alerts-to-blockquote'}):
            out = normalize_for_ado(body)
        self.assertIn('<img src="x.png">', out)
        self.assertNotIn('<picture', out)
        # Alert was NOT rewritten because that rule is disabled.
        self.assertIn('> [!NOTE]', out)

    def test_disable_multiple_rules_via_csv(self) -> None:
        body = '<picture><img src="x.png"></picture>\n\n<details><summary>S</summary>B</details>'
        with patch.dict(
            'os.environ',
            {'BODY_NORMALIZE_DISABLE': 'collapse-picture-to-img,details-summary-flatten'},
        ):
            out = normalize_for_ado(body)
        self.assertIn('<picture>', out)
        self.assertIn('<details>', out)

    def test_unknown_disabled_rule_names_are_ignored(self) -> None:
        body = '<picture><img src="x.png"></picture>'
        with patch.dict('os.environ', {'BODY_NORMALIZE_DISABLE': 'no-such-rule'}):
            self.assertEqual(normalize_for_ado(body), '<img src="x.png">')

    def test_empty_disable_var_is_no_op(self) -> None:
        body = '<picture><img src="x.png"></picture>'
        with patch.dict('os.environ', {'BODY_NORMALIZE_DISABLE': ''}):
            self.assertEqual(normalize_for_ado(body), '<img src="x.png">')


class RenderCommentFromGithubIntegrationTests(unittest.TestCase):
    """End-to-end check: a Cursor-style comment fed through the public render
    function emits a body free of unrenderable wrappers, with the preamble
    and marker still intact, and a stable round-trip under ``strip_markers``.
    """

    def _build_comment(self, body: str) -> dict:
        return {
            'id': 4207522669,
            'user': {'login': 'cursor[bot]'},
            'body': body,
            'updated_at': '2026-04-30T18:14:58Z',
        }

    def test_cursor_sample_emits_clean_ado_body(self) -> None:
        rendered = render_comment_from_github(
            self._build_comment(CURSOR_SAMPLE),
            repo_pair_id=2,
            pr_number=5,
            extra={'type': 'review-summary'},
        )
        self.assertIn('_Mirrored from GitHub by **cursor[bot]**', rendered)
        self.assertIn('<!-- ado-gh-sync ', rendered)
        self.assertNotIn('<picture', rendered)
        self.assertNotIn('</picture', rendered)
        self.assertNotIn('<source ', rendered)
        self.assertIn('<img alt="Fix All in Cursor"', rendered)
        self.assertIn('<a href="https://cursor.com/open?data=', rendered)

    def test_marker_present_and_render_deterministic(self) -> None:
        rendered = render_comment_from_github(
            self._build_comment(CURSOR_SAMPLE),
            repo_pair_id=2,
            pr_number=5,
        )
        marker = extract_marker(rendered)
        self.assertIsNotNone(marker)
        self.assertEqual(marker['source'], 'gh')
        # Same input → same output. (Self-healing through stripped-rendered
        # output is the PR-body invariant via strip_pr_mirror_artifacts; the
        # comment path is one-shot and intentionally does not strip its own
        # preamble.)
        rendered_again = render_comment_from_github(
            self._build_comment(CURSOR_SAMPLE),
            repo_pair_id=2,
            pr_number=5,
        )
        self.assertEqual(rendered, rendered_again)


class NormalizeForGithubStubTests(unittest.TestCase):
    """Pin the contract that ``normalize_for_github`` is a pass-through today,
    so a future implementer wiring up an ADO→GH rule sees a clear regression
    if they accidentally break unrelated bodies.
    """

    def test_passthrough_on_plain_text(self) -> None:
        body = 'just some prose'
        self.assertEqual(normalize_for_github(body), body)

    def test_passthrough_preserves_markdown(self) -> None:
        body = '**bold** and [link](https://x) and `code`'
        self.assertEqual(normalize_for_github(body), body)

    def test_passthrough_on_empty_input(self) -> None:
        self.assertEqual(normalize_for_github(''), '')

    def test_passthrough_does_not_collapse_picture(self) -> None:
        body = '<picture><img src="x.png"></picture>'
        self.assertEqual(normalize_for_github(body), body)


if __name__ == '__main__':
    unittest.main()

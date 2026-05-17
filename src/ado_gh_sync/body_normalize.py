"""Presentation-only body normalization for cross-system comment mirroring.

This module is the single home for transforms that adapt a comment body's
*presentation* (HTML wrappers, GFM-only constructs) to the target system's
renderer. The author's prose, links, mentions, attachments, and reference
identities are never touched — those affect content ownership / notification
routing / linkability and belong to the author, not to us.

Two public entry points:

- ``normalize_for_ado(body)`` — collapses GitHub-only markup that ADO's
  markdown-with-allowlisted-HTML renderer cannot parse, so mirrored bodies
  render cleanly on the ADO side.
- ``normalize_for_github(body)`` — symmetric pass-through stub today; the
  seam exists so future ADO→GH polish (e.g. ``AB#123`` work-item refs,
  ADO ``@<GUID>`` mentions) lands here without re-touching the chokepoint
  in ``markers.py``.

Rules are stdlib-only, pure ``str -> str``, idempotent, and
code-fence-safe (fenced blocks are excluded from rewriting). The pipeline
is a list of ``(name, fn)`` tuples; the env var ``BODY_NORMALIZE_DISABLE``
(comma-separated names, re-read on each call) lets the operator opt out of
individual rules without rolling back the whole feature.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from html.parser import HTMLParser

Rule = tuple[str, Callable[[str], str]]


def normalize_for_ado(body: str) -> str:
    return _apply_pipeline(body, _RULES_FOR_ADO)


def normalize_for_github(body: str) -> str:
    return _apply_pipeline(body, _RULES_FOR_GITHUB)


def _apply_pipeline(body: str, rules: list[Rule]) -> str:
    if not body:
        return body
    disabled = _disabled_rules()
    for name, fn in rules:
        if name in disabled:
            continue
        body = _apply_to_text_segments(body, fn)
    return body


def _disabled_rules() -> set[str]:
    raw = os.environ.get('BODY_NORMALIZE_DISABLE', '')
    return {part.strip() for part in raw.split(',') if part.strip()}


def _apply_to_text_segments(body: str, fn: Callable[[str], str]) -> str:
    parts = []
    for kind, segment in _segment_by_code(body):
        parts.append(fn(segment) if kind == 'text' else segment)
    return ''.join(parts)


_FENCE_OPEN_RE = re.compile(r'^[ \t]{0,3}(`{3,}|~{3,})')


def _segment_by_code(body: str) -> Iterable[tuple[str, str]]:
    """Yield ``('text', segment)`` and ``('code', segment)`` tuples.

    Fenced code blocks (``` and ~~~, three or more of the same character on
    their own line, optional info string) are emitted as ``'code'`` and
    excluded from rewriting. Closing fence must be the same character at
    >= the opening count, with no info string. Unclosed fences extend to
    end-of-input (CommonMark behavior).

    Indented (4-space) code blocks and inline ``code`` spans are NOT
    recognized — known minor gap. The realistic false-positive cost is
    rewriting a ``<picture>``/``[!NOTE]``/``<details>`` *example* the user
    pasted as documentation in their prose; vanishingly rare on PR
    comments.
    """
    if not body:
        return
    lines = body.splitlines(keepends=True)
    i = 0
    text_buf: list[str] = []
    while i < len(lines):
        line = lines[i]
        m = _FENCE_OPEN_RE.match(line)
        if m:
            fence = m.group(1)
            fence_char = fence[0]
            fence_count = len(fence)
            if text_buf:
                yield ('text', ''.join(text_buf))
                text_buf = []
            close_re = re.compile(
                rf'^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_count},}}[ \t]*(?:\r?\n|\Z)'
            )
            code_lines = [line]
            i += 1
            while i < len(lines):
                code_lines.append(lines[i])
                if close_re.match(lines[i]):
                    i += 1
                    break
                i += 1
            yield ('code', ''.join(code_lines))
        else:
            text_buf.append(line)
            i += 1
    if text_buf:
        yield ('text', ''.join(text_buf))


_PICTURE_FAST_PATH = re.compile(r'<picture[\s>]', re.IGNORECASE)
_PICTURE_BLOCK_RE = re.compile(
    r'<picture\b[^>]*>(.*?)</picture\s*>',
    re.IGNORECASE | re.DOTALL,
)


def _collapse_picture_to_img(text: str) -> str:
    if not _PICTURE_FAST_PATH.search(text):
        return text
    return _PICTURE_BLOCK_RE.sub(_replace_picture_block, text)


def _replace_picture_block(match: re.Match[str]) -> str:
    inner = match.group(1)
    parser = _PictureInnerParser()
    try:
        parser.feed(inner)
        parser.close()
    except Exception:
        return match.group(0)
    if parser.img_html is not None:
        return parser.img_html
    if parser.source_url:
        return f'<img alt="" src="{parser.source_url}">'
    return match.group(0)


class _PictureInnerParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.img_html: str | None = None
        self.source_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._collect(tag, attrs)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._collect(tag, attrs)

    def _collect(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == 'img' and self.img_html is None:
            raw = self.get_starttag_text()
            if raw:
                self.img_html = raw
        elif tag == 'source' and self.source_url is None:
            srcset = next((v for k, v in attrs if k == 'srcset' and v), None)
            if srcset:
                first = srcset.split(',')[0].strip()
                if first:
                    self.source_url = first.split()[0]


_ALERT_TYPES = {
    'NOTE': 'Note',
    'TIP': 'Tip',
    'IMPORTANT': 'Important',
    'WARNING': 'Warning',
    'CAUTION': 'Caution',
}
_ALERT_BLOCK_RE = re.compile(
    r'^([ \t]{0,3})>[ \t]*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*\r?\n'
    r'([ \t]{0,3})>[ \t]*([^\r\n]*)',
    re.IGNORECASE | re.MULTILINE,
)


def _github_alerts_to_blockquote(text: str) -> str:
    if '[!' not in text:
        return text
    return _ALERT_BLOCK_RE.sub(_replace_alert_marker, text)


def _replace_alert_marker(match: re.Match[str]) -> str:
    indent = match.group(1)
    label = _ALERT_TYPES[match.group(2).upper()]
    body = match.group(4)
    if body:
        return f'{indent}> **{label}:** {body}'
    return f'{indent}> **{label}:**'


_DETAILS_FAST_PATH = re.compile(r'<details[\s>]', re.IGNORECASE)
_DETAILS_BLOCK_RE = re.compile(
    r'<details\b[^>]*>(.*?)</details\s*>',
    re.IGNORECASE | re.DOTALL,
)
_SUMMARY_RE = re.compile(
    r'<summary\b[^>]*>(.*?)</summary\s*>',
    re.IGNORECASE | re.DOTALL,
)


def _details_summary_flatten(text: str) -> str:
    if not _DETAILS_FAST_PATH.search(text):
        return text
    return _DETAILS_BLOCK_RE.sub(_replace_details_block, text)


def _replace_details_block(match: re.Match[str]) -> str:
    inner = match.group(1)
    summary_match = _SUMMARY_RE.search(inner)
    if summary_match:
        summary_text = summary_match.group(1).strip()
        body = (inner[: summary_match.start()] + inner[summary_match.end() :]).strip()
    else:
        summary_text = ''
        body = inner.strip()
    if not summary_text and not body:
        return ''
    if not summary_text:
        return body
    bolded = summary_text if '**' in summary_text else f'**{summary_text}**'
    if not body:
        return bolded
    return f'{bolded}\n\n{body}'


_RULES_FOR_ADO: list[Rule] = [
    ('collapse-picture-to-img', _collapse_picture_to_img),
    ('github-alerts-to-blockquote', _github_alerts_to_blockquote),
    ('details-summary-flatten', _details_summary_flatten),
]
_RULES_FOR_GITHUB: list[Rule] = []

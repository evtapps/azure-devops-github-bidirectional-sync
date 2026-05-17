from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .body_normalize import normalize_for_ado, normalize_for_github
from .utils import isoformat, json_dumps_stable, parse_datetime, strip_leading_slash

MARKER_PATTERN = re.compile(r'<!--\s*ado-gh-sync\s*(\{.*?\})\s*-->', re.DOTALL)

# Matches the rendered "_Mirrored from ..._" italic preamble block emitted by
# `render_pr_body_from_ado`. Anchored to `---\n_Mirrored from ` to keep
# user-authored italic content safe; covers both Azure DevOps and (legacy)
# GitHub variants so historical bodies that were stacked when the GH→ADO
# description path was still active also self-heal.
PR_PREAMBLE_PATTERN = re.compile(
    r'\n*[ \t]*---[ \t]*\n'
    r'_Mirrored from (?:Azure DevOps|GitHub) PR #\d+\.[^\n]*?\._'
    r'[ \t]*\n*',
)


@dataclass(slots=True)
class Command:
    name: str
    thread_id: int
    body: str = ''


def make_marker(data: dict[str, Any]) -> str:
    return f"<!-- ado-gh-sync {json_dumps_stable(data)} -->"


def extract_marker(text: str | None) -> dict[str, Any] | None:
    if not text:
        return None
    match = MARKER_PATTERN.search(text)
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return None


def strip_markers(text: str | None) -> str:
    if not text:
        return ''
    return MARKER_PATTERN.sub('', text).strip()


def strip_pr_mirror_artifacts(text: str | None) -> str:
    if not text:
        return ''
    cleaned = MARKER_PATTERN.sub('', text)
    cleaned = PR_PREAMBLE_PATTERN.sub('', cleaned)
    return cleaned.strip()


def append_marker(text: str | None, data: dict[str, Any]) -> str:
    base = (text or '').strip()
    marker = make_marker(data)
    if base:
        return f'{base}\n\n{marker}'
    return marker


def render_pr_body_from_ado(ado_pr: dict, repo_pair_id: int) -> str:
    body = strip_pr_mirror_artifacts(ado_pr.get('description') or '')
    pr_id = ado_pr.get('pullRequestId')
    note = (
        '---\n'
        f'_Mirrored from Azure DevOps PR #{pr_id}. Azure DevOps is the authoritative system for PR state, approvals, '
        'branch policy, and merge completion._'
    )
    marker = {
        'v': 1,
        'type': 'pr',
        'source': 'ado',
        'repo_pair_id': repo_pair_id,
        'ado_pull_request_id': pr_id,
    }
    combined = f'{body}\n\n{note}'.strip()
    return append_marker(combined, marker)


def render_comment_from_ado(
    comment: dict, repo_pair_id: int, pr_id: int, thread_id: int, extra: dict | None = None
) -> str:
    author = (
        (comment.get('author') or {}).get('displayName')
        or (comment.get('author') or {}).get('uniqueName')
        or 'Azure DevOps user'
    )
    content = normalize_for_github(strip_markers(comment.get('content') or ''))
    created = isoformat(parse_datetime(comment.get('publishedDate') or comment.get('createdDate')))
    header = f'_Mirrored from Azure DevOps by **{author}**'
    if created:
        header += f' at `{created}`'
    header += '._'
    marker = {
        'v': 1,
        'type': 'comment',
        'source': 'ado',
        'repo_pair_id': repo_pair_id,
        'ado_pull_request_id': pr_id,
        'ado_thread_id': thread_id,
        'ado_comment_id': comment.get('id'),
    }
    if extra:
        marker.update(extra)
    return append_marker(f'{header}\n\n{content}'.strip(), marker)


def render_comment_from_github(
    comment: dict, repo_pair_id: int, pr_number: int, extra: dict | None = None
) -> str:
    author = (comment.get('user') or {}).get('login') or 'GitHub user'
    content = normalize_for_ado(strip_markers(comment.get('body') or ''))
    created = comment.get('updated_at') or comment.get('created_at')
    header = f'_Mirrored from GitHub by **{author}**'
    if created:
        header += f' at `{created}`'
    header += '._'
    marker = {
        'v': 1,
        'type': 'comment',
        'source': 'gh',
        'repo_pair_id': repo_pair_id,
        'gh_pull_number': pr_number,
        'gh_comment_id': comment.get('id'),
    }
    if extra:
        marker.update(extra)
    return append_marker(f'{header}\n\n{content}'.strip(), marker)


def render_ado_general_thread_transcript(thread: dict, repo_pair_id: int, pr_id: int) -> str:
    status = thread.get('status')
    thread_id = thread.get('id')
    lines = [
        '**Azure DevOps thread mirror**',
        '',
        f'- Thread ID: `{thread_id}`',
        f'- Status: `{status}`',
        '',
    ]
    comments = sorted(thread.get('comments') or [], key=lambda item: item.get('id', 0))
    rendered = 0
    for comment in comments:
        if comment.get('isDeleted'):
            continue
        # Drop comments that we ourselves wrote into ADO from a GitHub source.
        # Re-emitting them onto GitHub would just duplicate the user's own comment.
        existing_marker = extract_marker(comment.get('content'))
        if existing_marker and existing_marker.get('source') == 'gh':
            continue
        author = (
            (comment.get('author') or {}).get('displayName')
            or (comment.get('author') or {}).get('uniqueName')
            or 'Azure DevOps user'
        )
        published = isoformat(
            parse_datetime(comment.get('publishedDate') or comment.get('createdDate'))
        )
        lines.append(f'- **{author}** ({published or "unknown time"})')
        lines.append('')
        lines.append(normalize_for_github(strip_markers(comment.get('content') or '')))
        lines.append('')
        rendered += 1
    if rendered == 0:
        return ''
    marker = {
        'v': 1,
        'type': 'general-thread-transcript',
        'source': 'ado',
        'repo_pair_id': repo_pair_id,
        'ado_pull_request_id': pr_id,
        'ado_thread_id': thread_id,
    }
    return append_marker('\n'.join(lines).strip(), marker)


def render_file_thread_fallback_comment(thread: dict, repo_pair_id: int, pr_id: int) -> str:
    thread_context = thread.get('threadContext') or {}
    file_path = thread_context.get('filePath') or '<unknown>'
    right = thread_context.get('rightFileStart') or {}
    left = thread_context.get('leftFileStart') or {}
    line = right.get('line') or left.get('line') or '?'
    lines = [
        '**Azure DevOps file thread mirror**',
        '',
        f'- Thread ID: `{thread.get("id")}`',
        f'- File: `{strip_leading_slash(file_path)}`',
        f'- Line: `{line}`',
        f'- Status: `{thread.get("status")}`',
        '',
    ]
    comments = sorted(thread.get('comments') or [], key=lambda item: item.get('id', 0))
    for comment in comments:
        if comment.get('isDeleted'):
            continue
        author = (
            (comment.get('author') or {}).get('displayName')
            or (comment.get('author') or {}).get('uniqueName')
            or 'Azure DevOps user'
        )
        published = isoformat(
            parse_datetime(comment.get('publishedDate') or comment.get('createdDate'))
        )
        lines.append(f'- **{author}** ({published or "unknown time"})')
        lines.append(normalize_for_github(strip_markers(comment.get('content') or '')))
        lines.append('')
    marker = {
        'v': 1,
        'type': 'file-thread-fallback',
        'source': 'ado',
        'repo_pair_id': repo_pair_id,
        'ado_pull_request_id': pr_id,
        'ado_thread_id': thread.get('id'),
    }
    return append_marker('\n'.join(lines).strip(), marker)


def parse_ado_thread_command(body: str | None) -> Command | None:
    if not body:
        return None
    lines = body.strip().splitlines()
    if not lines:
        return None
    first = lines[0].strip()
    for prefix, name in (
        ('/ado-thread-reply', 'reply'),
        ('/ado-thread-resolve', 'resolve'),
        ('/ado-thread-reopen', 'reopen'),
    ):
        if not first.startswith(prefix):
            continue
        parts = first.split(maxsplit=2)
        if len(parts) < 2:
            return None
        try:
            thread_id = int(parts[1])
        except ValueError:
            return None
        inline = parts[2] if len(parts) > 2 else ''
        rest = '\n'.join(lines[1:]).strip()
        body_text = '\n'.join(part for part in [inline.strip(), rest] if part).strip()
        return Command(name=name, thread_id=thread_id, body=body_text)
    return None

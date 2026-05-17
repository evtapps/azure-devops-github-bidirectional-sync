from __future__ import annotations

import fnmatch
import hashlib
import hmac
import json
import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(UTC)


def isoformat(dt: datetime | None) -> str:
    if not dt:
        return ''
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value
    if isinstance(value, str):
        cleaned = value.replace('Z', '+00:00')
        try:
            dt = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    return None


def short_ref(ref_name: str) -> str:
    if ref_name.startswith('refs/heads/'):
        return ref_name[len('refs/heads/') :]
    if ref_name.startswith('refs/tags/'):
        return ref_name[len('refs/tags/') :]
    return ref_name


def normalize_ref(ref_name: str) -> str:
    if not ref_name:
        return ref_name
    if ref_name.startswith('refs/'):
        return ref_name
    if '/' in ref_name and ref_name.startswith('heads/'):
        return f'refs/{ref_name}'
    if '/' in ref_name and ref_name.startswith('tags/'):
        return f'refs/{ref_name}'
    return f'refs/heads/{ref_name}'


def is_branch_ref(ref_name: str) -> bool:
    return ref_name.startswith('refs/heads/')


def is_tag_ref(ref_name: str) -> bool:
    return ref_name.startswith('refs/tags/')


def is_protected_ref(ref_name: str, patterns: Iterable[str]) -> bool:
    ref_name = normalize_ref(ref_name)
    branch = short_ref(ref_name)
    for pattern in patterns:
        pattern = pattern.strip()
        if not pattern:
            continue
        if pattern.startswith('refs/'):
            if fnmatch.fnmatch(ref_name, pattern):
                return True
        else:
            if fnmatch.fnmatch(branch, pattern):
                return True
    return False


def ensure_leading_slash(path: str) -> str:
    if not path:
        return path
    return path if path.startswith('/') else '/' + path


def strip_leading_slash(path: str) -> str:
    if not path:
        return path
    return path[1:] if path.startswith('/') else path


def constant_time_compare(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode('utf-8'), right.encode('utf-8'))


def verify_github_signature(secret: str, raw_body: bytes, signature_header: str | None) -> bool:
    if not secret:
        return False
    if not signature_header or not signature_header.startswith('sha256='):
        return False
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    supplied = signature_header.split('=', 1)[1]
    return hmac.compare_digest(expected, supplied)


def deep_get(data: dict, *path: str, default: Any = None) -> Any:
    current: Any = data
    for key in path:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


def json_dumps_stable(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


def truncate(text: str | None, size: int = 500) -> str | None:
    if text is None:
        return None
    if len(text) <= size:
        return text
    return text[: size - 3] + '...'


def sanitize_context_component(value: str) -> str:
    value = re.sub(r'[^A-Za-z0-9._/-]+', '-', value or '')
    return value.strip('-') or 'unknown'


def map_ado_vote_to_github_status(vote: int) -> tuple[str, str]:
    if vote >= 10:
        return 'success', 'approved'
    if vote >= 5:
        return 'success', 'approved with suggestions'
    if vote <= -10:
        return 'failure', 'changes requested'
    if vote <= -5:
        return 'pending', 'waiting for author'
    return 'pending', 'no vote'


def map_ado_status_to_github_state(state: str) -> str:
    lowered = (state or '').lower()
    if lowered == 'succeeded':
        return 'success'
    if lowered == 'pending':
        return 'pending'
    if lowered == 'failed':
        return 'failure'
    if lowered == 'error':
        return 'error'
    if lowered == 'notapplicable':
        return 'success'
    return 'pending'


def map_github_conclusion_to_ado_state(status: str, conclusion: str | None = None) -> str:
    normalized_status = (status or '').lower()
    normalized_conclusion = (conclusion or '').lower()
    if normalized_status in {'queued', 'in_progress', 'requested', 'waiting', 'pending'}:
        return 'pending'
    if normalized_conclusion in {'success', 'neutral', 'skipped'}:
        return 'succeeded'
    if normalized_conclusion in {'cancelled', 'timed_out', 'failure', 'action_required', 'stale'}:
        return 'failed'
    if normalized_conclusion in {'startup_failure'}:
        return 'error'
    if normalized_status == 'completed' and not normalized_conclusion:
        return 'succeeded'
    if normalized_status == 'success':
        return 'succeeded'
    if normalized_status in {'failure', 'failed'}:
        return 'failed'
    return 'pending'


def ado_status_name_to_thread_resolution(status: Any) -> bool:
    name = str(status or '').lower()
    if name in {'fixed', 'closed', 'bydesign', 'wontfix'}:
        return True
    return name in {'2', '3', '4', '5'}


def merge_strategy_from_pr(pr: dict) -> str | None:
    completion_options = pr.get('completionOptions') or {}
    merge_strategy = completion_options.get('mergeStrategy') or pr.get('mergeStrategy')
    if merge_strategy:
        return str(merge_strategy)
    if completion_options.get('squashMerge') is True:
        return 'squash'
    return None


def ttl_deadline(seconds: int) -> datetime:
    return utcnow() + timedelta(seconds=seconds)

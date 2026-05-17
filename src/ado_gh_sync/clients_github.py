from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import jwt
import requests

from .config import Settings, get_settings


def _parse_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(slots=True)
class _CachedResponse:
    """Shim that mirrors the subset of `requests.Response` consumed by clients_github callers.

    Returned in place of a 304 Not Modified so callers don't need conditional logic.
    """

    _payload: Any
    status_code: int = 200
    text: str = ''
    headers: dict[str, str] = None  # type: ignore[assignment]

    def json(self) -> Any:
        return self._payload


_ETAG_CACHE_MAX = 1024
_ETAG_CACHE_TTL_SECONDS = 3600


def _params_key(params: dict[str, Any] | None) -> frozenset:
    return frozenset((params or {}).items())


class GitHubError(RuntimeError):
    pass


class RateLimitedError(GitHubError):
    def __init__(
        self,
        reset_at_epoch: float,
        *,
        secondary: bool = False,
        retry_after: int | None = None,
        resource: str | None = None,
        message: str = '',
    ) -> None:
        super().__init__(message or f'GitHub rate-limited until epoch={reset_at_epoch}')
        self.reset_at_epoch = reset_at_epoch
        self.secondary = secondary
        self.retry_after = retry_after
        self.resource = resource


@dataclass(slots=True)
class InstallationToken:
    installation_id: int
    token: str
    expires_at_epoch: float

    @property
    def is_valid(self) -> bool:
        return time.time() < self.expires_at_epoch - 60


class GitHubClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.session = requests.Session()
        self._installation_tokens: dict[int, InstallationToken] = {}
        self._token_lock = threading.Lock()
        self._rate_lock = threading.Lock()
        self._rate_remaining: int | None = None
        self._rate_reset_epoch: float | None = None
        self._rate_resource: str | None = None
        self._etag_cache: dict[tuple[str, frozenset], tuple[str, Any, float]] = {}
        self._etag_cache_lock = threading.Lock()

    def _app_jwt(self) -> str:
        if not self.settings.github_app_id or not self.settings.github_app_private_key:
            raise RuntimeError('GitHub App credentials are not configured')
        now = int(time.time())
        payload = {
            'iat': now - 60,
            'exp': now + 9 * 60,
            'iss': self.settings.github_app_id,
        }
        return jwt.encode(payload, self.settings.github_app_private_key, algorithm='RS256')

    def _base_headers(self, installation_id: int | None = None) -> dict[str, str]:
        headers = {
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': self.settings.github_api_version,
            'User-Agent': self.settings.app_name,
        }
        if installation_id is None:
            headers['Authorization'] = f'Bearer {self._app_jwt()}'
        else:
            token = self.get_installation_token(installation_id)
            headers['Authorization'] = f'Bearer {token}'
        return headers

    def _record_rate_limit(self, response: requests.Response) -> None:
        rem = response.headers.get('X-RateLimit-Remaining')
        rst = response.headers.get('X-RateLimit-Reset')
        if rem is None and rst is None:
            return
        with self._rate_lock:
            if rem is not None:
                with contextlib.suppress(TypeError, ValueError):
                    self._rate_remaining = int(rem)
            if rst is not None:
                with contextlib.suppress(TypeError, ValueError):
                    self._rate_reset_epoch = float(rst)
            self._rate_resource = response.headers.get('X-RateLimit-Resource', self._rate_resource)

    def _preflight_rate_check(self) -> None:
        with self._rate_lock:
            remaining = self._rate_remaining
            reset = self._rate_reset_epoch
            resource = self._rate_resource
        if remaining is None or remaining >= self.settings.github_rate_limit_floor:
            return
        if reset and reset < time.time():
            return
        raise RateLimitedError(
            reset or (time.time() + 60),
            resource=resource,
            message=f'pre-flight: {remaining} remaining (floor={self.settings.github_rate_limit_floor})',
        )

    def _etag_cache_get(self, key: tuple[str, frozenset]) -> tuple[str, Any, float] | None:
        with self._etag_cache_lock:
            entry = self._etag_cache.get(key)
            if entry is None:
                return None
            if time.time() - entry[2] > _ETAG_CACHE_TTL_SECONDS:
                self._etag_cache.pop(key, None)
                return None
            return entry

    def _etag_cache_put(self, key: tuple[str, frozenset], etag: str, payload: Any) -> None:
        with self._etag_cache_lock:
            if len(self._etag_cache) >= _ETAG_CACHE_MAX:
                cutoff = time.time() - _ETAG_CACHE_TTL_SECONDS
                stale = [k for k, v in self._etag_cache.items() if v[2] < cutoff]
                for k in stale:
                    self._etag_cache.pop(k, None)
                if len(self._etag_cache) >= _ETAG_CACHE_MAX:
                    oldest_key = min(self._etag_cache.items(), key=lambda kv: kv[1][2])[0]
                    self._etag_cache.pop(oldest_key, None)
            self._etag_cache[key] = (etag, payload, time.time())

    def _request(
        self,
        method: str,
        path: str,
        *,
        installation_id: int | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        expected: tuple[int, ...] = (200, 201, 202, 204),
        use_etag: bool = True,
    ) -> requests.Response:
        self._preflight_rate_check()
        url = f"{self.settings.github_api_url.rstrip('/')}/{path.lstrip('/')}"
        headers = self._base_headers(installation_id)
        cache_key: tuple[str, frozenset] | None = None
        cached_entry: tuple[str, Any, float] | None = None
        if use_etag and method == 'GET':
            cache_key = (path, _params_key(params))
            cached_entry = self._etag_cache_get(cache_key)
            if cached_entry is not None:
                headers = {**headers, 'If-None-Match': cached_entry[0]}
        response = self.session.request(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=60,
        )
        self._record_rate_limit(response)
        if cached_entry is not None and response.status_code == 304:
            return _CachedResponse(_payload=cached_entry[1], headers=dict(response.headers))
        if response.status_code == 429:
            retry_after = _parse_int(response.headers.get('Retry-After'), default=60)
            raise RateLimitedError(
                time.time() + retry_after,
                retry_after=retry_after,
                message=response.text[:500],
            )
        if response.status_code == 403:
            body_lower = (response.text or '').lower()
            if 'secondary rate limit' in body_lower or 'abuse detection' in body_lower:
                retry_after = _parse_int(response.headers.get('Retry-After'), default=60)
                raise RateLimitedError(
                    time.time() + min(retry_after, 300),
                    secondary=True,
                    retry_after=retry_after,
                    message=response.text[:500],
                )
            if 'rate limit' in body_lower:
                with self._rate_lock:
                    reset = self._rate_reset_epoch
                    resource = self._rate_resource
                raise RateLimitedError(
                    reset or (time.time() + 60),
                    resource=resource,
                    message=response.text[:500],
                )
        if response.status_code not in expected:
            raise GitHubError(
                f'GitHub API {method} {path} failed: {response.status_code} {response.text}'
            )
        if cache_key is not None and response.status_code == 200:
            etag = response.headers.get('ETag')
            if etag:
                try:
                    payload = response.json()
                except ValueError:
                    payload = None
                if payload is not None:
                    self._etag_cache_put(cache_key, etag, payload)
        return response

    def graphql(
        self, installation_id: int, query: str, variables: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.settings.github_api_url.rstrip('/')}/graphql"
        response = self.session.post(
            url,
            headers=self._base_headers(installation_id),
            json={'query': query, 'variables': variables or {}},
            timeout=60,
        )
        if response.status_code != 200:
            raise RuntimeError(f'GitHub GraphQL failed: {response.status_code} {response.text}')
        payload = response.json()
        if payload.get('errors'):
            raise RuntimeError(f'GitHub GraphQL returned errors: {payload["errors"]}')
        return payload['data']

    def get_installation_id(self, owner: str, repo: str) -> int:
        response = self._request('GET', f'/repos/{owner}/{repo}/installation', expected=(200,))
        return int(response.json()['id'])

    def get_installation_token(self, installation_id: int) -> str:
        with self._token_lock:
            cached = self._installation_tokens.get(installation_id)
            if cached and cached.is_valid:
                return cached.token
        response = self._request(
            'POST',
            f'/app/installations/{installation_id}/access_tokens',
            json_body={},
            expected=(201,),
        )
        payload = response.json()
        expires_at = payload.get('expires_at')
        expires_epoch = time.time() + 300
        if expires_at:
            expires_epoch = (
                datetime.strptime(expires_at, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=UTC).timestamp()
            )
        token = InstallationToken(
            installation_id=installation_id,
            token=payload['token'],
            expires_at_epoch=expires_epoch,
        )
        with self._token_lock:
            self._installation_tokens[installation_id] = token
        return token.token

    def get_pull(self, installation_id: int, owner: str, repo: str, number: int) -> dict[str, Any]:
        return self._request(
            'GET',
            f'/repos/{owner}/{repo}/pulls/{number}',
            installation_id=installation_id,
            expected=(200,),
        ).json()

    def list_pulls(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        *,
        state: str = 'open',
        base: str | None = None,
        head: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {'state': state, 'per_page': 100}
        if base:
            params['base'] = base
        if head:
            params['head'] = head
        page = 1
        items: list[dict[str, Any]] = []
        while True:
            params['page'] = page
            response = self._request(
                'GET',
                f'/repos/{owner}/{repo}/pulls',
                installation_id=installation_id,
                params=params,
                expected=(200,),
            )
            batch = response.json()
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items

    def create_pull(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str,
        draft: bool = False,
    ) -> dict[str, Any]:
        payload = {'title': title, 'head': head, 'base': base, 'body': body, 'draft': draft}
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/pulls',
            installation_id=installation_id,
            json_body=payload,
            expected=(201,),
        ).json()

    def update_pull(
        self, installation_id: int, owner: str, repo: str, number: int, **fields: Any
    ) -> dict[str, Any]:
        payload = {key: value for key, value in fields.items() if value is not None}
        return self._request(
            'PATCH',
            f'/repos/{owner}/{repo}/pulls/{number}',
            installation_id=installation_id,
            json_body=payload,
            expected=(200,),
        ).json()

    # GitHub's REST `PATCH /pulls/{number}` does not toggle `draft`; only `POST /pulls`
    # honors it. The supported path for after-creation transitions is the GraphQL
    # mutations below, which require the PR's GraphQL node id.
    def mark_pull_ready_for_review(self, installation_id: int, pull_node_id: str) -> dict[str, Any]:
        query = (
            'mutation($id: ID!) { '
            '  markPullRequestReadyForReview(input: {pullRequestId: $id}) { '
            '    pullRequest { isDraft } '
            '  } '
            '}'
        )
        return self.graphql(installation_id, query, {'id': pull_node_id})

    def convert_pull_to_draft(self, installation_id: int, pull_node_id: str) -> dict[str, Any]:
        query = (
            'mutation($id: ID!) { '
            '  convertPullRequestToDraft(input: {pullRequestId: $id}) { '
            '    pullRequest { isDraft } '
            '  } '
            '}'
        )
        return self.graphql(installation_id, query, {'id': pull_node_id})

    def request_reviewers(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        number: int,
        reviewers: list[str] | None = None,
        team_reviewers: list[str] | None = None,
    ) -> dict[str, Any]:
        payload = {'reviewers': reviewers or [], 'team_reviewers': team_reviewers or []}
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/pulls/{number}/requested_reviewers',
            installation_id=installation_id,
            json_body=payload,
            expected=(201,),
        ).json()

    def list_issue_comments(
        self, installation_id: int, owner: str, repo: str, issue_number: int
    ) -> list[dict[str, Any]]:
        page = 1
        comments: list[dict[str, Any]] = []
        while True:
            response = self._request(
                'GET',
                f'/repos/{owner}/{repo}/issues/{issue_number}/comments',
                installation_id=installation_id,
                params={'per_page': 100, 'page': page},
                expected=(200,),
            )
            batch = response.json()
            comments.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return comments

    def create_issue_comment(
        self, installation_id: int, owner: str, repo: str, issue_number: int, body: str
    ) -> dict[str, Any]:
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/issues/{issue_number}/comments',
            installation_id=installation_id,
            json_body={'body': body},
            expected=(201,),
        ).json()

    def update_issue_comment(
        self, installation_id: int, owner: str, repo: str, comment_id: int, body: str
    ) -> dict[str, Any]:
        return self._request(
            'PATCH',
            f'/repos/{owner}/{repo}/issues/comments/{comment_id}',
            installation_id=installation_id,
            json_body={'body': body},
            expected=(200,),
        ).json()

    def delete_issue_comment(
        self, installation_id: int, owner: str, repo: str, comment_id: int
    ) -> None:
        self._request(
            'DELETE',
            f'/repos/{owner}/{repo}/issues/comments/{comment_id}',
            installation_id=installation_id,
            expected=(204,),
        )

    def list_reviews(
        self, installation_id: int, owner: str, repo: str, pull_number: int
    ) -> list[dict[str, Any]]:
        page = 1
        items: list[dict[str, Any]] = []
        while True:
            response = self._request(
                'GET',
                f'/repos/{owner}/{repo}/pulls/{pull_number}/reviews',
                installation_id=installation_id,
                params={'per_page': 100, 'page': page},
                expected=(200,),
            )
            batch = response.json()
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items

    def list_review_comments(
        self, installation_id: int, owner: str, repo: str, pull_number: int
    ) -> list[dict[str, Any]]:
        page = 1
        items: list[dict[str, Any]] = []
        while True:
            response = self._request(
                'GET',
                f'/repos/{owner}/{repo}/pulls/{pull_number}/comments',
                installation_id=installation_id,
                params={'per_page': 100, 'page': page},
                expected=(200,),
            )
            batch = response.json()
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items

    def create_review_comment(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        pull_number: int,
        *,
        body: str,
        commit_id: str | None = None,
        path: str | None = None,
        line: int | None = None,
        side: str | None = None,
        start_line: int | None = None,
        start_side: str | None = None,
        in_reply_to: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {'body': body}
        if in_reply_to is not None:
            payload['in_reply_to'] = in_reply_to
        else:
            payload.update(
                {'commit_id': commit_id, 'path': path, 'line': line, 'side': side or 'RIGHT'}
            )
            if start_line is not None:
                payload['start_line'] = start_line
                payload['start_side'] = start_side or side or 'RIGHT'
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/pulls/{pull_number}/comments',
            installation_id=installation_id,
            json_body=payload,
            expected=(201,),
        ).json()

    def update_review_comment(
        self, installation_id: int, owner: str, repo: str, comment_id: int, body: str
    ) -> dict[str, Any]:
        return self._request(
            'PATCH',
            f'/repos/{owner}/{repo}/pulls/comments/{comment_id}',
            installation_id=installation_id,
            json_body={'body': body},
            expected=(200,),
        ).json()

    def delete_review_comment(
        self, installation_id: int, owner: str, repo: str, comment_id: int
    ) -> None:
        self._request(
            'DELETE',
            f'/repos/{owner}/{repo}/pulls/comments/{comment_id}',
            installation_id=installation_id,
            expected=(204,),
        )

    def create_review(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        pull_number: int,
        *,
        body: str | None = None,
        event: str | None = None,
        comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if body is not None:
            payload['body'] = body
        if event is not None:
            payload['event'] = event
        if comments is not None:
            payload['comments'] = comments
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/pulls/{pull_number}/reviews',
            installation_id=installation_id,
            json_body=payload,
            expected=(200, 201),
        ).json()

    def create_commit_status(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        sha: str,
        *,
        state: str,
        context: str,
        description: str | None = None,
        target_url: str | None = None,
    ) -> dict[str, Any]:
        payload = {'state': state, 'context': context}
        if description:
            payload['description'] = description[:140]
        if target_url:
            payload['target_url'] = target_url
        return self._request(
            'POST',
            f'/repos/{owner}/{repo}/statuses/{sha}',
            installation_id=installation_id,
            json_body=payload,
            expected=(201,),
        ).json()

    def get_combined_status(
        self, installation_id: int, owner: str, repo: str, ref: str
    ) -> dict[str, Any]:
        return self._request(
            'GET',
            f'/repos/{owner}/{repo}/commits/{ref}/status',
            installation_id=installation_id,
            expected=(200,),
        ).json()

    def list_check_runs(
        self, installation_id: int, owner: str, repo: str, ref: str
    ) -> list[dict[str, Any]]:
        page = 1
        items: list[dict[str, Any]] = []
        while True:
            response = self._request(
                'GET',
                f'/repos/{owner}/{repo}/commits/{ref}/check-runs',
                installation_id=installation_id,
                params={'per_page': 100, 'page': page},
                expected=(200,),
            )
            payload = response.json()
            batch = payload.get('check_runs') or []
            items.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return items

    def find_review_thread_by_root_comment(
        self,
        installation_id: int,
        owner: str,
        repo: str,
        pull_number: int,
        root_comment_database_id: int,
    ) -> dict[str, Any] | None:
        query = """
        query($owner: String!, $repo: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $repo) {
            pullRequest(number: $number) {
              reviewThreads(first: 50, after: $after) {
                pageInfo { hasNextPage endCursor }
                nodes {
                  id
                  isResolved
                  path
                  line
                  originalLine
                  startLine
                  comments(first: 50) {
                    nodes { databaseId id }
                  }
                }
              }
            }
          }
        }
        """
        cursor: str | None = None
        while True:
            data = self.graphql(
                installation_id,
                query,
                {'owner': owner, 'repo': repo, 'number': pull_number, 'after': cursor},
            )
            threads = ((data.get('repository') or {}).get('pullRequest') or {}).get(
                'reviewThreads'
            ) or {}
            for thread in threads.get('nodes') or []:
                for comment in (thread.get('comments') or {}).get('nodes') or []:
                    if comment.get('databaseId') == root_comment_database_id:
                        return thread
            page_info = threads.get('pageInfo') or {}
            if not page_info.get('hasNextPage'):
                return None
            cursor = page_info.get('endCursor')

    def resolve_review_thread(
        self, installation_id: int, thread_node_id: str, resolved: bool
    ) -> dict[str, Any]:
        if resolved:
            mutation = """
            mutation($threadId: ID!) {
              resolveReviewThread(input: {threadId: $threadId}) {
                thread { id isResolved }
              }
            }
            """
            data = self.graphql(installation_id, mutation, {'threadId': thread_node_id})
            return data['resolveReviewThread']['thread']
        mutation = """
        mutation($threadId: ID!) {
          unresolveReviewThread(input: {threadId: $threadId}) {
            thread { id isResolved }
          }
        }
        """
        data = self.graphql(installation_id, mutation, {'threadId': thread_node_id})
        return data['unresolveReviewThread']['thread']

from __future__ import annotations

import base64
import time
from typing import Any

import requests

from .config import Settings, get_settings


class AzureDevOpsError(RuntimeError):
    pass


class AzureRateLimitedError(AzureDevOpsError):
    def __init__(
        self, reset_at_epoch: float, *, retry_after: int | None = None, message: str = ''
    ) -> None:
        super().__init__(message or f'Azure DevOps rate-limited until epoch={reset_at_epoch}')
        self.reset_at_epoch = reset_at_epoch
        self.retry_after = retry_after


def _parse_int(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class AzureDevOpsClient:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.session = requests.Session()

    def _auth_headers(self) -> dict[str, str]:
        headers = {
            'Accept': 'application/json',
            'Content-Type': 'application/json',
            'User-Agent': self.settings.app_name,
        }
        if self.settings.azdo_bearer_token:
            headers['Authorization'] = f'Bearer {self.settings.azdo_bearer_token}'
            return headers
        if self.settings.azdo_pat:
            token = base64.b64encode(f':{self.settings.azdo_pat}'.encode()).decode('ascii')
            headers['Authorization'] = f'Basic {token}'
            return headers
        raise RuntimeError('Neither AZDO_BEARER_TOKEN nor AZDO_PAT is configured')

    def _request(
        self,
        method: str,
        organization: str,
        project: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        api_version: str = '7.1',
        expected: tuple[int, ...] = (200, 201, 202, 204),
    ) -> requests.Response:
        url = f"{self.settings.azdo_api_base_url.rstrip('/')}/{organization}/{project}/_apis/{path.lstrip('/')}"
        params = dict(params or {})
        params.setdefault('api-version', api_version)
        response = self.session.request(
            method,
            url,
            headers=self._auth_headers(),
            params=params,
            json=json_body,
            timeout=60,
        )
        if response.status_code in (429, 503):
            retry_after = _parse_int(response.headers.get('Retry-After'), default=60)
            raise AzureRateLimitedError(
                time.time() + retry_after,
                retry_after=retry_after,
                message=f'Azure DevOps {method} {path} returned {response.status_code}: {response.text[:300]}',
            )
        if response.status_code not in expected:
            raise AzureDevOpsError(
                f'Azure DevOps API {method} {path} failed: {response.status_code} {response.text}'
            )
        return response

    def get_pull_request(
        self, organization: str, project: str, repository_id: str, pull_request_id: int
    ) -> dict[str, Any]:
        return self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}',
            expected=(200,),
        ).json()

    def list_pull_requests(
        self,
        organization: str,
        project: str,
        repository_id: str,
        *,
        status: str = 'all',
        source_ref_name: str | None = None,
        target_ref_name: str | None = None,
    ) -> list[dict[str, Any]]:
        page_size = 100
        skip = 0
        items: list[dict[str, Any]] = []
        while True:
            params: dict[str, Any] = {
                'searchCriteria.status': status,
                '$top': page_size,
                '$skip': skip,
            }
            if source_ref_name:
                params['searchCriteria.sourceRefName'] = source_ref_name
            if target_ref_name:
                params['searchCriteria.targetRefName'] = target_ref_name
            response = self._request(
                'GET',
                organization,
                project,
                f'git/repositories/{repository_id}/pullRequests',
                params=params,
                expected=(200,),
            )
            batch = response.json().get('value') or []
            items.extend(batch)
            if len(batch) < page_size:
                break
            skip += page_size
        return items

    def create_pull_request(
        self,
        organization: str,
        project: str,
        repository_id: str,
        *,
        source_ref_name: str,
        target_ref_name: str,
        title: str,
        description: str,
        reviewers: list[dict[str, Any]] | None = None,
        supports_iterations: bool = True,
        is_draft: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'sourceRefName': source_ref_name,
            'targetRefName': target_ref_name,
            'title': title,
            'description': description,
            'supportsIterations': supports_iterations,
            'isDraft': is_draft,
        }
        if reviewers:
            payload['reviewers'] = reviewers
        return self._request(
            'POST',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests',
            json_body=payload,
            expected=(200, 201),
        ).json()

    def update_pull_request(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        **fields: Any,
    ) -> dict[str, Any]:
        payload = {key: value for key, value in fields.items() if value is not None}
        return self._request(
            'PATCH',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}',
            json_body=payload,
            expected=(200,),
        ).json()

    def list_reviewers(
        self, organization: str, project: str, repository_id: str, pull_request_id: int
    ) -> list[dict[str, Any]]:
        response = self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/reviewers',
            expected=(200,),
        )
        return response.json().get('value') or []

    def add_or_update_reviewer(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        reviewer_id: str,
        *,
        vote: int | None = None,
        is_required: bool | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if vote is not None:
            payload['vote'] = vote
        if is_required is not None:
            payload['isRequired'] = is_required
        return self._request(
            'PUT',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/reviewers/{reviewer_id}',
            json_body=payload,
            expected=(200,),
        ).json()

    def list_threads(
        self, organization: str, project: str, repository_id: str, pull_request_id: int
    ) -> list[dict[str, Any]]:
        response = self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads',
            expected=(200,),
        )
        return response.json().get('value') or []

    def get_thread(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        thread_id: int,
    ) -> dict[str, Any]:
        return self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads/{thread_id}',
            expected=(200,),
        ).json()

    def create_thread(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request(
            'POST',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads',
            json_body=payload,
            expected=(200, 201),
        ).json()

    def update_thread(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        thread_id: int,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._request(
            'PATCH',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads/{thread_id}',
            json_body=payload,
            expected=(200,),
        ).json()

    def create_thread_comment(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        thread_id: int,
        *,
        content: str,
        parent_comment_id: int | None = None,
        comment_type: int = 1,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {'content': content, 'commentType': comment_type}
        if parent_comment_id is not None:
            payload['parentCommentId'] = parent_comment_id
        return self._request(
            'POST',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads/{thread_id}/comments',
            json_body=payload,
            expected=(200, 201),
        ).json()

    def update_thread_comment(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        thread_id: int,
        comment_id: int,
        *,
        content: str,
    ) -> dict[str, Any]:
        payload = {'content': content}
        return self._request(
            'PATCH',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/threads/{thread_id}/comments/{comment_id}',
            json_body=payload,
            expected=(200,),
        ).json()

    # NOTE: There is intentionally no `delete_thread_comment` here. Azure DevOps is
    # authoritative and never receives delete operations from this service. When a
    # GitHub user deletes a mirrored comment, the engine writes a tombstone via
    # `update_thread_comment` instead -- see `sync_github_*_comment_to_ado`.

    def list_iterations(
        self, organization: str, project: str, repository_id: str, pull_request_id: int
    ) -> list[dict[str, Any]]:
        response = self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/iterations',
            expected=(200,),
        )
        return response.json().get('value') or []

    def get_iteration_changes(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        iteration_id: int,
        compare_to: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {'$top': 2000}
        if compare_to is not None:
            params['$compareTo'] = compare_to
        response = self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/iterations/{iteration_id}/changes',
            params=params,
            expected=(200,),
        )
        return response.json().get('changeEntries') or []

    def list_pr_statuses(
        self, organization: str, project: str, repository_id: str, pull_request_id: int
    ) -> list[dict[str, Any]]:
        response = self._request(
            'GET',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/statuses',
            expected=(200,),
        )
        return response.json().get('value') or []

    def create_pr_status(
        self,
        organization: str,
        project: str,
        repository_id: str,
        pull_request_id: int,
        *,
        state: str,
        genre: str,
        name: str,
        description: str | None = None,
        target_url: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'state': state,
            'context': {'genre': genre, 'name': name},
        }
        if description:
            payload['description'] = description
        if target_url:
            payload['targetUrl'] = target_url
        return self._request(
            'POST',
            organization,
            project,
            f'git/repositories/{repository_id}/pullRequests/{pull_request_id}/statuses',
            json_body=payload,
            expected=(200, 201),
        ).json()

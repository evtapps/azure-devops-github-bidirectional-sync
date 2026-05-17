"""Regression tests for GitHub client rate-limit handling.

Pins three contracts that the production deploy depended on after the
2026-04-27 incident where the service exhausted the 5000-req/hr budget
and entered an error-loop instead of degrading gracefully:

1. Pre-flight gate: when ``X-RateLimit-Remaining`` (last seen) is below
   ``github_rate_limit_floor`` and the reset is in the future, the next
   request short-circuits to ``RateLimitedError`` without burning a
   request against the limited window.
2. Reactive gate on 429: response with ``Retry-After`` header is parsed
   into the typed error so the orchestrator can return 503/Retry-After
   to webhook senders instead of 500.
3. Reactive gate on secondary rate limit (403 + "secondary rate limit"
   body): distinguished from primary, retry_after capped at 300 s.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ado_gh_sync.clients_github import GitHubClient, RateLimitedError  # noqa: E402
from ado_gh_sync.config import Settings  # noqa: E402


def _fake_response(
    status_code: int = 200,
    text: str = '',
    headers: dict | None = None,
    json_payload: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        status_code=status_code,
        text=text,
        headers=headers or {},
        json=lambda payload=json_payload or {}: payload,
    )


class GitHubRateLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(_env_file=None, github_app_id='1', github_app_private_key='dummy')
        self.client = GitHubClient(self.settings)
        # Sidestep JWT signing in tests: the rate-limit logic doesn't depend on auth
        # headers, only on the response side. Patch _base_headers for the lifetime
        # of each test so we don't have to provision a valid RSA key.
        self._headers_patch = mock.patch.object(
            self.client, '_base_headers', return_value={'Authorization': 'Bearer test'}
        )
        self._headers_patch.start()

    def tearDown(self) -> None:
        self._headers_patch.stop()

    def _patch_session(self, response: SimpleNamespace) -> mock._patch:
        return mock.patch.object(self.client.session, 'request', return_value=response)

    def test_preflight_raises_when_remaining_below_floor(self) -> None:
        self.client._rate_remaining = 5
        self.client._rate_reset_epoch = time.time() + 60
        with mock.patch.object(self.client.session, 'request') as patched:
            with self.assertRaises(RateLimitedError) as ctx:
                self.client._request('GET', '/repos/o/r/pulls')
            self.assertFalse(patched.called)
        self.assertGreater(ctx.exception.reset_at_epoch, time.time())

    def test_preflight_passes_when_floor_satisfied(self) -> None:
        self.client._rate_remaining = 4999
        response = _fake_response(
            status_code=200,
            headers={
                'X-RateLimit-Remaining': '4998',
                'X-RateLimit-Reset': str(int(time.time()) + 60),
            },
        )
        with self._patch_session(response):
            result = self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client._rate_remaining, 4998)

    def test_preflight_passes_when_reset_already_past(self) -> None:
        # If the reset time has elapsed, our cached `remaining` is stale; let the request proceed.
        self.client._rate_remaining = 0
        self.client._rate_reset_epoch = time.time() - 30
        response = _fake_response(
            status_code=200,
            headers={
                'X-RateLimit-Remaining': '5000',
                'X-RateLimit-Reset': str(int(time.time()) + 3600),
            },
        )
        with self._patch_session(response):
            result = self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
        self.assertEqual(result.status_code, 200)

    def test_429_translates_to_rate_limited_error_with_retry_after(self) -> None:
        response = _fake_response(
            status_code=429, text='too many requests', headers={'Retry-After': '30'}
        )
        with self._patch_session(response), self.assertRaises(RateLimitedError) as ctx:
            self.client._request('GET', '/repos/o/r/pulls')
        self.assertEqual(ctx.exception.retry_after, 30)
        self.assertFalse(ctx.exception.secondary)
        self.assertGreater(ctx.exception.reset_at_epoch, time.time())

    def test_403_secondary_rate_limit_is_capped_at_300(self) -> None:
        response = _fake_response(
            status_code=403,
            text='You have exceeded a secondary rate limit. Please wait...',
            headers={'Retry-After': '7200'},
        )
        with self._patch_session(response), self.assertRaises(RateLimitedError) as ctx:
            self.client._request('GET', '/repos/o/r/pulls')
        self.assertTrue(ctx.exception.secondary)
        self.assertEqual(ctx.exception.retry_after, 7200)
        # reset_at_epoch derives from min(retry_after, 300) so is at most 300s out.
        self.assertLessEqual(ctx.exception.reset_at_epoch - time.time(), 301)

    def test_403_primary_rate_limit_uses_rate_reset(self) -> None:
        future_reset = int(time.time()) + 600
        response = _fake_response(
            status_code=403,
            text='API rate limit exceeded for installation ID 12345.',
            headers={
                'X-RateLimit-Remaining': '0',
                'X-RateLimit-Reset': str(future_reset),
                'X-RateLimit-Resource': 'core',
            },
        )
        with self._patch_session(response), self.assertRaises(RateLimitedError) as ctx:
            self.client._request('GET', '/repos/o/r/pulls')
        self.assertFalse(ctx.exception.secondary)
        self.assertEqual(ctx.exception.resource, 'core')
        self.assertEqual(int(ctx.exception.reset_at_epoch), future_reset)

    def test_record_rate_limit_updates_state(self) -> None:
        future_reset = int(time.time()) + 3600
        response = _fake_response(
            status_code=200,
            headers={
                'X-RateLimit-Remaining': '4321',
                'X-RateLimit-Reset': str(future_reset),
                'X-RateLimit-Resource': 'core',
            },
        )
        with self._patch_session(response):
            self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
        self.assertEqual(self.client._rate_remaining, 4321)
        self.assertEqual(int(self.client._rate_reset_epoch), future_reset)
        self.assertEqual(self.client._rate_resource, 'core')

    def test_non_rate_limit_403_still_raises_github_error(self) -> None:
        from ado_gh_sync.clients_github import GitHubError

        response = _fake_response(status_code=403, text='Resource not accessible by integration')
        with self._patch_session(response), self.assertRaises(GitHubError) as ctx:
            self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
        self.assertNotIsInstance(ctx.exception, RateLimitedError)


class GitHubETagCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.settings = Settings(_env_file=None, github_app_id='1', github_app_private_key='dummy')
        self.client = GitHubClient(self.settings)
        self._headers_patch = mock.patch.object(
            self.client, '_base_headers', return_value={'Authorization': 'Bearer test'}
        )
        self._headers_patch.start()

    def tearDown(self) -> None:
        self._headers_patch.stop()

    def test_first_get_caches_etag_and_second_get_sends_if_none_match(self) -> None:
        first = _fake_response(
            status_code=200, headers={'ETag': 'W/"abc123"'}, json_payload=[{'number': 1}]
        )
        second = _fake_response(status_code=304, headers={'ETag': 'W/"abc123"'})
        with mock.patch.object(
            self.client.session, 'request', side_effect=[first, second]
        ) as patched:
            r1 = self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
            self.assertEqual(r1.json(), [{'number': 1}])
            r2 = self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json(), [{'number': 1}])
        self.assertEqual(patched.call_count, 2)
        first_headers = patched.call_args_list[0].kwargs['headers']
        second_headers = patched.call_args_list[1].kwargs['headers']
        self.assertNotIn('If-None-Match', first_headers)
        self.assertEqual(second_headers.get('If-None-Match'), 'W/"abc123"')

    def test_304_returns_cached_payload_unmodified(self) -> None:
        first = _fake_response(
            status_code=200, headers={'ETag': '"v1"'}, json_payload={'foo': 'bar'}
        )
        second = _fake_response(status_code=304, headers={'ETag': '"v1"'})
        with mock.patch.object(self.client.session, 'request', side_effect=[first, second]):
            self.client._request('GET', '/x', expected=(200,))
            cached = self.client._request('GET', '/x', expected=(200,))
        self.assertEqual(cached.json(), {'foo': 'bar'})
        self.assertEqual(cached.status_code, 200)

    def test_distinct_params_use_distinct_cache_keys(self) -> None:
        page1 = _fake_response(
            status_code=200, headers={'ETag': '"p1"'}, json_payload=[{'page': 1}]
        )
        page2 = _fake_response(
            status_code=200, headers={'ETag': '"p2"'}, json_payload=[{'page': 2}]
        )
        with mock.patch.object(self.client.session, 'request', side_effect=[page1, page2]):
            self.client._request(
                'GET', '/repos/o/r/pulls', params={'page': 1, 'per_page': 100}, expected=(200,)
            )
            self.client._request(
                'GET', '/repos/o/r/pulls', params={'page': 2, 'per_page': 100}, expected=(200,)
            )
        self.assertEqual(len(self.client._etag_cache), 2)

    def test_use_etag_false_skips_cache(self) -> None:
        # POSTs and other non-cacheable callers shouldn't store/lookup.
        response = _fake_response(
            status_code=201, headers={'ETag': '"x"'}, json_payload={'token': 't'}
        )
        with mock.patch.object(self.client.session, 'request', return_value=response):
            self.client._request(
                'POST', '/app/installations/1/access_tokens', json_body={}, expected=(201,)
            )
        self.assertEqual(len(self.client._etag_cache), 0)

    def test_expired_entry_is_evicted(self) -> None:
        # Manually insert a stale entry, then make sure the next GET re-fetches without If-None-Match.
        key = ('/repos/o/r/pulls', frozenset())
        self.client._etag_cache[key] = (
            '"old"',
            [{'cached': True}],
            time.time() - 4000,
        )  # > 3600s old
        fresh = _fake_response(
            status_code=200, headers={'ETag': '"new"'}, json_payload=[{'cached': False}]
        )
        with mock.patch.object(self.client.session, 'request', return_value=fresh) as patched:
            result = self.client._request('GET', '/repos/o/r/pulls', expected=(200,))
        sent_headers = patched.call_args.kwargs['headers']
        self.assertNotIn('If-None-Match', sent_headers)
        self.assertEqual(result.json(), [{'cached': False}])

    def test_non_get_method_does_not_use_cache(self) -> None:
        response = _fake_response(
            status_code=200, headers={'ETag': '"x"'}, json_payload={'updated': True}
        )
        with mock.patch.object(self.client.session, 'request', return_value=response):
            self.client._request(
                'PATCH', '/repos/o/r/pulls/1', json_body={'title': 'x'}, expected=(200,)
            )
        self.assertEqual(len(self.client._etag_cache), 0)


if __name__ == '__main__':
    unittest.main()

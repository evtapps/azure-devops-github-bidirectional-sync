"""Regression tests for ``gitmirror`` URL encoding and ADO-destructive guards.

Two invariants are pinned here:

1. ``_ado_git_url`` percent-encodes every path segment. A production reconcile
   failure exposed that organization and project segments were being
   interpolated raw -- a project named ``Example Project`` (with a space)
   produced a URL with literal spaces and curl rejected it::

       fatal: unable to access '...': URL rejected: Malformed input to a URL function

   Unlike ``requests`` (which silently re-quotes URLs in
   ``PreparedRequest.prepare_url``), git/curl does *not* auto-encode.

2. ``delete_ref`` refuses ``destination='ado'``. Azure DevOps is the
   authoritative system and never receives delete operations from this
   service. The reconciler used to call ``delete_ref(pair, 'ado', ...)`` for
   non-protected refs that GitHub lacked, which on a fresh deploy meant every
   non-protected ADO branch was a deletion candidate; only ADO branch policies
   blocked the damage in production.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ado_gh_sync.gitmirror import GitMirrorManager  # noqa: E402


def _manager(base_url: str = 'https://dev.azure.com') -> GitMirrorManager:
    # Bypass __init__: it instantiates Settings and creates mirror dirs, neither
    # of which the URL builder needs.
    mgr = GitMirrorManager.__new__(GitMirrorManager)
    mgr.settings = SimpleNamespace(azdo_api_base_url=base_url)
    return mgr


class AdoGitUrlEncodingTests(unittest.TestCase):
    def test_project_with_spaces_is_percent_encoded(self) -> None:
        pair = SimpleNamespace(
            ado_organization='example-org',
            ado_project='Example Project',
            ado_repository_name='example-repo',
        )
        url = _manager()._ado_git_url(pair)
        self.assertEqual(
            url,
            'https://dev.azure.com/example-org/Example%20Project/_git/example-repo',
        )
        self.assertNotIn(' ', url)

    def test_organization_and_repo_name_are_percent_encoded(self) -> None:
        pair = SimpleNamespace(
            ado_organization='org with space',
            ado_project='Project/With/Slashes',
            ado_repository_name='repo with space',
        )
        url = _manager()._ado_git_url(pair)
        # safe='' encodes '/' inside a segment to %2F so it can't escape into a path.
        self.assertEqual(
            url,
            'https://dev.azure.com/org%20with%20space/Project%2FWith%2FSlashes/_git/repo%20with%20space',
        )

    def test_trailing_slash_on_base_is_stripped(self) -> None:
        pair = SimpleNamespace(
            ado_organization='example-org',
            ado_project='Example Project',
            ado_repository_name='r',
        )
        url = _manager(base_url='https://dev.azure.com/')._ado_git_url(pair)
        self.assertEqual(url, 'https://dev.azure.com/example-org/Example%20Project/_git/r')


class DeleteRefAdoGuardTests(unittest.TestCase):
    """ADO is authoritative -- ``delete_ref`` must refuse ``destination='ado'``."""

    def test_delete_ref_to_ado_raises(self) -> None:
        mgr = _manager()
        pair = SimpleNamespace(
            ado_organization='example-org',
            ado_project='Example Project',
            ado_repository_name='r',
            gh_owner='example-gh-org',
            gh_repo='r',
        )
        with self.assertRaises(RuntimeError) as ctx:
            mgr.delete_ref(pair, 'ado', 'refs/heads/development')
        self.assertIn('Azure DevOps', str(ctx.exception))
        self.assertIn('never receives delete', str(ctx.exception))

    def test_delete_ref_unknown_destination_raises_value_error(self) -> None:
        mgr = _manager()
        pair = SimpleNamespace(
            ado_organization='o',
            ado_project='p',
            ado_repository_name='r',
            gh_owner='o',
            gh_repo='r',
        )
        with self.assertRaises(ValueError):
            mgr.delete_ref(pair, 'gitlab', 'refs/heads/x')


if __name__ == '__main__':
    unittest.main()

"""Regression tests for `Settings.protected_branch_patterns` env parsing.

These tests pin the behavior that broke startup before commit:
`pydantic-settings` JSON-decoded the env value before our `field_validator`
ran, so a documented CSV like ``main,release/*,hotfix/*`` raised
``SettingsError`` and the app crashed at import time.

Running these tests:

    PYTHONPATH=src python -m unittest discover -s tests -v
"""

from __future__ import annotations

import os
import sys
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / 'src'
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from ado_gh_sync import cli, config  # noqa: E402


def _settings_env_keys() -> Iterator[str]:
    yield 'PROTECTED_BRANCH_PATTERNS'
    yield 'protected_branch_patterns'


def _scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return an os.environ snapshot with our settings keys removed.

    Avoids the test inheriting an outer-shell ``PROTECTED_BRANCH_PATTERNS``
    that would silently override what the test is trying to assert.
    """
    env = {k: v for k, v in os.environ.items() if k not in set(_settings_env_keys())}
    if extra:
        env.update(extra)
    return env


class ProtectedBranchPatternsParsingTests(unittest.TestCase):
    """Direct ``Settings`` construction with ``_env_file=None`` to skip dotenv."""

    def test_csv_env_value_parses_into_list(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env({'PROTECTED_BRANCH_PATTERNS': 'main,release/*,hotfix/*'}),
            clear=True,
        ):
            settings = config.Settings(_env_file=None)
        self.assertEqual(
            settings.protected_branch_patterns,
            ['main', 'release/*', 'hotfix/*'],
        )

    def test_csv_with_whitespace_and_empty_entries_is_cleaned(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env({'PROTECTED_BRANCH_PATTERNS': '  main , ,release/* ,, hotfix/*  '}),
            clear=True,
        ):
            settings = config.Settings(_env_file=None)
        self.assertEqual(
            settings.protected_branch_patterns,
            ['main', 'release/*', 'hotfix/*'],
        )

    def test_unset_env_falls_back_to_defaults(self) -> None:
        with mock.patch.dict(os.environ, _scrubbed_env(), clear=True):
            settings = config.Settings(_env_file=None)
        self.assertEqual(
            settings.protected_branch_patterns,
            ['main', 'master', 'release/*', 'hotfix/*'],
        )

    def test_single_value_without_separator_parses(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env({'PROTECTED_BRANCH_PATTERNS': 'main'}),
            clear=True,
        ):
            settings = config.Settings(_env_file=None)
        self.assertEqual(settings.protected_branch_patterns, ['main'])


class CliProtectedBranchesDefaultTests(unittest.TestCase):
    """``cli.build_parser`` joins ``Settings.protected_branch_patterns`` for
    its ``--protected-branches`` default. If the field-level fix regresses,
    constructing the parser will raise during ``get_settings()``.
    """

    def setUp(self) -> None:
        config.get_settings.cache_clear()

    def tearDown(self) -> None:
        config.get_settings.cache_clear()

    def test_cli_default_reflects_csv_env(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env({'PROTECTED_BRANCH_PATTERNS': 'main,release/*'}),
            clear=True,
        ):
            parser = cli.build_parser()
            args = parser.parse_args(
                [
                    'add-repo-pair',
                    '--name',
                    'demo',
                    '--gh-owner',
                    'demo-org',
                    '--gh-repo',
                    'demo-repo',
                    '--ado-organization',
                    'demo-ado-org',
                    '--ado-project',
                    'demo-project',
                    '--ado-repository-id',
                    'demo-id',
                    '--ado-repository-name',
                    'demo-name',
                ]
            )
        self.assertEqual(args.protected_branches, 'main,release/*')


if __name__ == '__main__':
    unittest.main()

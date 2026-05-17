"""Regression tests for `Settings` DB-pool sizing fields.

These tests pin the env contract for `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`,
`DB_POOL_TIMEOUT`, and `DB_POOL_RECYCLE`. They guard against accidental
regressions where someone reverts the pool config to SQLAlchemy defaults
(5 + 10 + 30s) and re-introduces the production pool-exhaustion bug.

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

from ado_gh_sync import config  # noqa: E402


def _settings_env_keys() -> Iterator[str]:
    yield 'DB_POOL_SIZE'
    yield 'DB_MAX_OVERFLOW'
    yield 'DB_POOL_TIMEOUT'
    yield 'DB_POOL_RECYCLE'


def _scrubbed_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in set(_settings_env_keys())}
    if extra:
        env.update(extra)
    return env


class DbPoolDefaultsTests(unittest.TestCase):
    def test_defaults_when_unset(self) -> None:
        with mock.patch.dict(os.environ, _scrubbed_env(), clear=True):
            settings = config.Settings(_env_file=None)
        self.assertEqual(settings.db_pool_size, 10)
        self.assertEqual(settings.db_max_overflow, 20)
        self.assertEqual(settings.db_pool_timeout, 10)
        self.assertEqual(settings.db_pool_recycle, 1800)

    def test_env_overrides_apply(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env(
                {
                    'DB_POOL_SIZE': '15',
                    'DB_MAX_OVERFLOW': '40',
                    'DB_POOL_TIMEOUT': '5',
                    'DB_POOL_RECYCLE': '600',
                }
            ),
            clear=True,
        ):
            settings = config.Settings(_env_file=None)
        self.assertEqual(settings.db_pool_size, 15)
        self.assertEqual(settings.db_max_overflow, 40)
        self.assertEqual(settings.db_pool_timeout, 5)
        self.assertEqual(settings.db_pool_recycle, 600)

    def test_partial_env_keeps_defaults_for_unset(self) -> None:
        with mock.patch.dict(
            os.environ,
            _scrubbed_env({'DB_POOL_SIZE': '8'}),
            clear=True,
        ):
            settings = config.Settings(_env_file=None)
        self.assertEqual(settings.db_pool_size, 8)
        # Unset siblings keep their defaults — guards against a future refactor
        # that accidentally couples these fields together.
        self.assertEqual(settings.db_max_overflow, 20)
        self.assertEqual(settings.db_pool_timeout, 10)
        self.assertEqual(settings.db_pool_recycle, 1800)

    def test_pool_ceiling_remains_above_legacy_defaults(self) -> None:
        # Sanity guard: the whole point of this change is to ship a ceiling
        # higher than SQLAlchemy's defaults of 5 + 10 = 15. If someone lowers
        # these defaults below that bar, this test should fail loudly.
        with mock.patch.dict(os.environ, _scrubbed_env(), clear=True):
            settings = config.Settings(_env_file=None)
        self.assertGreater(settings.db_pool_size + settings.db_max_overflow, 15)


if __name__ == '__main__':
    unittest.main()

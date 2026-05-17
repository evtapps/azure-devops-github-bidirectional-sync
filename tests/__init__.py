"""Shared test bootstrap.

Pins env-driven settings BEFORE any test module imports the package, so
`get_settings()` (which is lru-cached) and `database.ENGINE` (built at
module import) bind to a writable, ephemeral location instead of the
production defaults `/data/ado-gh-sync.db` and `/data/mirrors`.
"""

from __future__ import annotations

import os
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

os.environ.setdefault('DATABASE_URL', 'sqlite+pysqlite:///:memory:')
os.environ.setdefault('MIRROR_ROOT', str(_REPO_ROOT / '.test-mirror-root'))

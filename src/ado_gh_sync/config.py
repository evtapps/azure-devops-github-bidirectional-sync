from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file='.env',
        env_file_encoding='utf-8',
        case_sensitive=False,
        extra='ignore',
    )

    app_name: str = 'ado-gh-sync'
    log_level: str = 'INFO'
    database_url: str = 'sqlite:////data/ado-gh-sync.db'
    # SQLAlchemy QueuePool sizing. The webhook path runs on starlette's ~40-thread
    # threadpool and the reconcile worker runs on its own daemon thread. Anything
    # that holds a session across slow remote I/O (HTTP, git) keeps a connection
    # checked out, so the pool ceiling has to comfortably exceed observed steady-
    # state concurrency. 10 + 20 = 30 stays well under Azure Postgres Flex Server's
    # default `max_connections=100` for Burstable SKUs. pool_timeout=10 (vs the
    # SQLAlchemy default of 30) makes a stuck reconcile fail fast instead of
    # silently starving webhook handlers for half a minute.
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_timeout: int = 10
    db_pool_recycle: int = 1800
    mirror_root: str = '/data/mirrors'
    public_base_url: str = 'http://localhost:8000'
    reconcile_interval_seconds: int = 60
    full_reconcile_interval_seconds: int = 1800
    change_detection_enabled: bool = True
    completed_pr_safety_seconds: int = 1800
    github_rate_limit_floor: int = 100

    protected_branch_patterns: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ['main', 'master', 'release/*', 'hotfix/*']
    )
    allow_github_feature_branch_pushes: bool = True
    allow_github_pr_creation: bool = True
    allow_github_close_to_ado: bool = False
    allow_github_merge_to_ado: bool = False
    sync_commit_statuses: bool = True
    sync_pr_statuses: bool = True

    github_api_url: str = 'https://api.github.com'
    github_git_base_url: str = 'https://github.com'
    github_api_version: str = '2022-11-28'
    github_app_id: str | None = None
    github_app_private_key: str | None = None
    github_webhook_secret: str | None = None
    github_bot_login: str | None = None

    azdo_api_base_url: str = 'https://dev.azure.com'
    azdo_pat: str | None = None
    azdo_bearer_token: str | None = None
    azdo_webhook_username: str | None = None
    azdo_webhook_password: str | None = None
    azdo_webhook_shared_secret_header_name: str | None = None
    azdo_webhook_shared_secret_header_value: str | None = None

    @field_validator('protected_branch_patterns', mode='before')
    @classmethod
    def _split_patterns(cls, value: object) -> list[str]:
        if value is None:
            return ['main', 'master', 'release/*', 'hotfix/*']
        if isinstance(value, list):
            return [str(x).strip() for x in value if str(x).strip()]
        if isinstance(value, str):
            return [part.strip() for part in value.split(',') if part.strip()]
        raise TypeError('Unsupported protected_branch_patterns value')

    @field_validator('github_app_private_key', mode='before')
    @classmethod
    def _normalize_private_key(cls, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, str):
            return value.replace('\\n', '\n')
        return value

    @property
    def mirror_root_path(self) -> Path:
        return Path(self.mirror_root)

    def ensure_directories(self) -> None:
        self.mirror_root_path.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

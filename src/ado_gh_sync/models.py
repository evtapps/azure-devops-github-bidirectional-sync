from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


class RepoPair(Base):
    __tablename__ = 'repo_pairs'
    __table_args__ = (
        UniqueConstraint('gh_owner', 'gh_repo', name='uq_repo_pairs_gh'),
        UniqueConstraint(
            'ado_organization', 'ado_project', 'ado_repository_id', name='uq_repo_pairs_ado'
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)

    gh_owner: Mapped[str] = mapped_column(String(255), nullable=False)
    gh_repo: Mapped[str] = mapped_column(String(255), nullable=False)
    gh_installation_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    ado_organization: Mapped[str] = mapped_column(String(255), nullable=False)
    ado_project: Mapped[str] = mapped_column(String(255), nullable=False)
    ado_repository_id: Mapped[str] = mapped_column(String(255), nullable=False)
    ado_repository_name: Mapped[str] = mapped_column(String(255), nullable=False)

    default_branch: Mapped[str] = mapped_column(
        String(255), default='refs/heads/main', nullable=False
    )
    protected_branch_patterns_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)

    allow_github_feature_branch_pushes: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False
    )
    allow_github_pr_creation: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_github_close_to_ado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    allow_github_merge_to_ado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    pull_request_maps: Mapped[list[PullRequestMap]] = relationship(
        back_populates='repo_pair', cascade='all, delete-orphan'
    )
    user_mappings: Mapped[list[UserMapping]] = relationship(
        back_populates='repo_pair', cascade='all, delete-orphan'
    )


class UserMapping(Base):
    __tablename__ = 'user_mappings'
    __table_args__ = (
        UniqueConstraint('repo_pair_id', 'ado_user_id', name='uq_user_mappings_ado_user_id'),
        UniqueConstraint('repo_pair_id', 'gh_login', name='uq_user_mappings_gh_login'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )

    ado_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ado_unique_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ado_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    gh_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gh_login: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gh_display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    repo_pair: Mapped[RepoPair] = relationship(back_populates='user_mappings')


class PullRequestMap(Base):
    __tablename__ = 'pull_request_maps'
    __table_args__ = (
        UniqueConstraint('repo_pair_id', 'ado_pull_request_id', name='uq_pr_maps_ado_pr'),
        UniqueConstraint('repo_pair_id', 'gh_pull_number', name='uq_pr_maps_gh_pr'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )

    ado_pull_request_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gh_pull_number: Mapped[int] = mapped_column(BigInteger, nullable=False)

    origin: Mapped[str] = mapped_column(String(32), default='ado', nullable=False)
    source_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(255), nullable=False)

    ado_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gh_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_head_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_synced_ado_pr_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_synced_threads_revision: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    completed_merge_strategy: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    repo_pair: Mapped[RepoPair] = relationship(back_populates='pull_request_maps')
    thread_maps: Mapped[list[ThreadMap]] = relationship(
        back_populates='pull_request_map', cascade='all, delete-orphan'
    )


class ThreadMap(Base):
    __tablename__ = 'thread_maps'
    __table_args__ = (
        UniqueConstraint('repo_pair_id', 'ado_thread_id', name='uq_thread_maps_ado_thread'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )
    pull_request_map_id: Mapped[int] = mapped_column(
        ForeignKey('pull_request_maps.id', ondelete='CASCADE'), nullable=False
    )

    ado_thread_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ado_thread_kind: Mapped[str] = mapped_column(String(32), default='general', nullable=False)

    gh_issue_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gh_review_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    gh_review_thread_node_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gh_review_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    pull_request_map: Mapped[PullRequestMap] = relationship(back_populates='thread_maps')
    comment_maps: Mapped[list[CommentMap]] = relationship(
        back_populates='thread_map', cascade='all, delete-orphan'
    )


class CommentMap(Base):
    __tablename__ = 'comment_maps'
    __table_args__ = (
        # ADO comment IDs are thread-scoped (the first comment in every new thread is id=1),
        # so uniqueness must include the thread, not just the repo pair.
        UniqueConstraint(
            'repo_pair_id', 'thread_map_id', 'ado_comment_id', name='uq_comment_maps_ado_comment'
        ),
        UniqueConstraint(
            'repo_pair_id', 'gh_comment_id', 'gh_comment_type', name='uq_comment_maps_gh_comment'
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )
    thread_map_id: Mapped[int] = mapped_column(
        ForeignKey('thread_maps.id', ondelete='CASCADE'), nullable=False
    )

    ado_comment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gh_comment_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    gh_comment_type: Mapped[str] = mapped_column(String(32), default='issue', nullable=False)
    is_root: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    parent_ado_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    parent_gh_comment_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    metadata_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

    thread_map: Mapped[ThreadMap] = relationship(back_populates='comment_maps')


class RefState(Base):
    __tablename__ = 'ref_states'
    __table_args__ = (UniqueConstraint('repo_pair_id', 'ref_name', name='uq_ref_states_ref'),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )
    ref_name: Mapped[str] = mapped_column(String(512), nullable=False)

    ado_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    gh_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    divergence_detected: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class Delivery(Base):
    __tablename__ = 'deliveries'
    __table_args__ = (
        UniqueConstraint('source', 'delivery_id', name='uq_deliveries_source_delivery'),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    delivery_id: Mapped[str] = mapped_column(String(255), nullable=False)
    event_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, nullable=False
    )


class EchoOperation(Base):
    __tablename__ = 'echo_operations'

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_system: Mapped[str] = mapped_column(String(16), nullable=False)
    target_system: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_key: Mapped[str] = mapped_column(String(255), nullable=False)
    repo_pair_id: Mapped[int | None] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class StatusMirror(Base):
    # Persistent dedup of outbound GitHub commit-status POSTs. GitHub enforces a hard
    # 1000-statuses-per-(SHA, context) cap; without dedup the reconciler re-POSTs
    # identical statuses every cycle and accumulates against the cap until it 422s
    # forever. exhausted_at is the terminal flag set when that 422 fires.
    __tablename__ = 'status_mirrors'
    __table_args__ = (
        UniqueConstraint(
            'repo_pair_id',
            'gh_owner',
            'gh_repo',
            'sha',
            'context',
            name='uq_status_mirrors_target',
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )
    gh_owner: Mapped[str] = mapped_column(String(255), nullable=False)
    gh_repo: Mapped[str] = mapped_column(String(255), nullable=False)
    sha: Mapped[str] = mapped_column(String(64), nullable=False)
    context: Mapped[str] = mapped_column(String(255), nullable=False)

    last_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_target_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_posted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    exhausted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class AdoPrStatusMirror(Base):
    # Persistent dedup of outbound Azure DevOps PR-status POSTs. ADO enforces a hard
    # 10000-statuses-per-pull-request cap (PR-wide, across all (sha, context) tuples,
    # NOT per (sha, context) like GitHub's 1000-per-(SHA, context) cap). Without
    # dedup the reconciler re-POSTs identical statuses every cycle and accumulates
    # against the cap until ADO returns 500 CodeReviewTooManyStatusRecords forever.
    #
    # The exhaustion flag for the PR-wide cap lives on
    # PullRequestMap.metadata_json['ado_statuses_exhausted_at'] (string ISO 8601),
    # NOT on this table — a (sha, context)-keyed flag would be the wrong shape
    # for a PR-wide cap. This table only stores per-(sha, genre, name) last-write
    # state so identical reposts can be skipped at the POST site.
    __tablename__ = 'ado_pr_status_mirrors'
    __table_args__ = (
        UniqueConstraint(
            'repo_pair_id',
            'ado_pull_request_id',
            'sha',
            'context_genre',
            'context_name',
            name='uq_ado_pr_status_mirrors_target',
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    repo_pair_id: Mapped[int] = mapped_column(
        ForeignKey('repo_pairs.id', ondelete='CASCADE'), nullable=False
    )
    ado_pull_request_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha: Mapped[str] = mapped_column(String(64), nullable=False)
    context_genre: Mapped[str] = mapped_column(String(64), nullable=False)
    context_name: Mapped[str] = mapped_column(String(255), nullable=False)

    last_state: Mapped[str | None] = mapped_column(String(32), nullable=True)
    last_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_target_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_posted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )

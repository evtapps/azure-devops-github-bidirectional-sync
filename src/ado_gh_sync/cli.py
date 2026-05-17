from __future__ import annotations

import argparse
import json

from sqlalchemy import select, update

from .config import get_settings
from .database import session_scope
from .models import PullRequestMap, RepoPair, UserMapping
from .sync_engine import SyncEngine


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='ado-gh-sync')
    subparsers = parser.add_subparsers(dest='command', required=True)

    subparsers.add_parser('init-db')

    add_pair = subparsers.add_parser('add-repo-pair')
    add_pair.add_argument('--name', required=True)
    add_pair.add_argument('--gh-owner', required=True)
    add_pair.add_argument('--gh-repo', required=True)
    add_pair.add_argument('--ado-organization', required=True)
    add_pair.add_argument('--ado-project', required=True)
    add_pair.add_argument('--ado-repository-id', required=True)
    add_pair.add_argument('--ado-repository-name', required=True)
    add_pair.add_argument('--default-branch', default='refs/heads/main')
    add_pair.add_argument(
        '--protected-branches', default=','.join(get_settings().protected_branch_patterns)
    )
    add_pair.add_argument('--allow-gh-feature-branch-pushes', action='store_true')
    add_pair.add_argument('--allow-gh-pr-creation', action='store_true')
    add_pair.add_argument('--allow-gh-close-to-ado', action='store_true')
    add_pair.add_argument('--allow-gh-merge-to-ado', action='store_true')

    list_pairs = subparsers.add_parser('list-repo-pairs')
    _ = list_pairs

    add_user = subparsers.add_parser('add-user-mapping')
    add_user.add_argument('--repo-pair-id', required=True, type=int)
    add_user.add_argument('--ado-user-id')
    add_user.add_argument('--ado-unique-name')
    add_user.add_argument('--ado-display-name')
    add_user.add_argument('--gh-user-id', type=int)
    add_user.add_argument('--gh-login')
    add_user.add_argument('--gh-display-name')

    force_sync = subparsers.add_parser('force-sync')
    target = force_sync.add_mutually_exclusive_group(required=True)
    target.add_argument('--ado-pr-id', type=int)
    target.add_argument('--repo-pair-id', type=int)
    target.add_argument('--pair-name')
    target.add_argument('--all', action='store_true')

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    engine = SyncEngine(get_settings())

    if args.command == 'init-db':
        engine.init_db()
        print('Database initialized')
        return

    with session_scope() as session:
        if args.command == 'add-repo-pair':
            pair = RepoPair(
                name=args.name,
                gh_owner=args.gh_owner,
                gh_repo=args.gh_repo,
                ado_organization=args.ado_organization,
                ado_project=args.ado_project,
                ado_repository_id=args.ado_repository_id,
                ado_repository_name=args.ado_repository_name,
                default_branch=args.default_branch,
                protected_branch_patterns_json=[
                    x.strip() for x in args.protected_branches.split(',') if x.strip()
                ],
                allow_github_feature_branch_pushes=bool(args.allow_gh_feature_branch_pushes),
                allow_github_pr_creation=bool(args.allow_gh_pr_creation),
                allow_github_close_to_ado=bool(args.allow_gh_close_to_ado),
                allow_github_merge_to_ado=bool(args.allow_gh_merge_to_ado),
            )
            session.add(pair)
            session.flush()
            print(f'Repo pair created with id={pair.id}')
            return

        if args.command == 'list-repo-pairs':
            pairs = session.scalars(select(RepoPair)).all()
            for pair in pairs:
                print(
                    json.dumps(
                        {
                            'id': pair.id,
                            'name': pair.name,
                            'github': f'{pair.gh_owner}/{pair.gh_repo}',
                            'ado': {
                                'organization': pair.ado_organization,
                                'project': pair.ado_project,
                                'repository_id': pair.ado_repository_id,
                                'repository_name': pair.ado_repository_name,
                            },
                            'default_branch': pair.default_branch,
                            'protected_branch_patterns': pair.protected_branch_patterns_json,
                            'allow_github_feature_branch_pushes': pair.allow_github_feature_branch_pushes,
                            'allow_github_pr_creation': pair.allow_github_pr_creation,
                            'allow_github_close_to_ado': pair.allow_github_close_to_ado,
                            'allow_github_merge_to_ado': pair.allow_github_merge_to_ado,
                        },
                        indent=2,
                    )
                )
            return

        if args.command == 'add-user-mapping':
            mapping = UserMapping(
                repo_pair_id=args.repo_pair_id,
                ado_user_id=args.ado_user_id,
                ado_unique_name=args.ado_unique_name,
                ado_display_name=args.ado_display_name,
                gh_user_id=args.gh_user_id,
                gh_login=args.gh_login,
                gh_display_name=args.gh_display_name,
            )
            session.add(mapping)
            session.flush()
            print(f'User mapping created with id={mapping.id}')
            return

        if args.command == 'force-sync':
            stmt = update(PullRequestMap).values(
                last_synced_head_sha=None,
                last_synced_ado_pr_updated_at=None,
                last_synced_threads_revision=None,
                last_synced_at=None,
            )
            if args.ado_pr_id is not None:
                stmt = stmt.where(PullRequestMap.ado_pull_request_id == args.ado_pr_id)
            elif args.repo_pair_id is not None:
                stmt = stmt.where(PullRequestMap.repo_pair_id == args.repo_pair_id)
            elif args.pair_name:
                pair = session.scalar(select(RepoPair).where(RepoPair.name == args.pair_name))
                if pair is None:
                    raise SystemExit(f'No repo pair found with name={args.pair_name!r}')
                stmt = stmt.where(PullRequestMap.repo_pair_id == pair.id)
            result = session.execute(stmt)
            print(f'Force-sync invalidated {result.rowcount} pull request map(s)')
            return


if __name__ == '__main__':
    main()

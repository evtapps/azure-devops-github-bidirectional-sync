from __future__ import annotations

import base64
import logging
import os
import shlex
import subprocess
from pathlib import Path
from urllib.parse import quote

from .config import Settings, get_settings
from .models import RepoPair
from .utils import is_branch_ref, is_tag_ref, normalize_ref, short_ref

logger = logging.getLogger(__name__)


class GitMirrorManager:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.settings.ensure_directories()

    def repo_path(self, pair: RepoPair) -> Path:
        slug = f'{pair.gh_owner}__{pair.gh_repo}__{pair.ado_repository_id}'.replace('/', '_')
        return self.settings.mirror_root_path / f'{slug}.git'

    def ensure_repo(self, pair: RepoPair) -> Path:
        path = self.repo_path(pair)
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            self._run(['git', 'init', '--bare', str(path)])
        return path

    def _gh_git_url(self, pair: RepoPair, installation_token: str) -> str:
        base = self.settings.github_git_base_url.rstrip('/')
        return f'{base}/{pair.gh_owner}/{pair.gh_repo}.git'.replace(
            'https://', f'https://x-access-token:{quote(installation_token, safe="")}@'
        )

    def _ado_git_url(self, pair: RepoPair) -> str:
        base = self.settings.azdo_api_base_url.rstrip('/')
        organization = quote(pair.ado_organization, safe='')
        project = quote(pair.ado_project, safe='')
        repo_name = quote(pair.ado_repository_name, safe='')
        return f'{base}/{organization}/{project}/_git/{repo_name}'

    def _ado_git_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if self.settings.azdo_bearer_token:
            env['GIT_CONFIG_COUNT'] = '1'
            env['GIT_CONFIG_KEY_0'] = 'http.extraheader'
            env['GIT_CONFIG_VALUE_0'] = f'AUTHORIZATION: bearer {self.settings.azdo_bearer_token}'
            return env
        if self.settings.azdo_pat:
            token = base64.b64encode(f':{self.settings.azdo_pat}'.encode()).decode('ascii')
            env['GIT_CONFIG_COUNT'] = '1'
            env['GIT_CONFIG_KEY_0'] = 'http.extraheader'
            env['GIT_CONFIG_VALUE_0'] = f'AUTHORIZATION: Basic {token}'
            return env
        raise RuntimeError('Azure DevOps Git auth not configured')

    def _run(
        self,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        logger.debug('Running git command: %s', ' '.join(shlex.quote(part) for part in cmd))
        merged_env = None
        if env:
            merged_env = {**os.environ, **env}
        result = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, env=merged_env, text=True, capture_output=True
        )
        if check and result.returncode != 0:
            raise RuntimeError(
                f'Command failed ({result.returncode}): {cmd}\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}'
            )
        return result

    def fetch_all(self, pair: RepoPair, gh_installation_token: str) -> None:
        repo_path = self.ensure_repo(pair)
        gh_url = self._gh_git_url(pair, gh_installation_token)
        ado_url = self._ado_git_url(pair)

        self._run(
            [
                'git',
                '--git-dir',
                str(repo_path),
                'fetch',
                '--prune',
                gh_url,
                '+refs/heads/*:refs/remotes/gh/heads/*',
                '+refs/tags/*:refs/remotes/gh/tags/*',
            ]
        )
        self._run(
            [
                'git',
                '--git-dir',
                str(repo_path),
                'fetch',
                '--prune',
                ado_url,
                '+refs/heads/*:refs/remotes/ado/heads/*',
                '+refs/tags/*:refs/remotes/ado/tags/*',
            ],
            env=self._ado_git_env(),
        )

    def tracking_ref(self, remote_name: str, ref_name: str) -> str:
        ref_name = normalize_ref(ref_name)
        if is_branch_ref(ref_name):
            return f'refs/remotes/{remote_name}/heads/{short_ref(ref_name)}'
        if is_tag_ref(ref_name):
            return f'refs/remotes/{remote_name}/tags/{short_ref(ref_name)}'
        raise ValueError(f'Unsupported ref type: {ref_name}')

    def get_sha(self, pair: RepoPair, remote_name: str, ref_name: str) -> str | None:
        repo_path = self.ensure_repo(pair)
        tracking_ref = self.tracking_ref(remote_name, ref_name)
        result = self._run(
            ['git', '--git-dir', str(repo_path), 'rev-parse', '--verify', tracking_ref],
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    def list_tracking_refs(
        self, pair: RepoPair, remote_name: str, kind: str = 'heads'
    ) -> dict[str, str]:
        repo_path = self.ensure_repo(pair)
        prefix = f'refs/remotes/{remote_name}/{kind}'
        result = self._run(
            [
                'git',
                '--git-dir',
                str(repo_path),
                'for-each-ref',
                '--format=%(refname) %(objectname)',
                prefix,
            ],
            check=False,
        )
        refs: dict[str, str] = {}
        for line in (result.stdout or '').splitlines():
            refname, sha = line.strip().split(maxsplit=1)
            if kind == 'heads':
                short = refname[len(f'refs/remotes/{remote_name}/heads/') :]
                refs[f'refs/heads/{short}'] = sha
            elif kind == 'tags':
                short = refname[len(f'refs/remotes/{remote_name}/tags/') :]
                refs[f'refs/tags/{short}'] = sha
        return refs

    def list_all_refs(self, pair: RepoPair, remote_name: str) -> dict[str, str]:
        refs = self.list_tracking_refs(pair, remote_name, 'heads')
        refs.update(self.list_tracking_refs(pair, remote_name, 'tags'))
        return refs

    def is_ancestor(self, pair: RepoPair, older_sha: str, newer_sha: str) -> bool:
        repo_path = self.ensure_repo(pair)
        result = self._run(
            [
                'git',
                '--git-dir',
                str(repo_path),
                'merge-base',
                '--is-ancestor',
                older_sha,
                newer_sha,
            ],
            check=False,
        )
        return result.returncode == 0

    def push_ref(
        self,
        pair: RepoPair,
        source_remote: str,
        destination: str,
        ref_name: str,
        *,
        installation_token: str | None = None,
        force: bool = False,
    ) -> None:
        repo_path = self.ensure_repo(pair)
        local_ref = self.tracking_ref(source_remote, ref_name)
        if destination == 'gh':
            if not installation_token:
                raise RuntimeError('GitHub installation token is required for gh push')
            url = self._gh_git_url(pair, installation_token)
            cmd = ['git', '--git-dir', str(repo_path), 'push']
            if force:
                cmd.append('--force')
            cmd.extend([url, f'{local_ref}:{normalize_ref(ref_name)}'])
            self._run(cmd)
            return
        if destination == 'ado':
            url = self._ado_git_url(pair)
            cmd = ['git', '--git-dir', str(repo_path), 'push']
            if force:
                cmd.append('--force')
            cmd.extend([url, f'{local_ref}:{normalize_ref(ref_name)}'])
            self._run(cmd, env=self._ado_git_env())
            return
        raise ValueError(f'Unknown destination {destination}')

    def delete_ref(
        self,
        pair: RepoPair,
        destination: str,
        ref_name: str,
        *,
        installation_token: str | None = None,
    ) -> None:
        # Azure DevOps is the authoritative system; this service never deletes refs on it.
        # Delete propagation is one-way (ADO -> GitHub only). Any caller asking for an ADO
        # delete is a bug -- raise instead of silently performing it.
        if destination == 'ado':
            raise RuntimeError(
                'Refusing to delete ref on Azure DevOps: ADO is authoritative and never receives delete operations'
            )
        if destination != 'gh':
            raise ValueError(f'Unknown destination {destination}')
        if not installation_token:
            raise RuntimeError('GitHub installation token is required for gh delete')
        repo_path = self.ensure_repo(pair)
        ref_name = normalize_ref(ref_name)
        url = self._gh_git_url(pair, installation_token)
        self._run(['git', '--git-dir', str(repo_path), 'push', url, f':{ref_name}'])

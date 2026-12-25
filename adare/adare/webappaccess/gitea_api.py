"""
Gitea REST API v1 client for creating branches, uploading files, and creating pull requests.
"""

import base64
import logging
from typing import Any

import requests

import adare.config.server as config_server

log = logging.getLogger(__name__)

# The most entries Gitea returns per page by default; a server may be set to return fewer.
PAGE_SIZE = 50


class GiteaApiClient:
    """Client for Gitea REST API v1 using user's OAuth token."""

    def __init__(self, gitea_base_url: str, token: str):
        self.api_url = f"{gitea_base_url}api/v1/"
        self.session = requests.Session()
        self.session.headers['Authorization'] = f'token {token}'

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        return self.session.request(method, url, timeout=config_server.TRANSFER_TIMEOUT, **kwargs)

    def get_repo(self, owner: str, repo: str) -> dict:
        url = f'{self.api_url}repos/{owner}/{repo}'
        response = self._request('GET', url)
        response.raise_for_status()
        return response.json()

    def check_branch_exists(self, owner: str, repo: str, branch: str) -> bool:
        url = f'{self.api_url}repos/{owner}/{repo}/branches/{branch}'
        response = self._request('GET', url)
        return response.status_code == 200

    def create_branch(self, owner: str, repo: str, branch_name: str, from_branch: str = 'main') -> bool:
        url = f'{self.api_url}repos/{owner}/{repo}/branches'
        data = {
            'new_branch_name': branch_name,
            'old_branch_name': from_branch,
        }
        response = self._request('POST', url, json=data)
        if response.status_code == 201:
            log.info(f'Created branch {branch_name} from {from_branch}')
            return True
        log.error(f'Failed to create branch {branch_name}: {response.status_code} {response.text}')
        return False

    def create_or_update_file(
        self, owner: str, repo: str, filepath: str, content_bytes: bytes, branch: str, message: str
    ) -> bool:
        url = f'{self.api_url}repos/{owner}/{repo}/contents/{filepath}'
        content_b64 = base64.b64encode(content_bytes).decode('ascii')

        # Gitea's PUT /contents is update-only (sha required); POST creates.
        # Probe the target branch to decide which to use.
        probe = self._request('GET', url, params={'ref': branch})
        data = {'message': message, 'content': content_b64, 'branch': branch}
        if probe.status_code == 200:
            data['sha'] = probe.json()['sha']
            response = self._request('PUT', url, json=data)
        else:
            if probe.status_code != 404:
                log.warning(f'Unexpected status probing {filepath} on {branch}: {probe.status_code} {probe.text}')
            response = self._request('POST', url, json=data)

        if response.status_code in (200, 201):
            log.info(f'Uploaded {filepath} to {branch}')
            return True
        log.error(f'Failed to upload {filepath}: {response.status_code} {response.text}')
        return False

    def delete_file(self, owner: str, repo: str, filepath: str, branch: str, sha: str, message: str) -> bool:
        url = f'{self.api_url}repos/{owner}/{repo}/contents/{filepath}'
        data = {
            'message': message,
            'sha': sha,
            'branch': branch,
        }
        response = self._request('DELETE', url, json=data)
        if response.status_code in (200, 204):
            log.info(f'Deleted {filepath} from {branch}')
            return True
        log.error(f'Failed to delete {filepath}: {response.status_code} {response.text}')
        return False

    def find_open_pull_request(self, owner: str, repo: str, title: str = None, head_prefix: str = None) -> dict | None:
        """Return the first open PR matching by exact title or head-branch prefix.

        The submit branch carries a timestamp suffix, so we match on the stable
        title (``[<entity> create] <name>``) or the ``submit/<entity>/<name>-``
        head prefix rather than an exact branch name. Returns ``None`` if none match.
        """
        url = f'{self.api_url}repos/{owner}/{repo}/pulls'
        previous: list[dict] = []
        page = 1
        while True:
            response = self._request('GET', url, params={'state': 'open', 'limit': PAGE_SIZE, 'page': page})
            response.raise_for_status()
            pulls = response.json()
            # An empty page is the end; the same page again is a server that ignores `page`.
            if not pulls or pulls == previous:
                return None
            for pr in pulls:
                if title is not None and pr.get('title') == title:
                    return pr
                head_ref = (pr.get('head') or {}).get('ref', '')
                if head_prefix is not None and head_ref.startswith(head_prefix):
                    return pr
            previous = pulls
            page += 1

    def create_pull_request(
        self, owner: str, repo: str, title: str, head: str, base: str = 'main', body: str = ''
    ) -> dict:
        url = f'{self.api_url}repos/{owner}/{repo}/pulls'
        data = {
            'title': title,
            'head': head,
            'base': base,
            'body': body,
        }
        response = self._request('POST', url, json=data)
        response.raise_for_status()
        pr = response.json()
        log.info(f'Created PR #{pr["number"]}: {title}')
        return pr

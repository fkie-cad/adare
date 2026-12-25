"""
Submit Service - Business logic for submitting experiments, testfunctions, and environments
to the shared Gitea repository via pull requests.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from adare.core.dto.web import SubmitRequest, SubmitResult
from adare.core.result import Result

if TYPE_CHECKING:
    import requests

    from adare.webappaccess.gitea_api import GiteaApiClient

log = logging.getLogger(__name__)

_LOGIN_HINT = 'Run "adare web login" first'


def _gitea_client() -> GiteaApiClient:
    """A client for the shared repository with the logged-in user's token."""
    import adare.config.server as config_server
    from adare.webappaccess.exceptions import NotLoggedInError
    from adare.webappaccess.gitea_api import GiteaApiClient
    from adare.webappaccess.login import WebappLogin

    user_session = WebappLogin().get_user_session()
    if not user_session:
        raise NotLoggedInError(log, message='You must be logged in to submit content')
    return GiteaApiClient(config_server.GITEA_URL, user_session['gitea_token'])


def _error_text(response: requests.Response) -> str:
    """The reason the server gives in the body of a refused request, else its status line."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and (body.get('error') or body.get('detail')):
        return str(body.get('error') or body.get('detail'))
    return f'{response.status_code} {response.reason}'


class SubmitService:
    """Service for submitting content to the shared Gitea repo as PRs."""

    def __init__(self, client_factory: Callable[[], GiteaApiClient] = _gitea_client) -> None:
        self._client_factory = client_factory

    def submit_experiment(self, request: SubmitRequest) -> Result[SubmitResult]:
        from adare.webappaccess.experiment_export import ExperimentSubmissionError, export_experiment_for_submission

        try:
            return self._submit(
                'experiment',
                request,
                lambda: export_experiment_for_submission(
                    request.project_path, request.name, check_dependencies=not request.skip_dependency_check
                ),
            )
        except ExperimentSubmissionError as e:
            return Result.fail(
                code="UnresolvableDependency",
                message=str(e),
                solutions=[
                    'Submit and merge the missing testfunction sets / environments first',
                    'Inspect what the server has registered at '
                    'https://adare.click/api/testfunction/ and /api/environment/',
                    'Override the check with: adare web submit experiment <name> --skip-dependency-check',
                ],
            )

    def submit_testfunction(self, request: SubmitRequest) -> Result[SubmitResult]:
        from adare.webappaccess.experiment_export import export_testfunction_for_submission

        return self._submit(
            'testfunction', request, lambda: export_testfunction_for_submission(request.project_path, request.name)
        )

    def submit_environment(self, request: SubmitRequest) -> Result[SubmitResult]:
        from adare.webappaccess.experiment_export import EnvironmentSubmissionError, export_environment_for_submission

        try:
            return self._submit(
                'environment', request, lambda: export_environment_for_submission(request.project_path, request.name)
            )
        except EnvironmentSubmissionError as e:
            return Result.fail(
                code="InvalidEnvironment",
                message=str(e),
                solutions=[
                    'Host the VM disk (or ISO) at an http(s) URL and reference it',
                    'Ensure vm_sha256 (and iso_sha256 for recipes) is a 64-hex digest',
                    'Convert a local env with: adare environment publish-prepare '
                    '<name> --vm-url <url> --vm-format <fmt>',
                ],
            )

    def _submit(
        self, entity_type: str, request: SubmitRequest, export: Callable[[], dict[str, bytes]]
    ) -> Result[SubmitResult]:
        """Export the content and open (or update) its PR. The export's own validation errors propagate."""
        import requests

        from adare.webappaccess.exceptions import NotLoggedInError

        try:
            pr = self._create_pr(entity_type, request.name, export(), action=request.action)
            return Result.ok(
                SubmitResult(
                    pr_url=pr['html_url'],
                    pr_number=pr['number'],
                    message=f"PR #{pr['number']} created for {entity_type} '{request.name}'",
                )
            )
        except FileNotFoundError as e:
            return Result.fail(
                code="FileNotFound", message=str(e), solutions=[f'Verify the {entity_type} exists in your project']
            )
        except NotLoggedInError as e:
            return Result.fail(code="NotLoggedIn", message=str(e), solutions=[_LOGIN_HINT])
        except (RuntimeError, requests.HTTPError, requests.ConnectionError, requests.Timeout) as e:
            log.error(f"Failed to submit {entity_type}: {e}")
            return Result.fail(
                code="SubmitError",
                message=f"Failed to submit {entity_type}: {e}",
                solutions=['Check your internet connection', 'Verify you are logged in'],
            )

    def precheck_submission(self, entity_type: str, name: str) -> Result[dict]:
        """Ask the server to classify a *create* submission by name, before any PR.

        Lets the CLI warn/guide up front (already-published -> offer a modify PR;
        open-duplicate -> point at the existing PR) instead of opening a PR the
        server would only reject/auto-close. Uses the Django token (this endpoint
        is ``IsAuthenticated``). Returns the raw ``{code, message, pr_number?}``.
        """
        import requests

        import adare.config.server as config_server
        from adare.webappaccess.exceptions import NotLoggedInError
        from adare.webappaccess.login import WebappLogin

        try:
            header = WebappLogin().get_django_authenticated_request_header()
            url = f'{config_server.API_URL}submit/precheck/'
            response = requests.post(
                url,
                json={'entity_type': entity_type, 'name': name},
                headers=header,
                timeout=config_server.TIMEOUT_SECONDS,
            )
            if response.status_code == 400:
                reason = _error_text(response)
                log.error(f"The server refused the submission pre-check: {reason}")
                return Result.fail(code="PrecheckRejected", message=f"The server refused the pre-check: {reason}")
            response.raise_for_status()
            return Result.ok(response.json())
        except NotLoggedInError as e:
            return Result.fail(
                code="NotLoggedIn",
                message=str(e),
                solutions=[_LOGIN_HINT],
            )
        except (requests.HTTPError, requests.ConnectionError, requests.Timeout) as e:
            log.error(f"Submission pre-check failed: {e}")
            return Result.fail(
                code="PrecheckError",
                message=f"Could not pre-check the submission: {e}",
                solutions=['Check your internet connection', 'Verify you are logged in'],
            )

    def _create_pr(self, entity_type: str, name: str, files: dict[str, bytes], action: str = 'create') -> dict:
        """Create a branch, upload files, and open a ``action`` PR in the shared repo."""
        import adare.config.server as config_server

        client = self._client_factory()

        owner = config_server.GITEA_EXPERIMENTS_REPO_OWNER
        repo = config_server.GITEA_EXPERIMENTS_REPO

        title = f'[{entity_type} {action}] {name}'
        head_prefix = f'submit/{entity_type}/{name}-'

        # Reuse an already-open PR for this entity+action instead of opening a
        # duplicate. Re-uploading then pushes to the same branch/PR, so the server
        # sees the same gitea_pr_number and idempotently upserts its draft (no name
        # clash). Match on the exact title; for create also match the head-branch
        # prefix (branch names carry no action, so prefix-matching only a create
        # avoids mistaking a create branch for a modify).
        existing_pr = client.find_open_pull_request(
            owner,
            repo,
            title=title,
            head_prefix=head_prefix if action == 'create' else None,
        )
        if existing_pr:
            branch_name = existing_pr['head']['ref']
            log.info(f'Reusing open PR #{existing_pr["number"]} on branch {branch_name}')
        else:
            timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
            branch_name = f'submit/{entity_type}/{name}-{timestamp}'
            if not client.create_branch(owner, repo, branch_name):
                raise RuntimeError(f'Failed to create branch {branch_name}')

        for filepath, content in files.items():
            success = client.create_or_update_file(
                owner, repo, filepath, content, branch_name, message=f'[{entity_type} {action}] Add {filepath}'
            )
            if not success:
                raise RuntimeError(f'Failed to upload {filepath}')

        if existing_pr:
            return existing_pr

        return client.create_pull_request(
            owner,
            repo,
            title=title,
            head=branch_name,
            body=f'Automated submission ({action}) of {entity_type} `{name}` via ADARE CLI.',
        )

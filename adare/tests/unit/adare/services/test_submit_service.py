"""Submitting content as a pull request, against a fake Gitea client."""

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from adare.core.dto.web import SubmitRequest
from adare.services.submit_service import SubmitService
from adare.webappaccess.exceptions import NotLoggedInError
from adare.webappaccess.experiment_export import EnvironmentSubmissionError, ExperimentSubmissionError

pytestmark = pytest.mark.unit

ENTITIES = ['experiment', 'testfunction', 'environment']
EXPORT = 'adare.webappaccess.experiment_export.export_{}_for_submission'


class FakeGitea:
    def __init__(self, open_pull=None, branch_ok=True, upload_ok=True, error=None):
        self.open_pull, self.branch_ok, self.upload_ok, self.error = open_pull, branch_ok, upload_ok, error
        self.branches, self.uploads, self.pulls, self.lookups = [], [], [], []

    def find_open_pull_request(self, owner, repo, title=None, head_prefix=None):
        if self.error:
            raise self.error
        self.lookups.append((title, head_prefix))
        return self.open_pull

    def create_branch(self, owner, repo, branch_name):
        self.branches.append(branch_name)
        return self.branch_ok

    def create_or_update_file(self, owner, repo, filepath, content, branch, message):
        self.uploads.append((filepath, content, branch))
        return self.upload_ok

    def create_pull_request(self, owner, repo, title, head, body):
        self.pulls.append((title, head))
        return {'html_url': 'https://gitea.example.org/pr/7', 'number': 7}


@pytest.fixture(params=ENTITIES)
def entity(request):
    with patch(EXPORT.format(request.param), return_value={'x/a.yml': b'a', 'x/b.yml': b'b'}):
        yield request.param


def _submit(entity, client, action='create'):
    request = SubmitRequest(project_path=Path('/p'), name='x', action=action)
    with (
        patch('adare.webappaccess.gitea_api.GiteaApiClient', return_value=client),
        patch('adare.webappaccess.login.WebappLogin') as login,
    ):
        login.return_value.get_user_session.return_value = {'gitea_token': 'secret'}
        return getattr(SubmitService(), f'submit_{entity}')(request)


def test_a_new_submission_opens_a_pull_request(entity):
    client = FakeGitea()

    result = _submit(entity, client)

    assert result.success is True
    assert (result.data.pr_number, result.data.pr_url) == (7, 'https://gitea.example.org/pr/7')
    assert result.data.message == f"PR #7 created for {entity} 'x'"
    (branch,) = client.branches
    assert branch.startswith(f'submit/{entity}/x-')
    assert client.uploads == [('x/a.yml', b'a', branch), ('x/b.yml', b'b', branch)]
    assert client.pulls == [(f'[{entity} create] x', branch)]
    assert client.lookups == [(f'[{entity} create] x', f'submit/{entity}/x-')]


def test_an_open_pull_request_is_updated_instead_of_duplicated(entity):
    client = FakeGitea(open_pull={'html_url': 'u', 'number': 3, 'head': {'ref': 'submit/old'}})

    result = _submit(entity, client, action='modify')

    assert result.data.pr_number == 3
    assert client.branches == client.pulls == []
    assert {branch for _, _, branch in client.uploads} == {'submit/old'}
    assert client.lookups == [(f'[{entity} modify] x', None)]


@pytest.mark.parametrize('broken', [{'branch_ok': False}, {'upload_ok': False}], ids=['branch', 'upload'])
def test_a_refused_request_fails_the_submission(entity, broken):
    result = _submit(entity, FakeGitea(**broken))

    assert result.success is False
    assert result.error.code == 'SubmitError'


@pytest.mark.parametrize(
    'error', [requests.ConnectionError('down'), requests.HTTPError('500'), requests.ReadTimeout('slow')], ids=repr
)
def test_a_network_error_fails_the_submission(entity, error):
    result = _submit(entity, FakeGitea(error=error))

    assert result.success is False
    assert result.error.code == 'SubmitError'
    assert result.error.message == f'Failed to submit {entity}: {error}'


@pytest.mark.parametrize(
    ('entity', 'error', 'code'),
    [
        *((entity, FileNotFoundError('gone'), 'FileNotFound') for entity in ENTITIES),
        *((entity, NotLoggedInError(logging.getLogger(), 'log in'), 'NotLoggedIn') for entity in ENTITIES),
        ('experiment', ExperimentSubmissionError('no testfunction'), 'UnresolvableDependency'),
        ('environment', EnvironmentSubmissionError('local disk'), 'InvalidEnvironment'),
    ],
)
def test_export_errors_have_their_own_code_and_hints(entity, error, code):
    client = FakeGitea()
    with patch(EXPORT.format(entity), side_effect=error):
        result = _submit(entity, client)

    assert result.success is False
    assert result.error.code == code
    assert result.error.message == str(error)
    assert result.error.solutions
    assert client.branches == []


def test_the_client_can_be_injected():
    client = FakeGitea()
    with patch(EXPORT.format('experiment'), return_value={'a': b'a'}):
        result = SubmitService(client_factory=lambda: client).submit_experiment(SubmitRequest(Path('/p'), 'x'))

    assert result.data.pr_number == 7


def test_submitting_needs_a_login():
    with (
        patch(EXPORT.format('experiment'), return_value={'a': b'a'}),
        patch('adare.webappaccess.login.WebappLogin') as login,
    ):
        login.return_value.get_user_session.return_value = None
        result = SubmitService().submit_experiment(SubmitRequest(Path('/p'), 'x'))

    assert result.error.code == 'NotLoggedIn'


@pytest.mark.parametrize(
    ('body', 'reason'),
    [
        ({'error': "unknown entity type 'x'", 'code': 'INVALID'}, "unknown entity type 'x'"),
        ({'detail': 'malformed request'}, 'malformed request'),
        (None, '400 Bad Request'),
    ],
)
def test_the_reason_of_a_refused_precheck_reaches_the_user(monkeypatch, capsys, body, reason):
    from types import SimpleNamespace

    from adare.cli.web import _resolve_submit_action

    response = requests.Response()
    response.status_code, response.reason = 400, 'Bad Request'
    response._content = json.dumps(body).encode() if body else b'<html>no json</html>'
    monkeypatch.setattr(requests, 'post', lambda *args, **kwargs: response)
    monkeypatch.setattr(
        'adare.webappaccess.login.WebappLogin',
        lambda: SimpleNamespace(get_django_authenticated_request_header=dict),
    )
    result = SubmitService().precheck_submission('x', 'name')
    assert not result.success and reason in result.error.message

    api = SimpleNamespace(web=SubmitService())
    assert _resolve_submit_action(api, 'x', 'name') == 'create'  # the server still checks the submission itself
    assert reason in capsys.readouterr().out

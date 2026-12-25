"""The Gitea client against a fake HTTP session: timeouts, paging, create vs. update."""

import pytest
import requests

from adare.webappaccess.gitea_api import GiteaApiClient

pytestmark = pytest.mark.unit

BASE = 'https://gitea.example.org/'
REPO = f'{BASE}api/v1/repos/owner/repo'


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body
        self.text = str(body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f'{self.status_code}')


class FakeSession(requests.Session):
    """Answers from ``routes`` ({(method, url): response or callable(kwargs)}) and records every call."""

    def __init__(self, routes):
        super().__init__()
        self.routes = routes
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method.upper(), url, kwargs))
        answer = self.routes[method.upper(), url]
        return answer(kwargs) if callable(answer) else answer


def _client(routes):
    client = GiteaApiClient(BASE, 'secret')
    fake = FakeSession(routes)
    fake.headers = client.session.headers
    client.session = fake
    return client


def _pull(number, title='other', ref='some/branch'):
    return {'number': number, 'title': title, 'head': {'ref': ref}}


def _pages(pulls):
    """The pulls endpoint of a server that returns at most 50 entries a page."""

    def answer(kwargs):
        start = (int(kwargs['params'].get('page', 1)) - 1) * 50
        return FakeResponse(body=pulls[start : start + 50])

    return answer


CONTENT = f'{REPO}/contents/a.txt'
ROUTES = {
    ('GET', REPO): FakeResponse(body={'name': 'repo'}),
    ('GET', f'{REPO}/branches/b'): FakeResponse(),
    ('POST', f'{REPO}/branches'): FakeResponse(201),
    ('GET', CONTENT): FakeResponse(404),
    ('POST', CONTENT): FakeResponse(201),
    ('DELETE', CONTENT): FakeResponse(204),
    ('GET', f'{REPO}/pulls'): _pages([]),
    ('POST', f'{REPO}/pulls'): FakeResponse(201, {'number': 7}),
}

CALLS = {
    'get_repo': lambda c: c.get_repo('owner', 'repo'),
    'check_branch_exists': lambda c: c.check_branch_exists('owner', 'repo', 'b'),
    'create_branch': lambda c: c.create_branch('owner', 'repo', 'b'),
    'create_or_update_file': lambda c: c.create_or_update_file('owner', 'repo', 'a.txt', b'x', 'b', 'm'),
    'delete_file': lambda c: c.delete_file('owner', 'repo', 'a.txt', 'b', 'sha', 'm'),
    'find_open_pull_request': lambda c: c.find_open_pull_request('owner', 'repo', title='t'),
    'create_pull_request': lambda c: c.create_pull_request('owner', 'repo', 't', 'b'),
}


@pytest.mark.parametrize('name', CALLS)
def test_every_request_has_a_timeout(name):
    client = _client(ROUTES)

    CALLS[name](client)

    assert client.session.calls
    assert all(kwargs.get('timeout') for _, _, kwargs in client.session.calls)


def test_the_token_is_sent():
    assert _client({}).session.headers['Authorization'] == 'token secret'


def test_an_open_pull_request_is_found_beyond_the_first_page():
    pulls = [_pull(n) for n in range(1, 121)] + [_pull(121, title='[experiment create] x')]
    client = _client({('GET', f'{REPO}/pulls'): _pages(pulls)})

    found = client.find_open_pull_request('owner', 'repo', title='[experiment create] x')

    assert found['number'] == 121
    assert all(kwargs['params']['state'] == 'open' for _, _, kwargs in client.session.calls)


def test_an_open_pull_request_is_found_by_its_branch():
    client = _client({('GET', f'{REPO}/pulls'): _pages([_pull(1), _pull(2, ref='submit/experiment/x-2026')])})

    assert client.find_open_pull_request('owner', 'repo', 'nope', 'submit/experiment/x-')['number'] == 2


def test_no_match_reads_every_page_once():
    client = _client({('GET', f'{REPO}/pulls'): _pages([_pull(n) for n in range(60)])})

    assert client.find_open_pull_request('owner', 'repo', title='nope') is None
    assert len(client.session.calls) == 3  # 50, 10, empty


def test_a_server_that_ignores_paging_is_not_asked_forever():
    client = _client({('GET', f'{REPO}/pulls'): FakeResponse(body=[_pull(1)])})

    assert client.find_open_pull_request('owner', 'repo', title='nope') is None
    assert len(client.session.calls) <= 3


@pytest.mark.parametrize(
    ('probe', 'method', 'sha'),
    [(FakeResponse(200, {'sha': 'abc'}), 'PUT', 'abc'), (FakeResponse(404), 'POST', None)],
    ids=['update', 'create'],
)
def test_a_file_is_updated_or_created(probe, method, sha):
    client = _client({('GET', CONTENT): probe, (method, CONTENT): FakeResponse(201)})

    assert client.create_or_update_file('owner', 'repo', 'a.txt', b'x', 'b', 'm') is True
    assert client.session.calls[-1][2]['json'].get('sha') == sha


def test_a_failed_upload_returns_false():
    client = _client({('GET', CONTENT): FakeResponse(404), ('POST', CONTENT): FakeResponse(422)})

    assert client.create_or_update_file('owner', 'repo', 'a.txt', b'x', 'b', 'm') is False

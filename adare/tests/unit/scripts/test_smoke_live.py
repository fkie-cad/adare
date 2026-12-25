"""scripts/smoke_live.py: run-summary verdicts and stale smoke-project cleanup (no VM)."""

import os
import time

import pytest

from .conftest import load_script

pytestmark = pytest.mark.unit

smoke = load_script('smoke_live')


def _result(*statuses: str) -> dict:
    return {
        'results': [
            {'experiment': 'test_loop_simple', 'environment': 'env', 'status': s, 'error_message': None}
            for s in statuses
        ]
    }


@pytest.mark.parametrize('statuses', [('SUCCESS',), ('SUCCESS', 'WARNING')])
def test_passing_runs(statuses):
    assert smoke.result_failures(_result(*statuses)) == []


@pytest.mark.parametrize('status', ['FAILED', 'ERROR', 'INCONCLUSIVE', 'INTERRUPTED'])
def test_any_other_status_fails(status):
    result = _result('SUCCESS', status)
    result['results'][1]['error_message'] = 'see the run log'
    assert smoke.result_failures(result) == [f'test_loop_simple on env: {status} (see the run log)']


def test_empty_summary_fails():
    assert smoke.result_failures({}) == ['the run summary has no results']
    assert smoke.result_failures({'results': []}) == ['the run summary has no results']


def test_clean_stale_removes_only_old_smoke_projects(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(smoke.subprocess, 'call', lambda cmd, **kw: calls.append(cmd) or 1)
    now = time.time()
    old = tmp_path / 'ci-smoke-1-1'
    fresh = tmp_path / 'ci-smoke-2-1'
    other = tmp_path / 'my-project'
    for path in (old, fresh, other):
        path.mkdir()
        os.utime(path, (now - 8 * 86400, now - 8 * 86400) if path != fresh else (now, now))

    assert smoke.clean_stale('adare', tmp_path, 7, now) == [old]
    assert not old.exists()
    assert fresh.exists()
    assert other.exists()
    assert calls == [['adare', 'project', 'remove', 'ci-smoke-1-1']]


def test_default_run_id_uses_the_github_run(monkeypatch):
    monkeypatch.setenv('GITHUB_RUN_ID', '123')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '2')
    assert smoke.default_run_id() == '123-2'


def _fake_batch(monkeypatch, status='SUCCESS', code=0, linked=True):
    """`adare experiment batch` that leaves one run with two screenshots and a summary."""
    calls = []

    def call(cmd, **_):
        calls.append(cmd)
        project = smoke.Path(cmd[cmd.index('-p') + 1])
        frames = project / 'run/live_stop/2026/reporting/screenshots'
        frames.mkdir(parents=True)
        (frames / '000.png').write_bytes(b'frame')
        if linked:
            (frames / '001.png').hardlink_to(frames / '000.png')
        else:
            (frames / '001.png').write_bytes(b'frame')
        batch = project / '.adare/batches/2026'
        batch.mkdir(parents=True)
        summary = _result(status) | {'summary': {'most_at_once': 2}}
        (batch / 'summary.json').write_text(smoke.json.dumps(summary))
        return code

    monkeypatch.setattr(smoke.subprocess, 'call', call)
    return calls


def test_desktop_checks_copy_the_experiments_and_run_them_as_a_batch(tmp_path, monkeypatch):
    calls = _fake_batch(monkeypatch)

    smoke.desktop_checks('adare', 'env', tmp_path, 3)

    [cmd] = calls
    assert cmd[:5] == ['adare', 'experiment', 'batch', 'live_features', 'live_stop']
    assert cmd[cmd.index('--repeat') + 1] == '3'
    assert (tmp_path / 'experiments/live_features/playbook.yml').is_file()


@pytest.mark.parametrize(
    ('options', 'reason'),
    [({'status': 'FAILED', 'code': 1}, 'FAILED'), ({'code': 1}, 'exited 1'), ({'linked': False}, 'share a file')],
)
def test_desktop_checks_report_what_went_wrong(tmp_path, monkeypatch, options, reason):
    _fake_batch(monkeypatch, **options)

    with pytest.raises(smoke.SmokeError, match=reason):
        smoke.desktop_checks('adare', 'env', tmp_path, 1)

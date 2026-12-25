"""Precedence of the options of a run, and the numbers of its closing summary."""

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from adare.backend.experiment.playbook_controller import PlaybookExecutionResult
from adare.backend.experiment.run_options import apply_run_options
from adare.backend.experiment.run_tally import ExperimentTally, summary_arguments
from adare.backend.experiment.runctx import ExperimentConfig

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def no_backend_from_the_shell(monkeypatch):
    monkeypatch.delenv('ADARE_BACKEND', raising=False)


def configured(options=None, **kwargs) -> ExperimentConfig:
    config = ExperimentConfig(project_path=Path('/p'), environment_name='e')
    apply_run_options(config, options or {}, **kwargs)
    return config


@pytest.mark.parametrize(
    ('requested', 'recorded', 'platform', 'expected'),
    [
        (2048, 6000, 'windows', 2048),
        (None, 6000, 'windows', 6000),
        (None, None, 'windows', 8192),
        (None, None, 'Windows 11', 8192),
        (None, None, 'linux', 4096),
        # Without an environment file the platform is unknown: the default of the config stays
        (2048, 6000, None, 2048),
        (None, 6000, None, 6000),
        (None, None, None, 4096),
    ],
)
def test_memory(requested, recorded, platform, expected):
    settings = SimpleNamespace(vm_memory=recorded)
    assert configured({'vm_memory': requested}, settings=settings, guest_platform=platform).vm_memory == expected


def test_memory_without_a_readable_playbook():
    assert configured(settings=None, guest_platform='windows').vm_memory == 8192


OPTIONS = {
    'vm_cpus': 2,
    'gui_mode_override': 'host',
    'test_mode_override': 'guest',
    'enable_diff': True,
    'diff_mode': 'guest',
    'export_disk_image': True,
    'capture_pcap': True,
    'filter_pcap': True,
    'export_memory_dump': True,
}


@pytest.mark.parametrize(('field', 'value'), OPTIONS.items())
def test_an_option_sets_its_field_and_no_other(field, value):
    assert configured({field: value}) == replace(configured(), **{field: value})


def test_none_means_not_given():
    assert configured(dict.fromkeys(OPTIONS)) == configured()


@pytest.mark.parametrize('field', ['enable_diff', 'export_disk_image', 'capture_pcap', 'filter_pcap'])
def test_false_overrides_the_playbook(field):
    """None defers to the playbook later on, so False must arrive as False."""
    assert getattr(configured(), field) is None
    assert getattr(configured({field: False}), field) is False


@pytest.mark.parametrize(
    ('option', 'shell', 'playbook', 'expected'),
    [
        ('agent', 'hostside', 'hostside', 'agent'),
        (None, 'hostside', 'agent', 'hostside'),
        (None, None, 'hostside', 'hostside'),
        (None, None, None, 'agent'),
    ],
)
def test_backend(monkeypatch, option, shell, playbook, expected):
    if shell:
        monkeypatch.setenv('ADARE_BACKEND', shell)
    assert configured({'backend': option}, settings=SimpleNamespace(backend=playbook)).backend == expected


NESTED = ExperimentTally(
    total_actions=40, successful_actions=40, total_tests=10, successful_tests=9, failed_tests=0, inconclusive_tests=1
)
TOP_LEVEL = PlaybookExecutionResult(
    success=True,
    total_actions=3,
    successful_actions=2,
    failed_actions=1,
    execution_time=1.0,
    action_results=[],
    total_tests=2,
    successful_tests=1,
    failed_tests=1,
)


def test_the_summary_uses_the_recorded_events():
    summary = summary_arguments(NESTED, TOP_LEVEL)
    assert summary == {
        'success': True,
        'breakdown': NESTED,
        'total_actions': 40,
        'successful_actions': 40,
        'failed_actions': 0,
        'total_tests': 10,
        'successful_tests': 9,
        'failed_tests': 0,
    }


@pytest.mark.parametrize(
    ('tally', 'playbook_passed'),
    [
        (NESTED, False),
        (replace(NESTED, failed_tests=1), True),
        (replace(NESTED, incomplete_actions=1), True),
        (NESTED, None),
    ],
)
def test_success_needs_the_playbook_and_every_event(tally, playbook_passed):
    result = None if playbook_passed is None else SimpleNamespace(success=playbook_passed)
    assert summary_arguments(tally, result)['success'] is False


@pytest.mark.parametrize('tally', [None, ExperimentTally()])
def test_the_summary_without_events_uses_the_playbook_result(tally):
    assert summary_arguments(tally, TOP_LEVEL) == {
        'success': True,
        'total_actions': 3,
        'successful_actions': 2,
        'failed_actions': 1,
        'total_tests': 2,
        'successful_tests': 1,
        'failed_tests': 1,
    }


def test_the_summary_of_a_run_that_never_got_to_the_playbook():
    summary = summary_arguments(None, None)
    assert summary.pop('success') is False
    assert set(summary.values()) == {0}
    assert len(summary) == 6

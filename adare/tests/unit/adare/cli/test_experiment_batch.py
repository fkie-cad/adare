"""`adare experiment batch`: what is checked before the first run starts."""

from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from adare.backend.experiment import image_agent
from adare.cli import experiment_batch
from adare.run import cli

pytestmark = pytest.mark.unit

NOW = {'adarevm': '1+gaaa'}


def _arguments(**options):
    defaults = dict(production=False, debug_screenshots=False, vm_memory=None, vm_cpus=None, run_option=())
    run = cli.commands['experiment'].commands['run']
    return SimpleNamespace(**(defaults | options), run_command=run)


def test_options_are_passed_on_to_every_run():
    arguments = _arguments(production=True, vm_memory=8192, run_option=('--capture-pcap --gui-mode host',))

    options = experiment_batch._run_options(arguments)

    assert options == ['--production', '--vm-memory', '8192', '--capture-pcap', '--gui-mode', 'host']


def test_a_wrong_run_option_is_reported_before_any_run():
    with pytest.raises(click.NoSuchOption):
        experiment_batch._run_options(_arguments(run_option=('--nonsense',)))


@pytest.mark.parametrize('value', ['0', '-1', 'many'])
def test_parallel_must_be_auto_or_a_positive_number(value):
    result = CliRunner().invoke(cli, ['experiment', 'batch', 'x', '--parallel', value])

    assert result.exit_code == 2
    assert 'must be "auto" or a number above 0' in result.output


def test_an_outdated_image_stops_the_batch(monkeypatch):
    monkeypatch.setattr(image_agent, 'outdated_environments', lambda names, versions: ['env'])

    with pytest.raises(experiment_batch.OutdatedImageAgentError, match='env does not contain the current guest agent'):
        experiment_batch._check_image_agents(['env'], NOW, allowed=False)

    experiment_batch._check_image_agents(['env'], NOW, allowed=True)  # only warns


def test_current_or_unknown_images_start(monkeypatch):
    monkeypatch.setattr(image_agent, 'outdated_environments', lambda names, versions: [])

    experiment_batch._check_image_agents(['env'], NOW, allowed=False)


@pytest.mark.parametrize(
    ('keep', 'runs', 'expected'),
    [(10, 40, {'ADARE_TEST_RUNS_KEEP': '40'}), (10, 6, {}), (-1, 40, {})],
    ids=['too few would be kept', 'enough', 'retention off'],
)
def test_a_batch_does_not_delete_its_own_test_runs(monkeypatch, keep, runs, expected):
    monkeypatch.setenv('ADARE_TEST_RUNS_KEEP', str(keep))

    assert experiment_batch._kept_test_runs(runs) == expected

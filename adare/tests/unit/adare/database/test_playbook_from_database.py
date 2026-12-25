"""A run gets its playbook from the project database: it must be the playbook of the file, whole."""

from unittest.mock import patch

import pytest

from adare.database.api.experiment import ExperimentApi
from adare.database.api.playbook import PlaybookApi
from adare.database.models.project_models import Experiment, Playbook
from adare.database.reference_manager import reference_manager
from adare.types.playbook import parse_playbook

pytestmark = pytest.mark.unit

PLAYBOOK = """\
settings:
  enable_filesystem_diff: true
  capture_pcap: true
  vm_memory: 6144
  gui_execution_mode: host
  auto_pull_on_test_failure: false
variables:
  greeting: hello
actions:
  - command:
      command: "false"
      allow_failure: true
      capture:
        variable: answer
        source: all
  - click:
      target: {text: OK, text_match: {type: fuzzy, threshold: 0.8}}
  - keyboard: {key: enter, verify: {exists: {text: Saved}}, verify_timeout: 2.0}
  - scroll: {direction: down, amount: 2, effect: none}
  - goto:
      target: {text: Next}
      verify: {not_exists: {text: Busy}}
  - block:
      actions:
        - idle: {duration: 1}
  - wait_until:
      condition: {exists: {text: Ready}}
      skip: {pixel_change: {above: 0.5}}
  - loop:
      items: [a, b]
      item_var: letter
      actions:
        - keyboard: {text: "{{ letter }}"}
  - stop:
      condition: {variable: answer, contains: enough}
on_failure:
  - screenshot: {name: at_failure}
"""


@pytest.fixture
def stored(tmp_path):
    """The project path, the experiment id and the playbook file of an ingested experiment."""
    with (
        patch('adare.config.database.get_global_database_location', return_value=tmp_path / 'global.db'),
        patch.object(reference_manager, '_global_api', None),
        patch.object(reference_manager, '_cache', {}),
        patch.object(reference_manager, '_cache_timestamps', {}),
    ):
        project = tmp_path / 'project'
        playbook_file = project / 'experiments' / 'demo' / 'playbook.yml'
        playbook_file.parent.mkdir(parents=True)
        playbook_file.write_text(PLAYBOOK, encoding='utf-8')
        with ExperimentApi(project) as api:
            experiment = Experiment(name='demo', sha256='0' * 64, environment_ids=[])
            api._session.add(experiment)
            api._session.flush()
            playbook_api = PlaybookApi(project)
            playbook_api._session = api._session
            playbook_api.populate_playbook_from_file(experiment, playbook_file)
            experiment_id = experiment.id
        yield project, experiment_id, playbook_file


def test_the_loaded_playbook_equals_the_file(stored):
    project, experiment_id, playbook_file = stored
    with PlaybookApi(project) as api:
        loaded = api.load_playbook_from_database(experiment_id)

    expected = parse_playbook(playbook_file)
    assert loaded.actions == expected.actions
    assert loaded.settings == expected.settings
    assert loaded.on_failure == expected.on_failure
    assert loaded.variables.variables['greeting'].value == 'hello'
    command = loaded.actions[0]
    assert command.allow_failure and command.capture.variable == 'answer'


def test_a_playbook_without_its_text_is_refused_so_that_the_run_reads_the_file(stored):
    project, experiment_id, _ = stored
    with PlaybookApi(project) as api:
        api._session.query(Playbook).filter_by(experiment_id=experiment_id).update({'original_yaml_content': None})
        with pytest.raises(ValueError, match='No original YAML content'):
            api.load_playbook_from_database(experiment_id)

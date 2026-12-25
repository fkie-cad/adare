"""Each experiment has its own test rows, and a row that runs refer to never changes.

Experiments of a project that used the same test name and testfunction used to share one
row: the parameters of all of them piled up on it, and the forensic log of one experiment
showed the values of another.
"""

import pytest

from adare.backend.experiment import database as experiment_database
from adare.backend.experiment.commands.load import experiment_load
from adare.backend.experiment.forensic_reporter import generate_forensic_report_for_run
from adare.database.api.event import EventDbApi
from adare.database.api.experiment import ExperimentApi
from adare.database.api.run_results import load_result_statuses
from adare.database.models.project_models import AbstractTest, Experiment, ExperimentRun, TestParameterEntry
from adarelib.constants import StatusEnum

from .test_experiment_reload import project_fixture  # noqa: F401 - the fixture `project`, with one global testfunction

pytestmark = pytest.mark.unit

TEST = '  - name: {name}\n    function: file_exists\n    parameter:\n      dst: {dst}\n'


def load(root, name, *destinations, command='x', test='check', force=False):
    """Write the playbook of an experiment, with a test per destination, and load it."""
    directory = root / 'experiments' / name
    directory.mkdir(exist_ok=True)
    playbook = directory / 'playbook.yml'
    playbook.unlink(missing_ok=True)
    playbook.write_text(
        f'actions:\n  - command:\n      command: "{command}"\ntests:\n'
        + ''.join(TEST.format(name=test, dst=dst) for dst in destinations),
        encoding='utf-8',
    )
    metadata = directory / 'metadata.yml'
    if not metadata.exists():
        metadata.write_text('description: x\ntags: [t]\n', encoding='utf-8')
    experiment_load(root, name, force=force, silent=True)


def tests_of(root, name) -> dict[str, list[str]]:
    """Row id -> values of its parameters, for the tests the experiment declares now."""
    with ExperimentApi(root) as api:
        experiment = api._session.query(Experiment).filter_by(name=name).one()
        return {row.id: [entry.value for entry in row.parameters] for row in experiment.abstract_tests}


def rows(root) -> dict[str, tuple]:
    """Every test row of the project with all it says."""
    with ExperimentApi(root) as api:
        return {
            row.id: (
                row.name,
                row.testfunction_id,
                row.testfunction_file_version,
                row.testfunction_sha256,
                [(entry.id, entry.value) for entry in row.parameters],
            )
            for row in api._session.query(AbstractTest)
        }


def add_run(root, name) -> str:
    """A run of the experiment, still marked as running, in which its test passed."""
    with ExperimentApi(root) as api:
        run = api.initialize_experiment_run(fake=True)
        run.experiment = api._session.query(Experiment).filter_by(name=name).one()
        api._session.commit()
        run_id = run.id
    with EventDbApi(project_path=root) as api:
        for event in ({'event_type': 'test_start'}, {'event_type': 'test_complete', 'success': True}):
            api.add_test_event({**event, 'test_name': 'check'}, 'test_0', run_id)
    return run_id


def seen(root, run_id, tmp_path) -> tuple:
    """What a user sees of a run: its forensic log and its verdict, the listing's included."""
    log = tmp_path / 'forensic.yml'
    assert generate_forensic_report_for_run(run_id, log, root)
    lines = [line for line in log.read_text(encoding='utf-8').splitlines() if 'generated' not in line]
    with ExperimentApi(root) as api:
        run = api._session.get(ExperimentRun, run_id)
        return lines, run.result_status, load_result_statuses(api._session, [run])[run_id]


def share_one_row(root, *names):
    """The state an older version left behind: the experiments use one row with all their parameters."""
    with ExperimentApi(root) as api:
        experiments = [api._session.query(Experiment).filter_by(name=name).one() for name in names]
        shared = experiments[0].abstract_tests[0]
        for experiment in experiments[1:]:
            for entry in list(experiment.abstract_tests[0].parameters):
                shared.parameters.append(TestParameterEntry(parameter_id=entry.parameter_id, value=entry.value))
            experiment.abstract_tests = [shared]
        api._session.commit()
        return shared.id


def test_experiments_with_the_same_test_do_not_share_it(project):
    load(project, 'A', '/a')
    load(project, 'B', '/b')
    load(project, 'C', '/a')
    assert [list(tests_of(project, name).values()) for name in 'ABC'] == [[['/a']], [['/b']], [['/a']]]
    assert len({row_id for name in 'ABC' for row_id in tests_of(project, name)}) == 3


def test_the_forensic_log_shows_the_parameters_of_its_own_experiment(project, tmp_path):
    load(project, 'A', '/of-a')
    run_id = add_run(project, 'A')
    before = seen(project, run_id, tmp_path)
    load(project, 'B', '/of-b')
    assert seen(project, run_id, tmp_path) == before
    assert '/of-a' in ''.join(before[0])


def test_a_new_experiment_does_not_inherit_from_a_deleted_one(project):
    load(project, 'A', '/old')
    with ExperimentApi(project) as api:
        api.remove_experiment(api._session.query(Experiment).filter_by(name='A').one())
    load(project, 'A', '/new')
    assert list(tests_of(project, 'A').values()) == [['/new']]


def test_a_reload_that_leaves_the_test_alone_keeps_its_row(project):
    load(project, 'A', '/a')
    before = rows(project)
    for number in range(3):
        load(project, 'A', '/a', command=str(number))
    assert rows(project) == before


def test_changed_parameters_apply_to_new_runs_only(project, tmp_path):
    load(project, 'A', '/old')
    old_run = add_run(project, 'A')
    before, old_rows = seen(project, old_run, tmp_path), rows(project)
    assert before[1:] == (StatusEnum.SUCCESS, StatusEnum.SUCCESS)

    load(project, 'A', '/new')
    new_run = add_run(project, 'A')

    assert list(tests_of(project, 'A').values()) == [['/new']]
    assert seen(project, old_run, tmp_path) == before
    lines, *verdicts = seen(project, new_run, tmp_path)
    assert '/new' in ''.join(lines) and '/old' not in ''.join(lines)
    assert verdicts == [StatusEnum.SUCCESS, StatusEnum.SUCCESS]
    assert rows(project).items() >= old_rows.items()


@pytest.mark.parametrize('new_destination', ['/a', '/changed'])
def test_reloading_an_experiment_with_a_shared_row_separates_it(project, tmp_path, new_destination):
    load(project, 'A', '/a')
    load(project, 'B', '/b')
    shared = share_one_row(project, 'A', 'B')
    runs = [add_run(project, name) for name in 'AB']
    before, old_rows = [seen(project, run, tmp_path) for run in runs], rows(project)

    load(project, 'A', new_destination, command='changed')

    assert list(tests_of(project, 'A').values()) == [[new_destination]]
    assert list(tests_of(project, 'B')) == [shared]
    assert [seen(project, run, tmp_path) for run in runs] == before
    assert rows(project).items() >= old_rows.items()

    # The row has one user left now, but still the parameters of both
    load(project, 'B', '/b', command='changed')
    assert list(tests_of(project, 'B').values()) == [['/b']]
    assert [seen(project, run, tmp_path) for run in runs] == before
    assert rows(project).items() >= old_rows.items()


def test_a_shared_row_with_the_same_parameters_is_separated_too(project):
    load(project, 'A', '/same')
    load(project, 'B', '/same')
    shared = share_one_row(project, 'A', 'B')
    load(project, 'A', '/same', command='changed')
    assert shared not in tests_of(project, 'A')


def test_loading_another_experiment_does_not_touch_a_row_with_piled_up_parameters(project):
    load(project, 'A', '/a')
    with ExperimentApi(project) as api:
        row = api._session.query(Experiment).filter_by(name='A').one().abstract_tests[0]
        row.parameters.append(TestParameterEntry(parameter_id=row.parameters[0].parameter_id, value='/a'))
        api._session.commit()
    before = rows(project)
    load(project, 'A', '/a', command='changed')  # the same value twice says nothing else
    load(project, 'B', '/b')
    assert rows(project).items() >= before.items()
    assert list(tests_of(project, 'A').values()) == [['/a', '/a']]


def test_a_row_from_before_the_version_pins_gets_none(project, tmp_path):
    """Pins added later would make the log of an old run report a drift it never had."""
    load(project, 'A', '/a')
    with ExperimentApi(project) as api:
        row = api._session.query(Experiment).filter_by(name='A').one().abstract_tests[0]
        row.testfunction_file_version = row.testfunction_file_sha256 = row.testfunction_version = None
        api._session.commit()
    run_id = add_run(project, 'A')
    before, old_rows = seen(project, run_id, tmp_path), rows(project)

    load(project, 'A', '/a', command='changed')

    (new_row,) = tests_of(project, 'A')
    assert new_row not in old_rows
    assert rows(project)[new_row][2] is not None
    assert seen(project, run_id, tmp_path) == before
    assert rows(project).items() >= old_rows.items()


def test_a_run_that_missed_a_test_still_does_after_a_reload(project, tmp_path):
    load(project, 'A', '/a')
    with ExperimentApi(project) as api:
        run = api.initialize_experiment_run(fake=True)
        run.experiment = api._session.query(Experiment).filter_by(name='A').one()
        api._session.commit()
        run_id = run.id
    load(project, 'A', '/new')
    assert seen(project, run_id, tmp_path)[1:] == (StatusEnum.TEST_MISSING, StatusEnum.TEST_MISSING)


def test_the_server_id_of_a_test_is_the_one_of_its_own_experiment(project):
    """A run is uploaded against it. With a shared row, the last sync decided for every experiment."""
    for name in 'AB':
        load(project, name, f'/{name}')
    for name in 'AB':
        with ExperimentApi(project) as api:
            experiment_id = api._session.query(Experiment).filter_by(name=name).one().id
        experiment_database.sync_experiment(
            project, experiment_id, f'REMOTE-{name}', {'check': f'TEST-{name}'}, 'https://example.org', True
        )
    with ExperimentApi(project) as api:
        remote = {e.name: [t.remote_ulid for t in e.abstract_tests] for e in api._session.query(Experiment)}
    assert (remote['A'], remote['B']) == (['TEST-A'], ['TEST-B'])

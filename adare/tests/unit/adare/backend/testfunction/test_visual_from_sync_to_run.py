"""A ``visual.*`` test works by its documented name: sync, experiment load, validation, host execution.

Only the screenshot and the CV service are faked; collections, database and loader are real.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from adare.backend.experiment.commands.load import experiment_load
from adare.backend.experiment.commands.validate import experiment_validate
from adare.backend.experiment.execution.test_actions import TestActionsExecutor as ActionsExecutor
from adare.backend.experiment.host_services.cv_service import CVService
from adare.backend.experiment.host_services.screenshot_service import ScreenshotService
from adare.backend.experiment.test_loader import TestLoader
from adare.backend.testfunction.commands import testfunction_sync_all as sync_all
from adare.database.api.base import GlobalDatabaseApi
from adare.database.api.testfunction import TestfunctionDbApi
from adare.database.models.global_models import Project, TestFunction
from adare.database.reference_manager import reference_manager
from adare.exceptions import LoggedException
from adare.types.playbook import ActionTestAction, parse_playbook

pytestmark = pytest.mark.unit

APPDATA = Path(__file__).resolve().parents[5] / 'appdata' / 'testfunctions'

# As in docsrc/source/advanced/testfunction-create.rst: the prefix is part of the name
CUSTOM = '''
from adarelib.testset.api import testfunction
from adarelib.testset.basictest import HostModeCategory


@testfunction(
    name='visual.title_shown',
    description='Check the title',
    category=HostModeCategory.HOST_NATIVE,
    execute_on_host=True,
)
async def title_shown(ctx, text: str = None):
    shot = await ctx.host.screenshot.take(window=None)
    ctx.fail_if(not await ctx.host.cv.find_text(text, shot), f'{text} not on the screen')
'''


@pytest.fixture(name='project')
def project_fixture(tmp_path):
    """A project next to a state dir with the bundled collections and one custom one, all synced."""
    db_file, state = tmp_path / 'global.db', tmp_path / 'state'
    source = tmp_path / 'source'
    (source / 'screen').mkdir(parents=True)
    (source / 'screen' / 'screen.py').write_text(CUSTOM, encoding='utf-8')
    for name in ('standard', 'visual'):
        (source / name).symlink_to(APPDATA / name)
    root = tmp_path / 'project'
    (root / 'run').mkdir(parents=True)
    with (
        patch('adare.config.database.get_global_database_location', return_value=db_file),
        patch('adare.config.database.get_database_location', return_value=db_file),
        patch.object(reference_manager, '_global_api', None),
        patch.object(reference_manager, '_cache', {}),
        patch.object(reference_manager, '_cache_timestamps', {}),
        patch('adare.backend.experiment.commands.load.is_logged_in', return_value=False),
        patch('adare.config.configdirectory.STATE_DIR', state),
        patch('adare.backend.testfunction.manager.STATE_DIR', state),
    ):
        with GlobalDatabaseApi() as db:
            db._session.add(Project(name='project', path=str(root)))
            db._session.commit()
        sync_all(source)
        yield root


def _experiment(project: Path, function: str, **parameter) -> Path:
    folder = project / 'experiments' / 'exp'
    folder.mkdir(parents=True)
    (folder / 'metadata.yml').write_text('description: first\ntags: [alpha]\n', encoding='utf-8')
    parameters = ''.join(f'      {key}: {value}\n' for key, value in parameter.items())
    (folder / 'playbook.yml').write_text(
        f'actions:\n  - test: check\ntests:\n  - name: check\n    function: {function}\n    parameter:\n{parameters}',
        encoding='utf-8',
    )
    return folder


def _machine(client):
    """The part of an ActionExecutor that host-side tests use."""
    return SimpleNamespace(client=client, simple_actions=SimpleNamespace(gui_executor=None))


async def _run(monkeypatch, folder: Path, project: Path):
    async def find_text(self, text, screenshot):
        return [[10, 20]] if text == 'Save' else []

    async def find_icon(self, path, screenshot):
        raise FileNotFoundError(path)

    monkeypatch.setattr(ScreenshotService, 'take', AsyncMock(return_value={'image': {'data': ''}}))
    monkeypatch.setattr(CVService, 'find_text', find_text)
    monkeypatch.setattr(CVService, 'find_icon', find_icon)
    executor = ActionsExecutor(experiment_run_directory=project / 'run')
    executor.set_test_loader(TestLoader(folder, project, playbook=parse_playbook(folder / 'playbook.yml')))
    resolver = SimpleNamespace(mcp_client=None, experiment_dir=folder, os_key='windows')
    guest = SimpleNamespace(run_test=AsyncMock(side_effect=AssertionError('sent to the guest')))
    return await executor.execute_test(ActionTestAction(name='check'), guest, resolver, action_executor=_machine(None))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('function', 'parameter', 'passes'),
    [
        ('visual.exists', {'text': 'Save'}, True),
        ('visual.exists', {'text': 'Other'}, False),
        ('visual.not_exists', {'text': 'Save'}, False),
        ('visual.count_equals', {'text': 'Save', 'n': 1}, True),
        ('visual.count_min', {'text': 'Save', 'min': 2}, False),
        ('visual.count_max', {'text': 'Save', 'max': 1}, True),
        ('visual.title_shown', {'text': 'Save'}, True),
        ('visual.title_shown', {'text': 'Other'}, False),
        ('screen.visual.title_shown', {'text': 'Save'}, True),
    ],
)
async def test_by_name_from_load_to_result(monkeypatch, project, function, parameter, passes):
    folder = _experiment(project, function, **parameter)
    experiment_load(project, 'exp', silent=True)
    checks = {check.name: check for check in experiment_validate(project, 'exp')}
    assert checks['Test reference validation'].passed, checks['Test reference validation'].message
    result = await _run(monkeypatch, folder, project)
    assert result.success is passes, result
    assert 'Error' not in str(result.data), result


@pytest.mark.asyncio
@pytest.mark.parametrize('function', ['exists', 'not_exists', 'count_equals', 'count_min', 'count_max'])
async def test_a_missing_image_is_reported(monkeypatch, project, function):
    limits = {'count_equals': {'n': 1}, 'count_min': {'min': 1}, 'count_max': {'max': 1}}
    folder = _experiment(project, f'visual.{function}', image='gone.png', **limits.get(function, {}))
    result = await _run(monkeypatch, folder, project)
    assert not result.success
    assert 'Image file not found: gone.png' in str(result.data)


def test_an_unknown_visual_function_is_refused(project):
    _experiment(project, 'visual.nope', text='Save')
    with pytest.raises(LoggedException, match='visual.nope'):
        experiment_load(project, 'exp', silent=True)


def test_host_functions_are_not_sent_to_the_guest(project):
    folder = _experiment(project, 'visual.exists', text='Save')
    loader = TestLoader(folder, project)
    names = {'visual.exists', 'visual.title_shown', 'file_exists'}
    assert {path.stem for path in loader._get_testfunction_files_for_functions(names)} == {'standard'}


def test_names_are_not_prefixed_twice(project):
    with GlobalDatabaseApi() as db:
        names = {str(row) for row in db._session.query(TestFunction).all()}
    assert {'visual.exists', 'visual.title_shown', 'standard.file_exists'} <= names
    with TestfunctionDbApi() as api:
        assert 'visual.exists' in {entry['name'] for entry in api.get_testfunctions_by_file()['visual']}


def test_sync_repairs_a_collection_registered_without_its_async_functions(project, tmp_path):
    with GlobalDatabaseApi() as db:
        for row in db._session.query(TestFunction).filter(TestFunction.name.like('visual.%')).all():
            db._session.delete(row)
        db._session.commit()
    assert sync_all(tmp_path / 'source')['updated'] == ['screen', 'visual']
    assert sync_all(tmp_path / 'source')['unchanged'] == ['screen', 'standard', 'visual']
    _experiment(project, 'visual.exists', text='Save')
    experiment_load(project, 'exp', silent=True)


@pytest.mark.asyncio
async def test_each_machine_is_judged_by_its_own_screen(monkeypatch, project):
    """`machine:` switches the resolver and the client between two visual tests; so does a reconnect."""
    folder = _experiment(project, 'visual.exists', text='Save')
    used = []

    async def take(self, window=None):
        used.append(self.client)
        return {'image': {'data': ''}}

    async def find_text(self, text, screenshot):
        used.append(self.mcp_client)
        return [[1, 2]]

    monkeypatch.setattr(ScreenshotService, 'take', take)
    monkeypatch.setattr(CVService, 'find_text', find_text)
    executor = ActionsExecutor(experiment_run_directory=project / 'run')
    executor.set_test_loader(TestLoader(folder, project, playbook=parse_playbook(folder / 'playbook.yml')))
    resolvers = {
        name: SimpleNamespace(mcp_client=f'cv {name}', experiment_dir=folder, os_key='windows') for name in 'ab'
    }
    for machine, client in (('a', 'vm a'), ('b', 'vm b'), ('a', 'vm a'), ('a', 'vm a again')):
        result = await executor.execute_test(
            ActionTestAction(name='check'), None, resolvers[machine], action_executor=_machine(client)
        )
        assert result.success, result
    assert used == ['vm a', 'cv a', 'vm b', 'cv b', 'vm a', 'cv a', 'vm a again', 'cv a']

"""What a person's session did to the files: listed, turned into tests, and compared with a replay."""

import asyncio
from types import SimpleNamespace

import pytest

from adare.api import DevModeAPI
from adare.backend.recording import files
from adare.backend.recording.files import FileChanges, FileListError, compare, differences, file_tests, list_files
from adare.cli.dev.agent import _create_verify_baseline, verify_by_replays
from adare.core.dto.devmode import DevCompareFilesRequest
from adare.core.result import Result
from adare.services.devmode import recording as service
from adare.services.devmode.recording import RecordingMixin

pytestmark = pytest.mark.unit

HOME = '/home/user/'


class Agent:
    """Answers each request for the files with the next listing; the last one stays."""

    def __init__(self, *listings, status='success'):
        self.listings, self.status, self.asked = list(listings), status, []

    async def get_filesystem_snapshot(self, root_path='/', timeout=0.0):
        self.asked.append(root_path)
        names = self.listings.pop(0) if len(self.listings) > 1 else self.listings[0]
        listed = {path: {'size': len(path), 'mtime': time} for path, time in names.items()}
        return {'status': self.status, 'snapshot': listed, 'message': 'no'}


@pytest.mark.parametrize(
    ('guest_os', 'root', 'users', 'programs'),
    [
        ('linux', '/home', [HOME + 'a.txt', HOME + 'Documents/b c.ods'],
         [HOME + '.cache/x', HOME + 'Documents/.~lock.b.ods#', HOME + 'snap/firefox/1/x', HOME + 'a.txt~']),
        ('Windows', 'C:\\Users', ['C:\\Users\\u\\Documents\\a.docx'],
         ['C:\\Users\\u\\AppData\\Local\\x', 'C:\\Users\\u\\NTUSER.DAT', 'C:\\Users\\u\\Documents\\~$a.docx',
          'C:\\Users\\u\\Downloads\\x.crdownload', 'C:\\Users\\u\\Desktop\\desktop.ini']),
    ],
)  # fmt: skip
def test_only_the_files_of_the_user_count(guest_os, root, users, programs):
    agent = Agent(dict.fromkeys(users + programs, 1.0))
    assert sorted(asyncio.run(list_files(agent, guest_os))) == sorted(users)
    assert agent.asked == [root]


def test_files_that_cannot_be_listed_are_an_error():
    with pytest.raises(FileListError):
        asyncio.run(list_files(Agent({}, status='error'), 'linux'))


def test_the_other_file_is_a_difference():
    before = {'a': (1, 1.0), 'b': (1, 1.0), 'c': (1, 1.0)}
    person = compare(before, {'a': (1, 1.0), 'c': (2, 2.0), 'new': (1, 2.0)})
    assert person == FileChanges(['new'], ['b'], ['c'])
    replay = compare(before, {'b': (1, 1.0), 'c': (2, 3.0), 'new': (1, 3.0)})
    assert differences(person, person) == []
    assert differences(person, replay) == ['not deleted: b', 'deleted in the replay only: a']


def test_a_date_in_a_name_may_differ():
    shot = 'Pictures/Screenshot from 2026-12-{}.png'
    assert differences(FileChanges([shot.format('27 10-11-12')]), FileChanges([shot.format('28 09-01-02')])) == []
    assert differences(FileChanges(['note_1.txt']), FileChanges(['note_2.txt'])) != []


def test_changes_become_tests():
    tests = file_tests(FileChanges([HOME + 'new [1].txt', HOME + '20261227.log'], [HOME + 'old.txt'], [HOME + 'x']))
    assert [(test['name'], test['function'], test['parameter']['dst']) for test in tests] == [
        ('1_new_1_txt_is_there', 'standard.file_exists', HOME + 'new [[]1].txt'),
        ('2_old_txt_is_gone', 'standard.file_does_not_exist', HOME + 'old.txt'),
    ]
    assert file_tests(FileChanges([str(i) for i in range(9)])) == []  # an unpacked archive


class Disk:
    """Files of the guest by path; what is not there cannot be pulled."""

    def __init__(self, **contents):
        self.contents, self.pulled = contents, []

    async def pull_file_chunked(self, path, target):
        self.pulled.append(path)
        if path not in self.contents:
            raise RuntimeError('gone')
        target.write_bytes(self.contents[path])


TEXT = 'Grüße from the test'


@pytest.mark.parametrize(
    ('content', 'size_before', 'found'),
    [
        (TEXT.encode(), None, (TEXT, 'utf-8')),
        (b'old line\n' + TEXT.encode(), 9, (TEXT, 'utf-8')),
        (TEXT.encode('utf-16'), None, (TEXT, 'BOM')),
        (b'x' * 5 + TEXT.encode(), 25, None),  # it has hardly grown: the text may have been there
        (b'PK\x03\x04\xff\xfe\x00', None, None),
        (b'something else, long enough', None, None),
        (b'x' * 1_000_001, None, None),
    ],
    ids=['new', 'appended', 'utf-16', 'was there', 'binary', 'other text', 'large'],
)
def test_the_typed_text_in_a_file_becomes_a_test(content, size_before, found):
    before = {'f': (size_before, 1.0)} if size_before is not None else {}
    after = {'f': (len(content), 2.0)}
    changes = compare(before, after)
    typed = asyncio.run(files.find_typed(Disk(f=content), before, after, changes, ['abc', 'from', f' {TEXT} ']))
    assert typed == ({'f': found} if found else {})
    changes.typed = typed
    functions = [(test['function'], test['parameter'].get('content')) for test in file_tests(changes)]
    if found:
        assert functions == [('standard.file_content_contains', TEXT)]
    else:
        assert functions == ([] if size_before else [('standard.file_exists', None)])


def test_a_file_that_is_gone_and_a_session_without_text():
    after = {'f': (50, 2.0)}
    changes = compare({}, after)
    assert asyncio.run(files.find_typed(Disk(), {}, after, changes, [TEXT])) == {}
    disk = Disk(f=b'abc')
    assert asyncio.run(files.find_typed(disk, {}, after, changes, ['abc'])) == {}
    assert disk.pulled == []


def test_the_name_is_escaped_and_the_encoding_is_given():
    changes = FileChanges(changed=['/a [1].txt'], typed={'/a [1].txt': (TEXT, 'BOM')})
    (test,) = file_tests(changes)
    assert test['parameter'] == {'dst': '/a [[]1].txt', 'content': TEXT, 'encoding': 'BOM'}
    assert test['name'] == '1_a_1_txt_has_the_text'


def test_the_changes_are_kept_with_the_recording(tmp_path):
    before, changes = {'a': (1, 2.5)}, FileChanges(deleted=['a'], typed={'b': ('text', 'BOM')})
    assert files.load(tmp_path) is None
    files.save(tmp_path, before, changes)
    assert files.load(tmp_path) == (before, changes)


def _service(agent):
    async def restore(_session_id):
        return SimpleNamespace(experiment_ctx=SimpleNamespace(client=agent, vm=SimpleNamespace(guest_os='linux')))

    mixin = RecordingMixin()
    mixin._manager = SimpleNamespace(get_or_restore_session=restore)
    return mixin


@pytest.mark.parametrize(
    ('after', 'found'),
    [
        ([{HOME + 'a': 1.0}], []),
        ([{HOME + 'a': 1.0, HOME + 'b': 1.0}, {HOME + 'a': 1.0}], []),  # still being deleted at the first look
        ([{HOME + 'b': 1.0}], [f'not deleted: {HOME}b', f'deleted in the replay only: {HOME}a']),
    ],
    ids=['same', 'late', 'other file'],
)
def test_a_replay_is_compared_with_the_person(tmp_path, monkeypatch, after, found):
    monkeypatch.setattr(service, '_LOOK_AGAIN', 0)
    before = asyncio.run(list_files(Agent({HOME + 'a': 1.0, HOME + 'b': 1.0}), 'linux'))
    files.save(tmp_path, before, FileChanges(deleted=[HOME + 'b']))
    result = _service(Agent(*after)).compare_files(DevCompareFilesRequest('s', tmp_path))
    assert result.success and result.data == found


@pytest.mark.parametrize('case', ['no list', 'no agent'])
def test_what_cannot_be_compared_is_an_error(tmp_path, case):
    if case == 'no agent':
        files.save(tmp_path, {}, FileChanges())
    result = _service(None).compare_files(DevCompareFilesRequest('s', tmp_path))
    assert result.error.code == 'FILES_NOT_COMPARED'


@pytest.mark.parametrize(
    ('compared', 'worked', 'said'),
    [
        (Result.ok([]), 2, 'same files'),
        (Result.ok(['not deleted: b']), 0, 'not deleted: b'),
        (Result.fail('FILES_NOT_COMPARED', 'no agent'), 2, 'not compared'),
    ],
)
def test_a_replay_that_changed_other_files_has_failed(tmp_path, capsys, compared, worked, said):
    replay = SimpleNamespace(success=True, failed_actions=0)
    service = SimpleNamespace(
        restore_checkpoint=lambda _request: Result.ok(True),
        execute_playbook=lambda _request: Result.ok(replay),
        compare_files=lambda _request: compared,
    )
    devmode = DevModeAPI(service)
    replays, _ = verify_by_replays(SimpleNamespace(devmode=devmode), 's', tmp_path / 'p.yml', 2, tmp_path)
    assert replays == (worked, 2) and said in capsys.readouterr().out


@pytest.mark.parametrize(('left_over', 'calls'), [(False, 'create'), (True, 'create delete create')])
def test_the_checkpoint_of_a_killed_run_is_replaced(left_over, calls):
    kept, called = {'agent_pre_verify'} if left_over else set(), []

    def create(request):
        called.append('create')
        if request.name in kept:
            return Result.fail('CHECKPOINT_FAILED', f"Checkpoint '{request.name}' already exists for session s")
        return Result.ok(True)

    def delete(request):
        called.append('delete')
        kept.remove(request.name)
        return Result.ok(True)

    devmode = DevModeAPI(SimpleNamespace(create_checkpoint=create, delete_checkpoint=delete))
    assert _create_verify_baseline(SimpleNamespace(devmode=devmode), 's')
    assert ' '.join(called) == calls

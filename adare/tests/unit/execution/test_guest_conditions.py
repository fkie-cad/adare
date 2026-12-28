"""wait_until conditions that ask the guest: the real commands in a real shell, and what counts as an answer."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from adare.backend.experiment.execution import guest_conditions
from adare.backend.experiment.execution.guest_conditions import GuestConditionError, asked_in_guest
from adare.database.api.playbook import PlaybookApi
from adare.types.playbook import WaitCondition, parse_playbook_text

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class Shell:
    """A guest that is this computer. ``exits`` are the exit codes: the agent reports each but 0 as an error."""

    def __init__(self):
        self.exits = []

    async def execute_shell(self, shell_command, *, shell=False, timeout=None):
        assert shell
        done = subprocess.run(['bash', '-c', shell_command], capture_output=True, text=True, timeout=timeout)
        self.exits.append(done.returncode)
        return {'status': 'success', 'returncode': done.returncode, 'stdout': done.stdout, 'stderr': done.stderr}


class Answers:
    def __init__(self, answer):
        self.answer, self.commands = answer, []

    async def execute_shell(self, shell_command, **_options):
        self.commands.append(shell_command)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.mark.skipif(sys.platform == 'win32', reason='needs bash')
class TestLinuxCommands:
    @pytest.mark.parametrize(
        ('name', 'there'),
        [("it's $HOME here.txt", True), ('*.txt', True), ('*.odt', False), ('missing', False), ('folder', False)],
    )
    async def test_file(self, tmp_path, name, there):
        (tmp_path / "it's $HOME here.txt").touch()
        (tmp_path / 'folder').mkdir()
        guest = Shell()
        assert await guest_conditions.file_exists(guest, f'{tmp_path}/{name}', 'linux') is there
        assert guest.exits == [0]

    async def test_process(self):
        guest = Shell()
        name = 'adare-test-sleeper-7391'
        assert not await guest_conditions.process_running(guest, name, 'linux')  # not its own shell either
        sleeper = subprocess.Popen(['bash', '-c', f'exec -a {name} sleep 30'])
        try:
            assert await guest_conditions.process_running(guest, f'{name[:-1]}[0-9]', 'linux')
        finally:
            sleeper.kill()
            sleeper.wait()
        assert guest.exits == [0, 0]

    async def test_a_bad_pattern_is_not_an_answer(self):
        with pytest.raises(GuestConditionError):
            await guest_conditions.process_running(Shell(), '(', 'linux')


class TestAnswers:
    async def test_windows_asks_for_the_name_without_exe(self):
        guest = Answers({'stdout': 'ADARE_ANSWER:2\r\n'})
        assert await guest_conditions.process_running(guest, "Notepad.EXE", 'windows11')
        assert "-Name 'Notepad' " in guest.commands[0]

    async def test_windows_quotes_the_path(self):
        guest = Answers({'stdout': 'ADARE_ANSWER:0\r\n'})
        assert not await guest_conditions.file_exists(guest, "C:\\it's\\a.txt", 'windows')
        assert "'C:\\it''s\\a.txt'" in guest.commands[0]

    @pytest.mark.parametrize(
        'answer',
        [{'stdout': ''}, {'stdout': 'ADARE_ANSWER:'}, {'stderr': 'x'}, ConnectionError('gone'), TimeoutError()],
    )
    async def test_no_answer_is_neither_there_nor_gone(self, answer):
        with pytest.raises(GuestConditionError):
            await guest_conditions.file_exists(Answers(answer), '/a', 'linux')


PLAYBOOK = """
variables:
  out: {value: /home/user/out.pdf, type: string}
actions:
  - block:
      actions:
        - wait_until:
            condition:
              all:
                - file_exists: "{{ out }}"
                - not: {process_running: soffice}
                - exists: {text: Done}
"""


class TestPlaybook:
    async def test_is_read_named_and_stored(self):
        playbook = parse_playbook_text(PLAYBOOK)
        condition = playbook.actions[0].actions[0].condition
        assert condition.label == 'all(file_exists {{ out }}, not process_running soffice, exists Done)'
        assert asked_in_guest(playbook) == ['file_exists {{ out }}', 'process_running soffice']
        stored = PlaybookApi._serialize_wait_condition(SimpleApi(), condition)
        assert stored['all'][:2] == [{'file_exists': '{{ out }}'}, {'negate': {'process_running': 'soffice'}}]

    async def test_an_unknown_variable_is_reported(self):
        with pytest.raises(ValueError, match='nope'):
            parse_playbook_text('actions:\n  - wait_until:\n      condition: {file_exists: "{{ nope }}"}\n')

    @pytest.mark.parametrize('value', ['""', '[a]', '{text: a}'])
    async def test_needs_a_text(self, value):
        with pytest.raises(ValueError):
            parse_playbook_text(f'actions:\n  - wait_until:\n      condition: {{file_exists: {value}}}\n')

    async def test_only_one_field(self):
        with pytest.raises(ValueError):
            WaitCondition(file_exists='/a', process_running='b')


class SimpleApi(SimpleNamespace):
    def _serialize_wait_condition(self, condition):
        return PlaybookApi._serialize_wait_condition(self, condition)

    def _target_to_json(self, target):
        return {'text': target.text}

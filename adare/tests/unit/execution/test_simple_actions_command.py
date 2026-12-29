import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

from adare.backend.experiment.execution.simple_actions import SimpleActionsExecutor
from adare.types.playbook import BlockAction, CaptureSpec, CommandAction, Playbook


@pytest.mark.asyncio
class TestSimpleActionsExecutorCommand:
    async def test_powershell_auto_wrap_execution(self):
        """Test that execute_command wraps PowerShell commands."""
        # Mock dependencies
        mock_client = AsyncMock()
        mock_client.execute_shell.return_value = {"status": "success", "returncode": 0}

        executor = SimpleActionsExecutor(websocket_client=mock_client, target_resolution_executor=MagicMock())

        # Action with PowerShell syntax
        command_str = "$x = 1"
        action = CommandAction(command=command_str)

        # Execute
        await executor.execute_command(action)

        # Verify execute_shell was called with WRAPPED command
        mock_client.execute_shell.assert_called_once()
        call_kwargs = mock_client.execute_shell.call_args.kwargs
        executed_cmd = call_kwargs['shell_command']

        assert executed_cmd.startswith("powershell -EncodedCommand ")
        assert executed_cmd != command_str

        # Verify action object itself was NOT modified
        assert action.command == command_str

    async def test_normal_command_no_wrap_execution(self):
        """Test that normal commands are NOT wrapped."""
        mock_client = AsyncMock()
        mock_client.execute_shell.return_value = {"status": "success", "returncode": 0}

        executor = SimpleActionsExecutor(websocket_client=mock_client, target_resolution_executor=MagicMock())

        command_str = "echo hello"
        action = CommandAction(command=command_str)

        await executor.execute_command(action)

        mock_client.execute_shell.assert_called_once()
        call_kwargs = mock_client.execute_shell.call_args.kwargs
        executed_cmd = call_kwargs['shell_command']

        assert executed_cmd == command_str

    async def test_r_string_stripped_then_wrapped(self):
        """Test that r-strings are stripped by Action, then wrapped by Executor."""
        mock_client = AsyncMock()
        mock_client.execute_shell.return_value = {"status": "success", "returncode": 0}

        executor = SimpleActionsExecutor(websocket_client=mock_client, target_resolution_executor=MagicMock())

        # Initial input with r""
        action = CommandAction(command='r"$x = 1"')
        # Action should have stripped it immediately
        assert action.command == "$x = 1"

        await executor.execute_command(action)

        # Executor should have wrapped the stripped command
        mock_client.execute_shell.assert_called_once()
        executed_cmd = mock_client.execute_shell.call_args.kwargs['shell_command']
        assert executed_cmd.startswith("powershell -EncodedCommand ")


def _guest_agent(monkeypatch):
    """A client whose tool calls reach the guest agent's own shell tool, run on this machine."""
    from adare.backend.experiment.websocket_client import AdareVMClient

    # the agent is a package of its own that a host install does not have
    monkeypatch.syspath_prepend(str(Path(__file__).parents[4] / 'adarevm'))
    from adarevm.core.tools.system_tools import SystemToolsMixin

    agent = SystemToolsMixin.__new__(SystemToolsMixin)
    agent.tools_paths = []
    agent.send_event = AsyncMock()
    client = AdareVMClient.__new__(AdareVMClient)
    client.sent = []

    async def call_tool(tool, params, timeout=None):
        client.sent.append(params)
        return await agent._execute_shell(None, **params)

    monkeypatch.setattr(client, 'call_tool', call_tool, raising=False)
    return client


@pytest.mark.asyncio
class TestBackgroundCommand:
    @staticmethod
    async def _run(client, **options):
        executor = SimpleActionsExecutor(websocket_client=client, target_resolution_executor=MagicMock())
        return await executor.execute_command(CommandAction(**options))

    async def test_the_step_succeeds_without_waiting(self, monkeypatch, tmp_path):
        client = _guest_agent(monkeypatch)
        started = time.monotonic()
        result = await self._run(
            client, command=f"sleep 1; touch '{tmp_path}/done'", shell=True, background=True, timeout=0.3
        )
        assert result.success, result
        assert time.monotonic() - started < 0.9
        assert result.data['background'] is True and result.data['pid']
        await asyncio.sleep(1.2)
        assert (tmp_path / 'done').exists()  # `timeout` does not stop it either

    async def test_a_command_that_fails_at_once_fails_the_step(self, monkeypatch):
        result = await self._run(_guest_agent(monkeypatch), command='exit 3', shell=True, background=True)
        assert not result.success and result.data['returncode'] == 3

    async def test_sent_only_when_set(self):
        client = AsyncMock()
        client.execute_shell.return_value = {'status': 'success', 'returncode': 0}
        await self._run(client, command='echo hello')
        assert 'background' not in client.execute_shell.call_args.kwargs

    async def test_admin_and_the_powershell_wrap_keep_it(self):
        client = AsyncMock()
        client.execute_shell.return_value = {'status': 'success', 'background': True, 'pid': 1}
        assert (await self._run(client, command='$x = 1', admin=True, background=True)).success
        sent = client.execute_shell.call_args.kwargs
        assert sent['shell_command'].startswith('powershell -EncodedCommand ')
        assert sent['background'] is True and sent['admin'] is True

    async def test_capture_is_refused_not_silently_empty(self):
        client = AsyncMock()
        capture = CaptureSpec(variable='out')
        result = await self._run(client, command='whoami', background=True, capture=capture)
        assert not result.success and 'capture' in result.message
        client.execute_shell.assert_not_called()


def test_validation_refuses_capture_on_a_background_command():
    from adare.types.playbook_validators import validate_playbook

    command = CommandAction(command='whoami', background=True, capture=CaptureSpec(variable='out'))
    with pytest.raises(ValueError, match="'capture' cannot be combined with 'background: true'"):
        validate_playbook(Playbook(actions=[BlockAction(actions=[command])]))
    validate_playbook(Playbook(actions=[CommandAction(command='whoami', background=True)]))

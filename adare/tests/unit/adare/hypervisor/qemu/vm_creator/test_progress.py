"""Waiting for an installer QEMU: its output must never block it, and must reach the error."""

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import adare.hypervisor.qemu.vm_creator as vm_creator
from adare.hypervisor.qemu.vm_creator import progress

pytestmark = pytest.mark.unit


def _python(code: str) -> list[str]:
    return [sys.executable, '-c', code]


# More than any OS pipe buffer (64 KiB): a child writing this to a pipe nobody reads never exits.
CHATTY = "import sys; sys.stdout.write('o' * 300_000); sys.stderr.write('warning\\n' * 40_000 + 'disk is full')"


def test_a_chatty_qemu_finishes_and_its_last_words_are_in_the_error():
    process = progress.start_qemu(_python(f'{CHATTY}; sys.exit(3)'))
    with progress.terminate_qemu_on_exit(process), pytest.raises(subprocess.CalledProcessError) as error:
        progress.wait_for_qemu_exit(process, timeout_minutes=1)
    assert error.value.returncode == 3
    assert error.value.stderr.endswith('disk is full')
    assert len(error.value.stderr) <= progress.STDERR_TAIL_BYTES


def test_a_successful_run_returns_zero():
    assert progress.wait_for_qemu_exit(progress.start_qemu(_python('pass')), timeout_minutes=1) == 0


def test_a_quiet_process_has_no_stderr():
    process = progress.start_qemu(_python('pass'))
    process.wait(timeout=30)
    assert progress.qemu_stderr(process) == ''


def test_an_overdue_qemu_is_stopped(monkeypatch):
    process = progress.start_qemu(_python('import time; time.sleep(60)'))
    real_wait = process.wait
    monkeypatch.setattr(process, 'wait', lambda timeout: real_wait(timeout=min(timeout, 10) / 100))
    with progress.terminate_qemu_on_exit(process), pytest.raises(TimeoutError):
        progress.wait_for_qemu_exit(process, timeout_minutes=0)
    assert process.poll() is not None


def test_no_creator_gives_qemu_a_pipe_nobody_reads():
    """These VMs run for minutes to hours, and QEMU's stderr is only read after they exited."""
    offenders = [
        f'{path.name}:{node.lineno}'
        for path in Path(vm_creator.__file__).parent.glob('*.py')
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8')))
        if isinstance(node, ast.Call)
        and ast.unparse(node.func) == 'subprocess.Popen'
        and any(ast.unparse(k.value) == 'subprocess.PIPE' for k in node.keywords)
    ]
    assert offenders == []

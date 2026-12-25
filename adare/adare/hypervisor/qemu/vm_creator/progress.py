"""QEMU process monitoring for VM installations."""

import contextlib
import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator

from rich.status import Status

from adare.console import console

log = logging.getLogger(__name__)

# Signals that mean "shut down": converted into QemuInstallTerminated so the
# cleanup in terminate_qemu_on_exit actually runs. Their default disposition
# kills the interpreter outright, skipping every finally block.
_TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGHUP)


# How much of QEMU's stderr an error report carries: the reason for the exit comes last.
STDERR_TAIL_BYTES = 4000


class QemuInstallTerminated(Exception):
    """A termination signal arrived while a QEMU child was still running."""


def start_qemu(cmd: list[str]) -> subprocess.Popen:
    """Start a QEMU that may run for hours; read its stderr with :func:`qemu_stderr` once it exited.

    stderr goes to an unnamed temporary file, not to a pipe: nobody reads while QEMU runs, and a
    full pipe (64 KiB of warnings) would block it for good.
    """
    output = tempfile.TemporaryFile()  # noqa: SIM115 -- lives as long as the process object
    process = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=output)
    process.stderr = output
    return process


def qemu_stderr(process: subprocess.Popen) -> str:
    """The end of what an exited QEMU from :func:`start_qemu` wrote to stderr ('' if nothing)."""
    output = process.stderr
    if output is None:
        return ''
    with contextlib.suppress(OSError, ValueError):
        output.seek(max(0, output.seek(0, os.SEEK_END) - STDERR_TAIL_BYTES))
        return str(output.read(), errors='replace').strip()
    return ''


def reap_qemu(process: subprocess.Popen, label: str = 'VM installation') -> None:
    """Terminate a QEMU child if it is still alive, escalating to SIGKILL.

    A no-op when the process has already exited, so it is safe to call on the
    success path.
    """
    if process.poll() is not None:
        return
    log.warning('%s: reaping QEMU child (pid %d)', label, process.pid)
    process.terminate()
    try:
        process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        log.warning('%s: QEMU pid %d ignored SIGTERM, sending SIGKILL', label, process.pid)
        process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=10)


@contextlib.contextmanager
def terminate_qemu_on_exit(
    process: subprocess.Popen,
    label: str = 'VM installation',
) -> Iterator[None]:
    """Guarantee a ``Popen``-started QEMU is reaped on *any* exit from the block.

    Nothing in the OS ties QEMU's lifetime to ours, so an interrupted
    ``adare vm create`` used to exit and leave a full installer VM running with
    ``ppid=1``, still appending to its serial install log. Two such orphans once
    wrote to the same log for ~15 hours and made the install failure they were
    supposed to document impossible to read.

    Only ``SIGKILL`` on our own process can still leak the child — there is no
    in-process defence against that.
    """
    previous: list[tuple[signal.Signals, object]] = []

    def _on_signal(signum: int, _frame: object) -> None:
        raise QemuInstallTerminated(f'{label} terminated by {signal.Signals(signum).name}')

    # signal.signal() is main-thread only; without it we still reap on exceptions.
    if threading.current_thread() is threading.main_thread():
        for sig in _TERMINATION_SIGNALS:
            with contextlib.suppress(ValueError, OSError):
                previous.append((sig, signal.signal(sig, _on_signal)))

    try:
        yield
    finally:
        for sig, handler in previous:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)
        reap_qemu(process, label)


def wait_for_qemu_exit(
    process: subprocess.Popen,
    timeout_minutes: int = 60,
    label: str = 'VM installation',
    status: Status | None = None,
    check: Callable[[], None] | None = None,
) -> int:
    """Wait for a QEMU process to exit (VM shutdown after install).

    Args:
        process: The QEMU subprocess
        timeout_minutes: Maximum time to wait in minutes
        label: Label for log messages
        status: Optional Rich Status for in-place spinner updates
        check: Called on every poll while QEMU runs; raises to give up early, e.g.
            on an installer that failed and waits forever instead of powering off

    Returns:
        Process return code

    Raises:
        TimeoutError: If process doesn't exit within timeout
        subprocess.CalledProcessError: If process exits with non-zero code
    """
    timeout_seconds = timeout_minutes * 60
    log.info(f'Waiting for {label} to complete (timeout: {timeout_minutes} min)...')

    start = time.monotonic()
    status_interval = 120  # Log status every 2 minutes
    last_status = start

    while True:
        try:
            retcode = process.wait(timeout=10)
            elapsed = time.monotonic() - start
            log.info(f'{label} completed in {elapsed / 60:.1f} minutes (exit code: {retcode})')

            stderr_output = qemu_stderr(process)
            if stderr_output:
                log.info(f'{label} QEMU stderr: {stderr_output}')

            if retcode != 0:
                raise subprocess.CalledProcessError(retcode, process.args, stderr=stderr_output)
            if elapsed < 60:
                log.warning(f'{label} completed suspiciously fast ({elapsed:.0f}s). QEMU may have failed to start.')
            return retcode

        except subprocess.TimeoutExpired:
            if check is not None:
                check()
            elapsed = time.monotonic() - start

            if elapsed > timeout_seconds:
                log.error(f'{label} timed out after {timeout_minutes} minutes')
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                raise TimeoutError(f'{label} did not complete within {timeout_minutes} minutes') from None

            # Periodic status update
            now = time.monotonic()
            if now - last_status >= status_interval:
                mins = elapsed / 60
                if status is not None:
                    status.update(f'  [cyan]{label}[/cyan] in progress [bold]({mins:.0f} min elapsed)[/bold]')
                else:
                    console.print(f'  [dim]...[/dim] {label} in progress [bold]({mins:.0f} min elapsed)[/bold]')
                last_status = now

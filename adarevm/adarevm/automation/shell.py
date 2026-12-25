import contextlib
import ctypes
import locale
import logging
import os
import platform
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from subprocess import PIPE, Popen, TimeoutExpired
from typing import IO, NamedTuple

log = logging.getLogger(__name__)

# Default user to run commands as when running with elevated privileges
DEFAULT_RUN_AS_USER = "adare"

# After a timeout: time a command gets to end on SIGTERM, then time to collect its output.
KILL_GRACE_SECONDS = 1
DRAIN_SECONDS = 5


def is_admin_windows() -> bool:
    """Check if the current process is running with Administrator privileges on Windows."""
    try:
        return ctypes.windll.shell32.IsUserAnAdmin()
    except Exception:
        return False


class BuiltCommand(NamedTuple):
    """What to hand to Popen, and the readable form for the log."""

    command: str | list[str]
    shell: bool
    text: str


def _windows_runas(command: str) -> str:
    """PowerShell that runs ``command`` elevated and relays its output and exit code.

    ShellExecute (``-Verb RunAs``) can't pipe output, so it goes through temp files.
    """
    temp_id = uuid.uuid4().hex[:8]
    stdout_file = f'adare_admin_stdout_{temp_id}.txt'
    stderr_file = f'adare_admin_stderr_{temp_id}.txt'
    inner = f'({command}) > "%TEMP%\\{stdout_file}" 2> "%TEMP%\\{stderr_file}"'.replace("'", "''")
    return (
        f"$p = Start-Process cmd.exe "
        f"-ArgumentList '/c {inner}' "
        f"-Verb RunAs -Wait -PassThru -WindowStyle Hidden; "
        f"$stdoutFile = Join-Path $env:TEMP '{stdout_file}'; "
        f"$stderrFile = Join-Path $env:TEMP '{stderr_file}'; "
        f"if (Test-Path $stdoutFile) {{ "
        f"Get-Content $stdoutFile -Raw; "
        f"Remove-Item $stdoutFile -Force -ErrorAction SilentlyContinue }}; "
        f"if (Test-Path $stderrFile) {{ "
        f"$e = Get-Content $stderrFile -Raw; "
        f"if ($e) {{ [Console]::Error.Write($e) }}; "
        f"Remove-Item $stderrFile -Force -ErrorAction SilentlyContinue }}; "
        f"exit $p.ExitCode"
    )


def _path_of(env: Mapping[str, str] | None) -> str | None:
    """The PATH in ``env``; Windows spells the name ``Path``."""
    return next((value for name, value in (env or {}).items() if name.upper() == 'PATH'), None)


def _resolve_windows_executable(command: str | list[str], search_path: str | None) -> str | list[str]:
    """``command`` with its executable as a full path: CreateProcess ignores the PATH of a custom env."""
    if isinstance(command, str):
        try:
            argv = shlex.split(command, posix=False)
        except ValueError as e:
            log.warning(f"Failed to parse command string for path resolution: {e}")
            return command
    else:
        argv = list(command)
    if not argv:
        return command
    resolved = shutil.which(argv[0], path=search_path)
    if not resolved:
        log.debug(f"Could not resolve executable '{argv[0]}' in custom PATH")
        return command
    log.info(f"Resolved executable '{argv[0]}' to '{resolved}'")
    return [resolved, *argv[1:]]


def build_command(
    command: str | list[str],
    *,
    is_windows: bool,
    elevated: bool,
    admin: bool = False,
    shell: bool = False,
    powershell: bool = True,
    run_as_user: str | None = None,
    search_path: str | None = None,
) -> BuiltCommand:
    """The command line that runs ``command`` with the requested rights (pure, nothing is started).

    :param elevated: the agent itself runs as root / Administrator
    :param search_path: PATH used to find the executable of a Windows command without a shell
    """
    text = command if isinstance(command, str) else " ".join(command)

    if admin and is_windows:
        if elevated:
            log.info("Already running as Administrator, executing admin command directly")
        else:
            log.info("Running command with elevated privileges (Windows RunAs via cmd.exe)")
            text, shell = _windows_runas(text), True
    elif admin:
        log.info("Running command with elevated privileges (sudo)")
        if shell or isinstance(command, str):
            text = f"sudo {text}"
        elif not elevated:
            command, text = ['sudo', *command], f"sudo {text}"
    elif elevated and not is_windows:
        target_user = run_as_user or DEFAULT_RUN_AS_USER
        log.info(f"Dropping privileges from root to user '{target_user}'")
        # bash -c, so redirections and pipes also run as the target user.
        # TODO: sudo's env_reset / secure_path probably discard the environment passed to Popen
        # here (a playbook's `env:`, the tools PATH). Not verified on a guest yet.
        quoted = text.replace("'", "'\\''")
        text, shell = f"sudo -u {target_user} bash -c '{quoted}'", True

    if shell and is_windows and powershell:
        # Script block: synchronous execution and proper file I/O flushing
        argv = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", f"& {{ {text} }}"]
        return BuiltCommand(argv, shell, text)
    if shell or (isinstance(command, str) and not is_windows):
        return BuiltCommand(text, shell, text)
    if is_windows:
        return BuiltCommand(_resolve_windows_executable(command, search_path), shell, text)
    return BuiltCommand(command, shell, text)


def _fallback_encoding() -> str:
    """Encoding of console output that is not UTF-8: the OEM code page on Windows, else the locale's."""
    return 'oem' if sys.platform == 'win32' else locale.getpreferredencoding(False)


def _decode(data: bytes | None) -> str:
    """Command output as text without carriage returns; bytes no encoding explains become U+FFFD."""
    if not data:
        return ''
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError:
        try:
            text = data.decode(_fallback_encoding(), errors='replace')
        except LookupError:
            text = data.decode('utf-8', errors='replace')
    return text.replace('\r', '')


def _kill_tree(process: Popen, is_windows: bool) -> None:
    """Kill ``process`` and what it started: killing only a shell leaves its children holding the pipes."""
    if is_windows:
        try:
            subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning(f"taskkill failed for PID {process.pid}: {e}")
        process.kill()
        return
    try:
        # SIGTERM first: sudo passes it on to its command, SIGKILL would only stop sudo.
        os.killpg(process.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutExpired):
            process.wait(timeout=KILL_GRACE_SECONDS)
        os.killpg(process.pid, signal.SIGKILL)
    except OSError as e:  # already gone, or a group member of another user
        log.debug(f"Could not signal process group {process.pid}: {e}")
        process.kill()


def _finish_timed_out(process: Popen, is_windows: bool) -> tuple[bytes | None, bytes | None]:
    """Kill a timed-out process and return the output it wrote until then."""
    _kill_tree(process, is_windows)
    try:
        return process.communicate(timeout=DRAIN_SECONDS)
    except TimeoutExpired as e:
        log.warning(f"Process {process.pid} was killed, but something it started still holds its output open")
        return e.output, e.stderr


def _copy_executable_to_local(command: str | list[str]) -> str | list[str]:
    """``command`` with its executable (and the files next to it) copied to a local temp directory.

    Windows CreateProcess can't execute files reached through junctions/symlinks to SMB/UNC
    paths. File I/O over SMB works fine, only execution fails.
    """
    exe_path = Path(command[0] if isinstance(command, list) else shlex.split(command, posix=False)[0])
    local_cache = Path(tempfile.gettempdir()) / 'adare_local_tools' / exe_path.parent.name
    if not (local_cache / exe_path.name).exists():
        local_cache.mkdir(parents=True, exist_ok=True)
        for f in exe_path.parent.iterdir():
            if f.is_file():
                shutil.copy2(f, local_cache / f.name)
        log.info(f"Copied {exe_path.parent} contents to {local_cache}")
    local_exe = str(local_cache / exe_path.name)
    return [local_exe, *command[1:]] if isinstance(command, list) else local_exe


def _read_to_end(stream: IO[bytes]) -> None:
    with contextlib.suppress(OSError, ValueError), stream:  # ValueError: closed by communicate()
        while stream.read(65536):
            pass


def _discard_output(process: Popen) -> None:
    """Keep reading what a background process writes: a full or closed pipe would block or kill it."""
    for stream in (process.stdout, process.stderr):
        if stream:
            threading.Thread(target=_read_to_end, args=(stream,), daemon=True).start()


def _background_result(process: Popen) -> dict:
    """Result for a background command: its PID, or its output if it exited within 100 ms."""
    time.sleep(0.1)
    returncode = process.poll()
    if returncode is None:
        log.info(f"Background process {process.pid} started successfully")
        _discard_output(process)
        return {'returncode': None, 'stdout': '', 'stderr': '', 'pid': process.pid, 'background': True}

    try:
        stdout, stderr = process.communicate(timeout=DRAIN_SECONDS)
    except TimeoutExpired as e:  # `server &` in a shell: the shell is gone, its child still holds the output
        stdout, stderr = e.output, e.stderr
        _discard_output(process)
    level = logging.ERROR if returncode else logging.INFO
    log.log(level, f"Background process {process.pid} exited immediately with return code {returncode}")
    return {
        'returncode': returncode,
        'stdout': _decode(stdout),
        'stderr': _decode(stderr),
        'pid': process.pid,
        'background': False,  # Failed to start, not actually running in background
    }


def execute_on_shell(
    command: str | list[str],
    cwd: Path | None = None,
    shell: bool = False,
    powershell: bool = True,
    env: dict | None = None,
    timeout: float | None = None,
    inherit_env: bool = True,
    admin: bool = False,
    background: bool = False,
    run_as_user: str | None = None,
) -> dict:
    """
    Executes a shell command.
    :param command: List of command and arguments, or string when shell=True.
    :param cwd: Current working directory where the command should be executed.
    :param shell: If True, execute in shell (Cmd.exe on Windows, default shell on Unix).
    :param powershell: If True, execute in powershell instead of cmd.exe. (Windows only)
    :param env: Dictionary of environment variables to set for the command.
    :param timeout: Timeout in seconds; the command and the processes it started are killed then.
    :param inherit_env: If True, inherit system environment variables (default: True).
    :param admin: If True, run with elevated privileges (Windows: RunAs, Linux: sudo).
    :param background: If True, don't wait for command completion (returns immediately with PID).
    :param run_as_user: User a root agent on Linux drops to for a command without admin (default: DEFAULT_RUN_AS_USER).
    :return: Dictionary containing return code, stdout, and stderr. The output is not logged here.
    """
    is_windows = platform.system().lower() == "windows"
    elevated = is_admin_windows() if is_windows else os.geteuid() == 0

    if background and timeout:
        log.warning("background=True specified with timeout - timeout will be ignored for background processes")

    process_env = None
    if inherit_env:
        process_env = {**os.environ, **(env or {})}
    elif env:
        process_env = env

    built = build_command(
        command,
        is_windows=is_windows,
        elevated=elevated,
        admin=admin,
        shell=shell,
        powershell=powershell,
        run_as_user=run_as_user,
        search_path=_path_of(env) or (_path_of(os.environ) if inherit_env else None),
    )

    log.info(f"Executing command: {built.text}")
    log.debug(f"Command details - cwd: {cwd}, shell: {built.shell}, timeout: {timeout}, inherit_env: {inherit_env}")
    # Names only, never values: the environment can carry credentials and tokens.
    overrides = sorted(name for name, value in (env or {}).items() if os.environ.get(name) != value)
    if overrides:
        log.debug(f"Environment overrides: {overrides}")

    options = {'stdout': PIPE, 'stderr': PIPE, 'cwd': cwd or None, 'shell': built.shell, 'env': process_env}
    if not is_windows and not background:
        options['start_new_session'] = True  # its own process group, so a timeout can kill all of it

    start_time = time.time()
    try:
        proc = Popen(built.command, **options)
    except PermissionError as e:
        if not is_windows or built.shell:
            raise
        log.warning(f"Direct execution failed ({e}), copying to local temp for retry")
        proc = Popen(_copy_executable_to_local(built.command), **options)
    log.debug(f"Process started with PID: {proc.pid}")

    if background:
        return _background_result(proc)

    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except TimeoutExpired:
        execution_time = time.time() - start_time
        log.error(f"Command timed out after {timeout} seconds (actual time: {execution_time:.2f}s), killing it")
        stdout, stderr = _finish_timed_out(proc, is_windows)
        return {
            'returncode': -1,
            'stdout': _decode(stdout),
            'stderr': f"Command timed out after {timeout} seconds (killed at {execution_time:.2f}s)\n"
            + _decode(stderr),
        }

    execution_time = time.time() - start_time
    level = logging.INFO if proc.returncode == 0 else logging.ERROR
    log.log(level, f"'{built.text}' exited with return code {proc.returncode} (execution time: {execution_time:.2f}s)")
    return {'returncode': proc.returncode, 'stdout': _decode(stdout), 'stderr': _decode(stderr)}

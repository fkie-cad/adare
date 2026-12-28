"""
SMB file transfer strategy using QEMU SLIRP built-in SMB sharing.

Uses QEMU's user-mode networking SMB support to serve a host directory
to the guest as a CIFS/SMB mount. Requires smbd on the host (e.g.
``brew install samba`` on macOS). Both Linux and Windows guests have
native SMB/CIFS client support.

The strategy creates a temporary directory with copies of each share's
host content (not symlinks — Samba 4.x blocks symlinks outside the share
root), then tells QEMU to serve it via SLIRP SMB. The guest mounts
``//10.0.2.4/qemu`` at ``/adare`` (Linux) or maps it as a network drive
and creates junctions (Windows). Read-write shares are copied back to
the host during artifact retrieval and cleanup.
"""

import asyncio
import json
import logging
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

from adare.backend.experiment.agent_token import ensure_agent_token
from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.file_transfer.base import FileTransferStrategy
from adare.hypervisor.qemu.file_transfer.shares import build_config_json, build_share_list

log = logging.getLogger(__name__)

# QEMU SLIRP SMB gateway address (fixed by QEMU)
SMB_GATEWAY = '10.0.2.4'
SMB_SHARE_NAME = 'qemu'

_PREFIX = 'adare_smb_'  # of the folder in the temp directory

_WINDOWS_SETTLE_SECONDS = 5
# After a snapshot restore the guest's connection to the share is dead. It is noticed after three of these
# intervals, and until then whatever touches the share hangs: with the default of 60 s, the agent for 3 minutes.
_LINUX_ECHO_SECONDS = 10
_RECONNECT_SECONDS = 60
_LINUX_MOUNT_SECONDS = 15.0  # how long a Linux guest gets until its network is up
_MOUNT_RETRY_SECONDS = 0.5


# The folder of a VM holds the share and, beside it, what was copied into it and from where. Any process can
# therefore copy the guest's files back: a dev session is stopped by another one than the one that started it.
_SHARE = 'share'
_STAGED = 'staged.json'


def _file_states(root: Path) -> dict[str, list[int]]:
    """``{relative path: [size, mtime_ns]}`` of every regular file under ``root``."""
    states = {}
    for path in root.rglob('*'):
        if path.is_file() and not path.is_symlink():
            st = path.stat()
            states[path.relative_to(root).as_posix()] = [st.st_size, st.st_mtime_ns]
    return states


def write_back(share: str | Path | None) -> None:
    """Copy what the guest wrote in the read-write folders of ``share`` back to where they came from.

    Only files the guest created or changed since the last time are copied. The share also holds every host file
    that existed at setup (``mcp_gui.log``, ``adare.log``, ``qemu_debug.log``, ...); the host keeps writing those
    during the run, so copying the whole tree back would reset them to their setup-time content (and mtime) and
    silently erase everything logged since.
    """
    if not share or not (note := Path(share).with_name(_STAGED)).is_file():
        return
    staged = json.loads(note.read_text())
    for tag, folder in staged.items():
        copy, host_path = Path(share) / tag, Path(folder['host_path'])
        if not copy.exists():
            log.debug(f"Writeback skipped for '{tag}': {copy} does not exist")
            continue
        states = _file_states(copy)
        changed = [rel for rel, state in states.items() if folder['files'].get(rel) != state]
        log.info(f"Writing back SMB share '{tag}': {len(changed)} guest-written file(s) {copy} -> {host_path}")
        for rel in changed:
            target = host_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(copy / rel, target)
        # Directories the guest created but left empty still belong to its output.
        for directory in copy.rglob('*'):
            if directory.is_dir() and not directory.is_symlink():
                (host_path / directory.relative_to(copy)).mkdir(parents=True, exist_ok=True)
        folder['files'] = states
    note.write_text(json.dumps(staged))


def write_back_shares(vm: Any) -> None:
    """:func:`write_back` for a stopped dev session. The share stays until the session is removed: it can start again."""
    share = getattr(getattr(vm, 'config', None), 'smb_share_path', None)
    try:
        write_back(share)
    except (OSError, ValueError) as e:
        log.error(f"Files that the guest wrote could not be copied from {share}: {e}")


def remove_share(share: str | Path | None) -> Path | None:
    """Delete the folder of a VM (it holds the token of the agent); returns what was deleted."""
    if not share:
        return None
    folder = Path(share).parent if Path(share).name == _SHARE else Path(share)
    if not folder.name.startswith(_PREFIX) or not folder.is_dir():
        return None
    shutil.rmtree(folder, ignore_errors=True)
    log.debug(f'Removed SMB directory: {folder}')
    return folder


async def reconnect_share(context: Any) -> None:
    """Make a Linux guest connect to the share again after a snapshot restore.

    The restored memory holds a connection that the host no longer knows. Until the guest notices, whatever
    touches ``/adare`` hangs, such as the agent when it writes its log. Closing the connection makes the guest open a
    new one, which took up to 23 s when measured.
    """
    if 'windows' in (context.guest_platform or '').lower():
        return
    started = time.monotonic()
    try:
        result = await context.vm.run_command(
            "mount | grep -q ' /adare type cifs' || exit 0; "
            f'sudo ss -K dst {SMB_GATEWAY} dport = 445 > /dev/null; '
            f"timeout {_RECONNECT_SECONDS} sh -c 'until stat -f /adare > /dev/null 2>&1; do sleep 0.5; done'",
            stop_event=context.user_interrupt_event,
        )
    except HypervisorException as e:
        log.warning(f'Could not reconnect the shared folder after the restore: {e}')
        return
    if result.returncode == 0:
        log.info(f"Shared folder answers {time.monotonic() - started:.1f}s after the restore")
    else:
        log.warning(f'The shared folder does not answer {_RECONNECT_SECONDS}s after the restore')


class SMBStrategy(FileTransferStrategy):
    """File transfer via QEMU SLIRP built-in SMB sharing.

    Creates a temp directory with copies of each share's host content,
    configures QEMU to serve it via SLIRP SMB, then mounts it inside
    the guest after boot. Read-write shares are copied back to the host
    during artifact retrieval and cleanup.
    """

    def __init__(self):
        self._smb_dir: Path | None = None
        self._shares: list[dict[str, Any]] = []

    @property
    def setup_description(self) -> str:
        return "Configuring SMB shares"

    @property
    def post_boot_description(self) -> str:
        return "Mounting SMB shares"

    @property
    def retrieval_description(self) -> str:
        return "Verifying SMB shared files"

    async def setup(self, context: Any) -> None:
        """Create shared directory with copies and configure VM for QEMU SLIRP SMB.

        1. Build share list (same as virtiofs)
        2. Create temp dir with copies of each share's host content
        3. Set smb_share_path on VM config so XML builder adds smb= arg
        4. Disable virtiofs (mutually exclusive)

        Uses copytree instead of symlinks because Samba 4.x defaults to
        ``wide links = no``, blocking symlinks whose targets are outside
        the share root. QEMU's auto-generated smb.conf does not override this.

        Args:
            context: ExperimentRunCtx containing directories and VM
        """
        log.info("Using SMB mode for file transfer (QEMU SLIRP SMB)")
        is_windows = 'windows' in context.guest_platform.lower()
        base_mount = 'C:\\adare' if is_windows else '/adare'

        self._shares = build_share_list(context, is_windows, base_mount)

        # Write config.json to run directory
        run_dir = context.experiment_run_directory.path
        config_data = build_config_json(
            is_windows=is_windows,
            file_transfer_mode='smb',
            installation_mode=context.config.installation_mode,
            agent_token=ensure_agent_token(context),
        )
        with open(run_dir / 'config.json', 'w') as f:
            json.dump(config_data, f, indent=2)
        log.debug(f"Wrote config.json to {run_dir / 'config.json'}")

        # Create temp directory with real file copies (not symlinks)
        self.cleanup()  # of the boot before, if it is tried again

        vm_name = context.vm.config.vm_name
        smb_dir = Path(tempfile.mkdtemp(prefix=f'{_PREFIX}{vm_name}_')) / _SHARE
        self._smb_dir = smb_dir
        smb_dir.mkdir()
        staged = {}

        for i, share in enumerate(self._shares, 1):
            tag = share['tag']
            host_path = share['host_path']
            target_path = smb_dir / tag

            # Ensure host path exists
            Path(host_path).mkdir(parents=True, exist_ok=True)

            # Count files/size before copying for diagnostics
            src = Path(host_path)
            file_count = sum(1 for _ in src.rglob('*') if _.is_file())
            log.info(
                f"Copying share {i}/{len(self._shares)} '{tag}': {host_path} -> {target_path} ({file_count} files)"
            )

            shutil.copytree(host_path, target_path, dirs_exist_ok=True)
            log.info(f"Finished copying share '{tag}'")

            if not share.get('readonly', True):
                staged[tag] = {'host_path': str(host_path), 'files': _file_states(target_path)}
        smb_dir.with_name(_STAGED).write_text(json.dumps(staged))

        # Configure VM for SMB (XML builder reads this)
        context.vm.config.smb_share_path = str(smb_dir)
        context.vm.config.virtiofs_enabled = False
        context.vm.config.virtiofs_shares = []
        context.vm._save_vm_config()

        # Store shares on context for post-boot mounting
        context.smb_shares = self._shares

        log.info(f"Configured SMB share directory at {smb_dir} with {len(self._shares)} shares:")
        for share in self._shares:
            rw = "rw" if not share.get('readonly', True) else "ro"
            log.debug(f"  {share['tag']} ({rw}): {share['host_path']} -> {share['guest_mount']}")

    async def post_boot_transfer(self, context: Any) -> None:
        """Mount SMB share inside the guest after boot.

        Linux: ``mount -t cifs //10.0.2.4/qemu /adare``
        Windows: ``net use Z: \\\\10.0.2.4\\qemu`` + junctions

        Falls back to QGA file-by-file transfer if mount fails.

        Args:
            context: ExperimentRunCtx containing VM
        """
        is_windows = 'windows' in context.guest_platform.lower()

        try:
            if is_windows:
                # Services are still starting although guest commands already work
                log.info(f"Waiting {_WINDOWS_SETTLE_SECONDS}s for the guest to settle before the SMB mount...")
                await asyncio.sleep(_WINDOWS_SETTLE_SECONDS)
                await self._mount_smb_windows(context)
            else:
                await self._mount_smb_linux(context)
        except HypervisorException as e:
            # Never let this degrade quietly. QGA moves the same payload orders of
            # magnitude slower and file-by-file, so a silent fallback turns a
            # 1-second mount into a multi-minute transfer that then fails on an
            # unrelated-looking QGA timeout — which is exactly how this defect
            # survived two full verification passes.
            log.warning(
                'SMB mount FAILED - degrading to the much slower QGA file-by-file '
                f'transfer. This is not normal and should be fixed. Cause: {e}'
            )
            if not is_windows:
                log.warning(
                    'Common causes on Linux guests: cifs-utils / mount.cifs missing '
                    'in the image, or the guest has no IPv4 route to the SLIRP SMB '
                    'server at 10.0.2.4 (check that the guest NIC actually came up).'
                )
            await self._fallback_to_qga(context)

    async def retrieve_artifacts(self, context: Any) -> None:
        """Copy guest-written files back to host and verify artifacts.

        Since SMB uses copies (not symlinks), read-write shares must be
        copied back to their original host directories so that artifacts,
        logs, and other guest-written files land where the host expects them.

        Args:
            context: ExperimentRunCtx
        """
        log.info("Retrieving artifacts from SMB shared directory")

        # Copy read-write shares back to their original host directories
        write_back(self._smb_dir)

        run_dir = context.experiment_run_directory.path
        retrieved = []
        missing = []

        # Check artifacts directory
        artifacts_dir = run_dir / 'artifacts'
        if artifacts_dir.exists() and any(artifacts_dir.iterdir()):
            artifact_count = len(list(artifacts_dir.iterdir()))
            retrieved.append(f'artifacts ({artifact_count} items)')
        else:
            missing.append('artifacts')

        # Check log files
        logs_dir = run_dir / 'logs'
        log_files = ['adarevm.log', 'adarevmstartup.log', 'scheduled_task_error.log']

        for log_file in log_files:
            log_path = logs_dir / log_file
            if log_path.exists():
                log_dest = context.experiment_run_directory.log_directory
                if log_dest != logs_dir:
                    import shutil as _shutil

                    _shutil.copy2(log_path, log_dest / log_file)
                    log.debug(f"Copied {log_file} to {log_dest}")
                retrieved.append(log_file)
            else:
                missing.append(log_file)

        if retrieved:
            log.info(f"Found in SMB run share: {', '.join(retrieved)}")
        if missing:
            log.debug(f"Not found in SMB run share (skipped): {', '.join(missing)}")

    def requires_vm_stop_for_retrieval(self) -> bool:
        """SMB does not require VM stop -- artifacts are copied back during retrieval."""
        return False

    def cleanup(self) -> None:
        """Copy back any unwritten read-write shares, then remove the temp directory."""
        # Safety writeback in case retrieve_artifacts() was skipped (e.g. crash)
        write_back(self._smb_dir)
        remove_share(self._smb_dir)
        self._smb_dir = None

    # ---------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------
    async def _mount_smb_linux(self, context: Any) -> None:
        """Mount QEMU SLIRP SMB share on Linux guest."""
        log.info("Mounting SMB share on Linux guest")

        # Create mount point and mount
        mount_cmd = (
            'sudo mkdir -p /adare && '
            f'sudo mount -t cifs //{SMB_GATEWAY}/{SMB_SHARE_NAME} /adare '
            f'-o guest,vers=2.0,uid=0,gid=0,echo_interval={_LINUX_ECHO_SECONDS}'
        )

        # A guest that just booted may not have its network yet: try at once and again until it has
        deadline = time.monotonic() + _LINUX_MOUNT_SECONDS
        while True:
            result = await context.vm.run_command(mount_cmd, stop_event=context.user_interrupt_event)
            if result.returncode == 0:
                break
            if time.monotonic() >= deadline or context.user_interrupt_event.is_set():
                raise HypervisorException(f"Failed to mount SMB share on Linux guest: {result.stderr}")
            log.debug(f"SMB mount not possible yet: {result.stderr}")
            await asyncio.sleep(_MOUNT_RETRY_SECONDS)

        # Verify mount
        verify = await context.vm.run_command(
            'mount | grep cifs',
            stop_event=context.user_interrupt_event,
        )

        if 'cifs' in verify.stdout:
            log.info("SMB share mounted successfully on Linux guest at /adare")
        else:
            raise HypervisorException("SMB mount verification failed: mount not found")

    async def _mount_smb_windows(self, context: Any) -> None:
        """Mount QEMU SLIRP SMB share on Windows guest via net use + junctions."""
        log.info("Mounting SMB share on Windows guest")

        # Enable insecure guest auth (Win10+ blocks by default; QEMU smbd uses guest auth)
        await context.vm.run_command(
            'reg add "HKLM\\SYSTEM\\CurrentControlSet\\Services'
            '\\LanmanWorkstation\\Parameters" '
            '/v AllowInsecureGuestAuth /t REG_DWORD /d 1 /f',
            stop_event=context.user_interrupt_event,
        )
        log.info("Enabled AllowInsecureGuestAuth registry key")

        # Disable SMB signing requirement (Win11 24H2+ enforces by default;
        # QEMU SLIRP SMB doesn't support signing)
        await context.vm.run_command(
            'Set-SmbClientConfiguration -RequireSecuritySignature $false -Force',
            stop_event=context.user_interrupt_event,
        )
        log.info("Disabled SMB client signing requirement")

        # Map network drive
        map_cmd = f'net use Z: \\\\{SMB_GATEWAY}\\{SMB_SHARE_NAME} /persistent:no'
        result = await context.vm.run_command(
            map_cmd,
            stop_event=context.user_interrupt_event,
        )

        if result.returncode != 0:
            raise HypervisorException(f"Failed to map SMB network drive: {result.stderr}")

        # Create base directory and junctions for each subdirectory
        # Use UNC paths directly so junctions work regardless of which user
        # session accesses them (Z: drive is session-scoped)
        junction_cmd = (
            'New-Item -ItemType Directory -Path "C:\\adare" -Force | Out-Null; '
            '$errors = @(); '
            'foreach ($dir in (Get-ChildItem Z:\\ -Directory)) { '
            '  $target = "C:\\adare\\$($dir.Name)"; '
            '  if (-not (Test-Path $target)) { '
            f'    $out = cmd /c mklink /D "$target" "\\\\{SMB_GATEWAY}\\{SMB_SHARE_NAME}\\$($dir.Name)" 2>&1; '
            '    if ($LASTEXITCODE -ne 0) { $errors += "mklink $target failed: $out" } '
            '  } '
            '}; '
            'if ($errors.Count -gt 0) { '
            '  [Console]::Error.WriteLine(($errors -join "; ")); exit 1 '
            '}'
        )

        result = await context.vm.run_command(
            junction_cmd,
            stop_event=context.user_interrupt_event,
        )

        if result.returncode != 0:
            raise HypervisorException(f"Failed to create directory junctions: {result.stderr}")

        # Copy tools locally — Windows CreateProcess cannot execute .exe files
        # through directory junctions that point to SMB/UNC paths.
        # Prepend local paths in config.json so the agent finds local copies first.
        local_copy_cmd = (
            '$localBase = "C:\\adare_local"; '
            'foreach ($name in @("shared", "project_shared")) { '
            '  $src = "C:\\adare\\$name\\tools"; '
            '  $dst = "$localBase\\$name\\tools"; '
            '  if (Test-Path $src) { '
            '    New-Item -ItemType Directory -Path $dst -Force | Out-Null; '
            '    Copy-Item "$src\\*" $dst -Recurse -Force -ErrorAction SilentlyContinue '
            '  } '
            '}; '
            '$cfgPath = "C:\\adare\\run\\config.json"; '
            'if (Test-Path $cfgPath) { '
            '  $cfg = Get-Content $cfgPath | ConvertFrom-Json; '
            '  $localPaths = @("C:\\adare_local\\project_shared\\tools", '
            '                  "C:\\adare_local\\shared\\tools"); '
            '  $cfg.tools_paths = $localPaths + @($cfg.tools_paths); '
            # not Set-Content: it can put a byte-order mark first, and the agent then reads no setting at all
            '  [IO.File]::WriteAllText($cfgPath, ($cfg | ConvertTo-Json -Depth 10)) '
            '}'
        )
        await context.vm.run_command(
            local_copy_cmd,
            stop_event=context.user_interrupt_event,
        )
        log.info("Copied tools locally to C:\\adare_local and updated config.json tools_paths")

        log.info("SMB share mounted successfully on Windows guest at C:\\adare")

    async def _fallback_to_qga(self, context: Any) -> None:
        """Fall back to QGA file-by-file transfer when SMB mount fails."""
        from adare.hypervisor.qemu.file_transfer.qga_strategy import QGAStrategy

        log.warning("Falling back to QGA file transfer strategy")

        # Relabel the progress stage so the UI stops claiming "Mounting SMB shares"
        # for work that is now a QGA upload; otherwise a failure here is reported
        # under a step that already finished.
        stage = getattr(context, 'vm_post_boot_stage', None)
        if stage is not None:
            stage.sub_msg = 'Uploading files via QGA (SMB mount failed)'

        qga = QGAStrategy()
        await qga.setup(context)
        await qga.post_boot_transfer(context)

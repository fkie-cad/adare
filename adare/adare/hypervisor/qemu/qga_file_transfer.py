"""
QGA-based file transfer for QEMU guests.

Transfers files to/from running QEMU guests via QGA guest-file-* operations.
Used on macOS where virtiofsd and libguestfs are unavailable.

QGA Protocol Commands Used:
    guest-file-open   - opens file on guest, returns handle
    guest-file-write  - writes base64 data to handle (chunked)
    guest-file-read   - reads base64 from handle (chunked)
    guest-file-close  - closes handle
    guest-exec        - for mkdir/ls (via existing run_command infrastructure)
"""

import asyncio
import base64
import contextlib
import logging
import shlex
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

from adare.hypervisor.exceptions import HypervisorException
from adare.hypervisor.qemu.powershell import ps_quote

log = logging.getLogger(__name__)

# Retry configuration for QGA operations
QGA_MAX_RETRIES = 3
QGA_INITIAL_BACKOFF = 2.0  # seconds
QGA_BACKOFF_MULTIPLIER = 2.0
QGA_FILE_OP_TIMEOUT = 60  # seconds per operation (up from 30)


class QGAFileTransfer:
    """Transfer files to/from QEMU guest via QGA guest-file-* operations.

    Used on macOS where virtiofsd and libguestfs are unavailable.
    All methods require the VM to be running with QGA responsive.
    Includes retry logic with exponential backoff for resilience against
    transient guest agent unresponsiveness (common right after boot).
    """

    CHUNK_SIZE = 64 * 1024  # 64KB chunks — base64 expands to ~85KB, balanced throughput vs JSON overhead

    # KNOWN LIMITATION — do not try to fix this by tuning the numbers above.
    #
    # On aarch64 Ubuntu/Kubuntu desktop guests, uploads through *libvirt's*
    # guest-agent channel wedge partway: the agent stops answering even libvirt's
    # 5s `guest-sync` ("Guest agent is not responding: guest agent didn't respond
    # to synchronization within '5' seconds"), after which every guest-file-write
    # trips QGA_FILE_OP_TIMEOUT. It fails on the ~2MB tar first, then again on the
    # 61,828-byte wheel that the per-file fallback retries.
    #
    # Measured, so the usual suspects can be ruled out:
    #   * NOT throughput — the identical 61,828-byte guest-file-write completes in
    #     ~1ms (45-53 MB/s) on three of these same disks when written straight to
    #     the QGA unix socket instead of via libvirt.
    #   * NOT the 60s budget — the agent is unresponsive to a 5s sync, so a longer
    #     deadline changes nothing.
    #   * NOT the chunk size — tested at 16KB (~22KB base64) as well as 64KB; both
    #     wedge at the same point.
    #
    # So QGA-via-libvirt is not a dependable bulk transport for these guests, and
    # the real fix is to keep them off this path: ensure the image has
    # cifs-utils/mount.cifs so SMB (~1s for the same payload) is used. The
    # autoinstall templates now install it; images built before that need a rebuild
    # or an `env extend`. See docsrc/source/architecture/file-sharing.rst.

    def __init__(self, vm):
        self.vm = vm
        self.is_windows = 'windows' in vm.guest_os.lower()
        self._tar_available: bool | None = None

    async def _send_qga_with_retry(self, cmd: dict, operation_desc: str, attempts: int = QGA_MAX_RETRIES) -> dict:
        """Send a QGA command with retry and exponential backoff.

        Args:
            cmd: QGA command dictionary
            operation_desc: Human-readable description for log messages
            attempts: 1 for commands that must not be repeated: after a timeout the guest may have
                carried the command out already, and a second read or write would skip or repeat data

        Returns:
            Successful QGA response dictionary

        Raises:
            HypervisorException: If all retries are exhausted
        """
        last_error = ""
        backoff = QGA_INITIAL_BACKOFF

        for attempt in range(1, attempts + 1):
            response = await self.vm._send_qga_command_via_libvirt(cmd, timeout=QGA_FILE_OP_TIMEOUT)

            if 'error' not in response:
                if attempt > 1:
                    log.info(f"QGA {operation_desc} succeeded on attempt {attempt}")
                return response

            last_error = response['error'].get('desc', 'Unknown error')
            error_lower = last_error.lower()

            permanent_errors = ('not found', 'no such file', 'permission denied', 'invalid argument', 'access denied')
            is_permanent = any(pe in error_lower for pe in permanent_errors)

            if attempt < attempts and not is_permanent:
                log.warning(
                    f"QGA {operation_desc} failed (attempt {attempt}/{attempts}): "
                    f"{last_error}, retrying in {backoff:.0f}s..."
                )
                await asyncio.sleep(backoff)
                backoff *= QGA_BACKOFF_MULTIPLIER
            else:
                break

        raise HypervisorException(f"QGA {operation_desc} failed: {last_error}")

    async def _guest_file_open(self, path: str, mode: str = 'r') -> int:
        """Open file on guest via QGA. Returns handle."""
        cmd = {"execute": "guest-file-open", "arguments": {"path": path, "mode": mode}}
        response = await self._send_qga_with_retry(cmd, f"file-open '{path}' (mode={mode})")

        handle = response.get('return')
        if handle is None:
            raise HypervisorException(f"No handle returned for guest-file-open on '{path}'")
        return handle

    async def _guest_file_write(self, handle: int, data: bytes) -> None:
        """Write chunk to open guest file handle; raises unless all of it was written."""
        encoded = base64.b64encode(data).decode('ascii')
        cmd = {"execute": "guest-file-write", "arguments": {"handle": handle, "buf-b64": encoded}}
        response = await self._send_qga_with_retry(cmd, f"file-write (handle={handle}, {len(data)} bytes)", attempts=1)
        written = response.get('return', {}).get('count', 0)
        if written != len(data):
            raise HypervisorException(f"Guest wrote {written} of {len(data)} bytes (handle={handle})")

    async def _guest_file_read(self, handle: int, count: int) -> tuple[bytes, bool]:
        """Read chunk from open guest file handle."""
        cmd = {"execute": "guest-file-read", "arguments": {"handle": handle, "count": count}}
        response = await self._send_qga_with_retry(cmd, f"file-read (handle={handle}, {count} bytes)", attempts=1)

        result = response.get('return', {})
        encoded = result.get('buf-b64', '')
        eof = result.get('eof', False)
        data = base64.b64decode(encoded) if encoded else b''
        if len(data) != result.get('count', len(data)) or not (data or eof):
            raise HypervisorException(f"Incomplete guest-file-read reply ({len(data)} bytes, handle={handle})")
        return data, eof

    async def _guest_file_close(self, handle: int) -> None:
        """Close guest file handle."""
        cmd = {"execute": "guest-file-close", "arguments": {"handle": handle}}
        try:
            await self._send_qga_with_retry(cmd, f"file-close (handle={handle})")
        except HypervisorException as e:
            log.warning(f"Failed to close guest file handle {handle}: {e}")

    async def mkdir_p(self, guest_path: str) -> None:
        """Create directory tree on guest via guest-exec.

        Args:
            guest_path: Directory path to create on guest
        """
        if self.is_windows:
            cmd = f'New-Item -ItemType Directory -Path {ps_quote(guest_path)} -Force | Out-Null'
        else:
            quoted = shlex.quote(guest_path)
            cmd = f"sudo mkdir -p {quoted} && sudo chmod 755 {quoted}"

        result = await self.vm.run_command(cmd, silent=True)
        if result.returncode != 0:
            raise HypervisorException(f"Failed to create directory '{guest_path}' on guest: {result.stderr}")

    async def upload_file(self, host_path: Path, guest_path: str) -> None:
        """Upload single file from host to guest.

        Reads host file, opens guest file for writing, writes in chunks, closes.
        If a chunk write fails, closes the handle and retries the entire file
        upload from scratch (the old handle is unusable after a timeout).

        Args:
            host_path: Path on host to read from
            guest_path: Path on guest to write to

        Raises:
            HypervisorException: If transfer fails after all retries
        """
        if not host_path.exists():
            raise HypervisorException(f"Source file not found: {host_path}")

        file_size = host_path.stat().st_size
        log.debug(f"Uploading {host_path.name} ({file_size} bytes) -> {guest_path}")

        last_error = None
        for attempt in range(1, QGA_MAX_RETRIES + 1):
            handle = None
            try:
                handle = await self._guest_file_open(guest_path, mode='wb')
                t0 = time.monotonic()
                with open(host_path, 'rb') as f:
                    bytes_written = 0
                    while True:
                        chunk = f.read(self.CHUNK_SIZE)
                        if not chunk:
                            break
                        await self._guest_file_write(handle, chunk)
                        bytes_written += len(chunk)

                # The guest buffers writes: only a successful close says that all of it is on its disk
                await self._send_qga_with_retry(
                    {"execute": "guest-file-close", "arguments": {"handle": handle}}, "file-close", attempts=1
                )
                elapsed = time.monotonic() - t0
                if elapsed > 0 and bytes_written > 0:
                    throughput_kb = (bytes_written / 1024) / elapsed
                    log.info(
                        f"Uploaded {host_path.name}: {bytes_written} bytes in {elapsed:.1f}s ({throughput_kb:.0f} KB/s)"
                    )
                return  # success

            except HypervisorException as e:
                last_error = e
                log.warning(f"Upload of {host_path.name} failed on attempt {attempt}/{QGA_MAX_RETRIES}: {e}")
                # Try to close the broken handle (best-effort)
                if handle is not None:
                    with contextlib.suppress(HypervisorException):
                        await self._guest_file_close(handle)

                if attempt < QGA_MAX_RETRIES:
                    backoff = QGA_INITIAL_BACKOFF * (QGA_BACKOFF_MULTIPLIER ** (attempt - 1))
                    log.info(f"Retrying upload of {host_path.name} in {backoff:.0f}s...")
                    await asyncio.sleep(backoff)

        raise HypervisorException(f"Failed to upload {host_path.name} after {QGA_MAX_RETRIES} attempts: {last_error}")

    async def upload_directory(self, host_path: Path, guest_path: str) -> None:
        """Recursively upload directory from host to guest.

        Creates directory structure on guest, then uploads each file.

        Args:
            host_path: Directory on host to upload
            guest_path: Destination directory on guest
        """
        if not host_path.is_dir():
            raise HypervisorException(f"Source directory not found: {host_path}")

        await self.mkdir_p(guest_path)

        for item in sorted(host_path.rglob('*')):
            relative = item.relative_to(host_path)

            if self.is_windows:
                dest = f"{guest_path}\\{str(relative).replace('/', '\\')}"
            else:
                dest = f"{guest_path}/{relative}"

            if item.is_dir():
                await self.mkdir_p(dest)
            elif item.is_file():
                # Ensure parent exists
                parent = str(PureWindowsPath(dest).parent) if self.is_windows else str(PurePosixPath(dest).parent)
                await self.mkdir_p(parent)
                await self.upload_file(item, dest)

    async def download_file(self, guest_path: str, host_path: Path) -> None:
        """Download single file from guest to host.

        Opens guest file for reading, reads in chunks, writes to host. If a read fails, the whole
        file is read again with a new handle; no truncated host file is left behind.

        Args:
            guest_path: Path on guest to read from
            host_path: Path on host to write to

        Raises:
            HypervisorException: If transfer fails
        """
        host_path.parent.mkdir(parents=True, exist_ok=True)

        for attempt in range(1, QGA_MAX_RETRIES + 1):
            handle = await self._guest_file_open(guest_path, mode='rb')
            try:
                with open(host_path, 'wb') as f:
                    eof = False
                    while not eof:
                        data, eof = await self._guest_file_read(handle, self.CHUNK_SIZE)
                        f.write(data)
                log.debug(f"Downloaded {guest_path} -> {host_path} ({host_path.stat().st_size} bytes)")
                return
            except HypervisorException as e:
                host_path.unlink(missing_ok=True)
                if attempt == QGA_MAX_RETRIES:
                    raise
                log.warning(f"Download of {guest_path} failed on attempt {attempt}/{QGA_MAX_RETRIES}: {e}")
            finally:
                await self._guest_file_close(handle)
            await asyncio.sleep(QGA_INITIAL_BACKOFF * QGA_BACKOFF_MULTIPLIER ** (attempt - 1))

    async def download_directory(self, guest_path: str, host_path: Path) -> None:
        """Download directory from guest to host.

        Lists guest directory contents via guest-exec, then recursively downloads.

        Args:
            guest_path: Directory on guest to download
            host_path: Destination directory on host
        """
        host_path.mkdir(parents=True, exist_ok=True)

        # List directory contents on guest
        if self.is_windows:
            cmd = (
                f'Get-ChildItem -LiteralPath {ps_quote(guest_path)} -Recurse -File '
                f'| ForEach-Object {{ $_.FullName.Substring({len(guest_path) + 1}) }}'
            )
        else:
            cmd = f"find {shlex.quote(guest_path)} -type f -printf '%P\\n'"

        result = await self.vm.run_command(cmd, silent=True)
        if result.returncode != 0:
            log.warning(f"Failed to list guest directory '{guest_path}': {result.stderr}")
            return

        # Download each file
        for relative_path in result.stdout.strip().split('\n'):
            relative_path = relative_path.strip()
            if not relative_path:
                continue

            guest_file = f"{guest_path}\\{relative_path}" if self.is_windows else f"{guest_path}/{relative_path}"

            host_file = host_path / relative_path.replace('\\', '/')
            host_file.parent.mkdir(parents=True, exist_ok=True)

            try:
                await self.download_file(guest_file, host_file)
            except HypervisorException as e:
                log.warning(f"Failed to download {guest_file}: {e}")

    async def _check_tar_available(self) -> bool:
        """Check if tar is available on the guest. Result is cached."""
        if self._tar_available is not None:
            return self._tar_available

        cmd = 'where tar.exe' if self.is_windows else 'which tar'

        result = await self.vm.run_command(cmd, silent=True)
        self._tar_available = result.returncode == 0
        if self._tar_available:
            log.debug("tar is available on guest")
        else:
            log.debug("tar is not available on guest, will use file-by-file transfer")
        return self._tar_available

    async def upload_tar(self, manifest: list[dict], guest_base: str) -> None:
        """Pack manifest items into a tar.gz, upload single file, extract on guest.

        Args:
            manifest: List of dicts with 'source' and 'dest' keys
            guest_base: Base directory on guest (e.g. '/adare' or 'C:\\adare')

        Raises:
            HypervisorException: If upload or extraction fails
            tarfile.TarError: If tar creation fails on host
            OSError: If temp file operations fail on host
        """
        guest_tar = 'C:\\Windows\\Temp\\adare_transfer.tar.gz' if self.is_windows else '/tmp/adare_transfer.tar.gz'

        tmp_tar_path = None
        try:
            # Create tar.gz on host
            with tempfile.NamedTemporaryFile(suffix='.tar.gz', delete=False) as tmp:
                tmp_tar_path = Path(tmp.name)

            with tarfile.open(tmp_tar_path, 'w:gz') as tar:
                for item in manifest:
                    source = Path(item['source'])
                    dest_relative = item['dest']
                    if source.is_dir() or source.is_file():
                        tar.add(str(source), arcname=dest_relative)
                    else:
                        log.warning(f"Skipping missing manifest item: {source}")

            tar_size = tmp_tar_path.stat().st_size
            log.info(f"Created tar.gz ({tar_size} bytes) for {len(manifest)} manifest items")

            # Upload single tar file to guest
            await self.upload_file(tmp_tar_path, guest_tar)

            # Extract on guest
            if self.is_windows:
                archive = ps_quote(guest_tar)
                extract_cmd = (
                    f'tar.exe -xzf {archive} -C {ps_quote(guest_base)}; $code = $LASTEXITCODE; '
                    f'Remove-Item {archive}; exit $code'
                )
            else:
                extract_cmd = f"sudo tar xzf '{guest_tar}' -C {shlex.quote(guest_base)} && rm '{guest_tar}'"

            result = await self.vm.run_command(extract_cmd, silent=True)
            if result.returncode != 0:
                raise HypervisorException(f"Tar extraction failed on guest (rc={result.returncode}): {result.stderr}")

            log.info("Tar-based bulk transfer completed successfully")

        finally:
            if tmp_tar_path and tmp_tar_path.exists():
                tmp_tar_path.unlink()

    async def file_exists(self, guest_path: str) -> bool:
        """Check if path exists on guest via guest-exec.

        Args:
            guest_path: Path to check on guest

        Returns:
            True if path exists
        """
        if self.is_windows:
            cmd = f'if (Test-Path -LiteralPath {ps_quote(guest_path)}) {{ echo "EXISTS" }} else {{ echo "MISSING" }}'
        else:
            cmd = f"test -e {shlex.quote(guest_path)} && echo EXISTS || echo MISSING"

        result = await self.vm.run_command(cmd, silent=True)
        return 'EXISTS' in result.stdout

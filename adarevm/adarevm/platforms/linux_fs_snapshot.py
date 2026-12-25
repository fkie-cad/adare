"""
Linux filesystem snapshot collection using find command.

This module provides snapshot capabilities for Linux filesystems, paralleling
the Windows MFT reader. It uses the find command to collect file metadata
including all 3 Linux timestamps (mtime, atime, ctime).
"""

import json
import logging
import subprocess
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 600.0  # seconds


class LinuxFSSnapshotException(Exception):
    """Base exception for Linux filesystem snapshot errors."""

    pass


class LinuxFSSnapshot:
    """
    Linux filesystem snapshot collector.

    Collects file metadata using the find command, excluding virtual filesystems
    that aren't relevant for forensic analysis.
    """

    # Virtual/kernel filesystems to exclude
    EXCLUDED_PATHS = ['/proc', '/sys', '/dev', '/run']

    @staticmethod
    def get_snapshot(root_path: str = '/', timeout: float = DEFAULT_TIMEOUT) -> dict[str, dict[str, Any]]:
        """
        Get filesystem snapshot using find command.

        Args:
            root_path: Root directory to scan (default: '/')
            timeout: Seconds until the scan is given up

        Returns:
            Dict mapping file paths to metadata in common format:
            {
              "/path/to/file": {
                "size": 1024,
                "mtime": 1234567890.0,
                "timestamps": {
                  "modified": 1234567890.0,
                  "accessed": 1234567890.0,
                  "changed": 1234567890.0
                }
              }
            }

        Raises:
            LinuxFSSnapshotException: If snapshot collection fails
        """
        return LinuxFSSnapshot.collect(root_path, timeout)[0]

    @staticmethod
    def collect(root_path: str = '/', timeout: float = DEFAULT_TIMEOUT) -> tuple[dict[str, dict[str, Any]], int]:
        """Like ``get_snapshot``, with the number of entries that could not be read as second value."""
        cmd = LinuxFSSnapshot._build_find_command(root_path)
        log.debug(f"Executing command: {cmd}")
        try:
            result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            msg = f"Snapshot collection timed out after {e.timeout} seconds"
            log.error(msg)
            raise LinuxFSSnapshotException(msg) from e
        except (OSError, subprocess.SubprocessError) as e:
            msg = f"Failed to execute find command: {e}"
            log.error(msg)
            raise LinuxFSSnapshotException(msg) from e

        # Return code 1 is normal (some permission denied errors)
        if result.returncode not in (0, 1):
            log.warning(f"Find command returned code {result.returncode}")

        files = {}
        skipped = 0
        for entry in result.stdout.split(b'\0'):
            if not entry:
                continue
            try:
                path, mtime, atime, ctime, size = LinuxFSSnapshot._parse_entry(entry)
            except ValueError as e:
                skipped += 1
                if skipped <= 10:  # Only log first 10 errors
                    log.warning(f"Failed to parse entry: {e}")
                continue
            files[path] = {
                'size': size,
                'mtime': mtime,
                'timestamps': {'modified': mtime, 'accessed': atime, 'changed': ctime},
            }

        log.info(f"Linux snapshot complete: {len(files)} files collected")
        if skipped:
            log.warning(f"Skipped {skipped} files due to parsing errors")
        return files, skipped

    @staticmethod
    def _build_find_command(root_path: str = '/') -> list[str]:
        """The find command that lists all regular files outside the virtual filesystems.

        One entry is ``mtime|atime|ctime|size|path`` and ends with a NUL byte: a path may contain
        any other character, so it comes last and nothing else can end an entry.
        """
        excludes: list[str] = []
        for path in LinuxFSSnapshot.EXCLUDED_PATHS:
            excludes += ['-o', '-path', path] if excludes else ['-path', path]
        listing = ['-type', 'f', '-printf', '%T@|%A@|%C@|%s|%p\\0']
        return ['find', root_path, '(', *excludes, ')', '-prune', '-o', *listing]

    @staticmethod
    def _parse_entry(entry: bytes) -> tuple[str, float, float, float, int]:
        """
        Parse one entry of the find output into (path, mtime, atime, ctime, size).

        Bytes of a path that are not UTF-8 are written as ``\\xNN``.

        Raises:
            ValueError: If the format is invalid
        """
        parts = entry.split(b'|', 4)
        if len(parts) != 5:
            raise ValueError(f"Expected 5 fields, got {len(parts)}: {entry[:100]!r}")
        try:
            mtime, atime, ctime = (float(value) for value in parts[:3])
            size = int(parts[3])
        except ValueError as e:
            raise ValueError(f"Failed to parse numeric fields: {e}") from e
        return parts[4].decode('utf-8', errors='backslashreplace'), mtime, atime, ctime, size


# Convenience function for command-line execution
def main():
    """Command-line interface for testing."""
    import sys

    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')

    try:
        result = LinuxFSSnapshot.get_snapshot()
        print(json.dumps(result, indent=None))
    except LinuxFSSnapshotException as e:
        log.error(f"Snapshot failed: {e}")
        sys.exit(1)


if __name__ == '__main__':
    main()

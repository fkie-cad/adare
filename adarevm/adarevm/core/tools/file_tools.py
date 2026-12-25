"""
File tool methods for AdareVMServer.

Provides file transfer (chunked pull) and filesystem snapshot capabilities
for the VM guest agent.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import platform
import stat
import time as time_module
from pathlib import Path
from typing import Any

from adarelib.websocket.protocol import EventType

log = logging.getLogger(__name__)


def _read_file_chunk(guest_path: str, chunk_index: int, chunk_size: int) -> dict[str, Any]:
    """One chunk of a file as the tool result, or an error result."""
    file_path = Path(guest_path)
    if not file_path.exists():
        return {"status": "error", "error": f"File not found: {guest_path}"}
    if file_path.is_dir():
        return {
            "status": "error",
            "error": f"Path is a directory: {guest_path}. Use hypervisor mode for directories.",
            "is_directory": True,
        }

    file_stat = file_path.stat()
    # Empty artifacts are legitimate evidence (a parser that exits cleanly writes nothing to
    # stderr), so an empty file is served as a single empty chunk, not as zero chunks.
    total_chunks = max(1, (file_stat.st_size + chunk_size - 1) // chunk_size)
    if chunk_index >= total_chunks:
        return {"status": "error", "error": f"Chunk index {chunk_index} out of range (total: {total_chunks})"}

    with open(file_path, 'rb') as f:
        f.seek(chunk_index * chunk_size)
        chunk_data = f.read(chunk_size)

    result: dict[str, Any] = {
        "status": "success",
        "chunk_index": chunk_index,
        "total_chunks": total_chunks,
        "chunk_data": base64.b64encode(chunk_data).decode('utf-8'),
        "file_size": file_stat.st_size,
        "is_directory": False,
    }
    if chunk_index == 0:  # metadata only in the first chunk
        result["file_metadata"] = {
            "filename": file_path.name,
            "permissions": oct(stat.S_IMODE(file_stat.st_mode)),
            "modified_time": file_stat.st_mtime,
            "is_symlink": file_path.is_symlink(),
        }
    return result


class FileToolsMixin:
    """Mixin providing file-related tool methods."""

    async def _pull_file_chunk(self, websocket, guest_path: str, chunk_index: int, chunk_size: int = 1048576):
        """
        Read and send a file chunk from guest to host.

        Args:
            websocket: Client websocket connection
            guest_path: Path to file on guest
            chunk_index: Zero-based chunk index
            chunk_size: Bytes per chunk (default 1MB)

        Returns:
            Dict with chunk data, metadata, and progress info
        """
        try:
            result = await asyncio.to_thread(_read_file_chunk, guest_path, chunk_index, chunk_size)
            if result["status"] == "success":
                total_chunks = result["total_chunks"]
                await self.send_event(
                    websocket,
                    EventType.PROGRESS,
                    {
                        "operation": "file_transfer",
                        "file_path": str(guest_path),
                        "bytes_transferred": min((chunk_index + 1) * chunk_size, result["file_size"]),
                        "total_bytes": result["file_size"],
                        "chunk_index": chunk_index,
                        "total_chunks": total_chunks,
                        "percent_complete": ((chunk_index + 1) / total_chunks) * 100,
                    },
                )
            return result

        except PermissionError as e:
            log.error(f"Permission denied reading {guest_path}: {e}")
            return {"status": "error", "error": f"Permission denied: {e}"}
        except OSError as e:
            log.error(f"OS error reading {guest_path}: {e}")
            return {"status": "error", "error": f"OS error: {e}"}
        except Exception as e:
            log.error(f"Unexpected error in pull_file_chunk: {e}", exc_info=True)
            return {"status": "error", "error": str(e)}

    async def _get_filesystem_snapshot(self, websocket, root_path: str = '/', timeout: float = 600.0):
        """
        Get filesystem snapshot directly without shelling out to Python.

        Captures file metadata using platform-specific approaches:
        - Windows: MFT reader for NTFS timestamps
        - Linux: find command via LinuxFSSnapshot

        Args:
            root_path: Root directory to scan (default: '/')
            timeout: Seconds until a Linux scan is given up (default: 600); the MFT is read in one go

        Returns:
            Dict with snapshot data or error
        """
        platform_name = platform.system().lower()
        collection_start = time_module.time()
        skipped = 0

        log.info(f"Starting filesystem snapshot from {root_path} on {platform_name}")

        try:
            await self.send_event(
                websocket, EventType.LOG, {"message": f"Starting filesystem snapshot from {root_path}"}
            )

            if platform_name == 'windows':
                from adarevm.platforms.mft_reader import MFTReader, MFTReaderException

                try:
                    snapshot_data = await asyncio.to_thread(
                        MFTReader.get_mft_snapshot, volume='C:', root_path=root_path
                    )
                except MFTReaderException as e:
                    log.error(f"MFT snapshot failed: {e}")
                    await self.send_event(websocket, EventType.ERROR, {"message": f"MFT snapshot failed: {e}"})
                    return {"status": "error", "message": str(e)}

            elif platform_name == 'linux':
                from adarevm.platforms.linux_fs_snapshot import LinuxFSSnapshot, LinuxFSSnapshotException

                try:
                    snapshot_data, skipped = await asyncio.to_thread(
                        LinuxFSSnapshot.collect, root_path=root_path, timeout=timeout
                    )
                except LinuxFSSnapshotException as e:
                    log.error(f"Linux filesystem snapshot failed: {e}")
                    await self.send_event(websocket, EventType.ERROR, {"message": f"Filesystem snapshot failed: {e}"})
                    return {"status": "error", "message": str(e)}
            else:
                error_msg = f"Unsupported platform: {platform_name}"
                log.error(error_msg)
                return {"status": "error", "message": error_msg}

            collection_time = time_module.time() - collection_start

            log.info(f"Filesystem snapshot complete: {len(snapshot_data)} files in {collection_time:.2f}s")

            await self.send_event(
                websocket,
                EventType.LOG,
                {"message": f"Snapshot complete: {len(snapshot_data)} files in {collection_time:.2f}s"},
            )

            return {
                "status": "success",
                "snapshot": snapshot_data,
                "file_count": len(snapshot_data),
                "skipped_count": skipped,
                "collection_time": collection_time,
            }

        except ImportError as e:
            error_msg = f"Snapshot module not available: {e}"
            log.error(error_msg)
            await self.send_event(websocket, EventType.ERROR, {"message": error_msg})
            return {"status": "error", "message": error_msg}

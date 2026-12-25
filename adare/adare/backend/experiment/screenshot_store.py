"""Write run screenshots to disk, store repeated frames once and shrink them in the background.

Screenshots arrive as PNGs encoded quickly by the guest agent (Pillow's default
level 6) or the host QMP path (level 1). Re-encoding at zlib level 9 keeps every
pixel and cuts the file by roughly 25-50%, but costs about 1 s of CPU per 1080p
frame. Doing that inline would add that time to every action, so
:func:`store_screenshot` writes the original bytes at once (the file is valid
immediately, also if the process dies) and a worker thread re-encodes it and
swaps it in atomically, only when the result is smaller.

A run captures a frame after every action, before every search and at every
``wait_until`` check. While nothing moves on screen these frames are identical, so
a frame that was already stored in the same folder becomes a hard link to the first
one: every capture keeps its own file name, the bytes exist once and are recompressed
once. Because names can share one file, a screenshot is only ever replaced, never
rewritten in place. Where hard links do not work, the bytes are written again.

``ADARE_SCREENSHOT_PNG_LEVEL`` picks the zlib level (0-9, default 9);
``off`` keeps the bytes exactly as captured.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import threading
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

log = logging.getLogger(__name__)

ENV_VAR = 'ADARE_SCREENSHOT_PNG_LEVEL'
DEFAULT_LEVEL = 9
_WORKERS = 2
_REMEMBERED_FRAMES = 512  # oldest are forgotten first; a forgotten frame is simply stored again


@dataclass
class _Frame:
    """A stored frame and the names that link to it."""

    path: Path
    size: int
    settled: bool = False  # recompression is over (or off): the file is not replaced any more
    links: list[Path] = field(default_factory=list)  # to be re-linked once recompression ends


_lock = threading.Lock()
_frames: OrderedDict[tuple[Path, bytes], _Frame] = OrderedDict()
_executor: ThreadPoolExecutor | None = None
_pending: set[Future] = set()


def png_level() -> int | None:
    """zlib level for recompression, or None when recompression is off."""
    raw = os.environ.get(ENV_VAR, '').strip().lower()
    if not raw:
        return DEFAULT_LEVEL
    if raw in ('off', 'none', 'false', 'no'):
        return None
    try:
        level = int(raw)
    except ValueError:
        level = -1
    if 0 <= level <= 9:
        return level
    log.warning(f"{ENV_VAR}={raw!r} is not 0-9 or 'off'; using level {DEFAULT_LEVEL}")
    return DEFAULT_LEVEL


def recompress_png(path: Path, level: int) -> bool:
    """Re-encode the PNG at ``path`` losslessly at ``level``; replace it only if smaller.

    Returns True when the file was replaced. Pixels, mode and ICC profile are kept.
    """
    tmp = path.with_name(f".{path.name}.recompress.tmp")
    try:
        original_size = path.stat().st_size
        with Image.open(path) as img:
            if img.format != 'PNG':
                return False
            img.load()
            save_kwargs: dict = {'compress_level': level}
            if img.info.get('icc_profile'):
                save_kwargs['icc_profile'] = img.info['icc_profile']
            img.save(tmp, format='PNG', **save_kwargs)
        if tmp.stat().st_size >= original_size:
            tmp.unlink()
            return False
        os.replace(tmp, path)
        return True
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        log.warning(f"Screenshot recompression skipped for {path} (original kept): {exc}")
        tmp.unlink(missing_ok=True)
        return False


def _submit(frame: _Frame, level: int) -> None:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix='png-recompress')
        future = _executor.submit(_recompress_frame, frame, level)
        _pending.add(future)
    future.add_done_callback(_discard)


def _recompress_frame(frame: _Frame, level: int) -> None:
    """Recompress a frame, then point the names that linked to the old file at the new one."""
    replaced = recompress_png(frame.path, level)
    with _lock:
        frame.settled = True
        links, frame.links = frame.links, []
        if replaced:
            with contextlib.suppress(OSError):
                frame.size = frame.path.stat().st_size
            for link in links:
                _relink(frame.path, link)


def _relink(source: Path, link: Path) -> None:
    """Replace ``link`` with a hard link to ``source``; on failure ``link`` keeps its own copy."""
    tmp = link.with_name(f".{link.name}.link.tmp")
    try:
        os.link(source, tmp)
        os.replace(tmp, link)
    except OSError as exc:
        log.debug(f"Screenshot {link} keeps its own copy: {exc}")
        tmp.unlink(missing_ok=True)


def _link_known_frame(key: tuple[Path, bytes], path: Path) -> bool:
    """Store ``path`` as a link to an identical frame of the same folder, if there is one."""
    with _lock:
        frame = _frames.get(key)
        if frame is None:
            return False
        try:
            # The first copy must still be what was stored: a run can be pruned or its files edited
            if frame.settled and frame.path.stat().st_size != frame.size:
                raise OSError(f'{frame.path} was changed')
            os.link(frame.path, path)
        except OSError as exc:
            log.debug(f"Screenshot {path} is stored as its own file: {exc}")
            del _frames[key]
            return False
        if not frame.settled:
            frame.links.append(path)
        _frames.move_to_end(key)
        return True


def _discard(future: Future) -> None:
    with _lock:
        _pending.discard(future)


def store_screenshot(path: Path, png_bytes: bytes) -> None:
    """Store ``png_bytes`` at ``path`` now (as a link if the folder has this frame); schedule recompression.

    Raises OSError when the write itself fails (as a plain write would).
    """
    path.unlink(missing_ok=True)  # it may share its file with other frames
    key = (path.parent, hashlib.sha256(png_bytes).digest())
    if _link_known_frame(key, path):
        return
    path.write_bytes(png_bytes)
    level = png_level()
    frame = _Frame(path, len(png_bytes), settled=level is None)
    with _lock:
        _frames[key] = frame
        while len(_frames) > _REMEMBERED_FRAMES:
            _frames.popitem(last=False)
    if level is not None:
        _submit(frame, level)


def wait_for_pending(timeout: float | None = None) -> int:
    """Block until queued recompressions finish; returns how many are still running."""
    with _lock:
        pending = set(_pending)
    if not pending:
        return 0
    _, not_done = wait(pending, timeout=timeout)
    return len(not_done)

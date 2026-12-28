"""Windows registry hive files, read only: base block, transaction log replay, keys and values.

Windows writes changed registry data to the logs (``SOFTWARE.LOG1``, ``.LOG2``) first and to the hive
file itself later, so after an unclean shutdown the hive alone is out of date. :func:`replay` applies
the log entries that continue it.

Format: Maxim Suhanov, "Windows registry file format specification". Adapted from the hive reader of
the qemufile project. The bytes come from a guest: every offset is checked, damage raises
:class:`HiveError`.
"""

from __future__ import annotations

import struct
from collections.abc import Iterator
from dataclasses import dataclass

BINS = 0x1000  # the hive bins start here; a cell index is an offset into them
LOG_ENTRIES = 0x200
ENTRY_HEADER = 40
SEGMENT = 16344  # data of a value above this size is split
NO_CELL = 0xFFFFFFFF
_NAME_IS_ASCII = 0x20
_MASK = 0xFFFFFFFF

TYPE_NAMES = {
    0: 'REG_NONE',
    1: 'REG_SZ',
    2: 'REG_EXPAND_SZ',
    3: 'REG_BINARY',
    4: 'REG_DWORD',
    5: 'REG_DWORD_BIG_ENDIAN',
    6: 'REG_LINK',
    7: 'REG_MULTI_SZ',
    8: 'REG_RESOURCE_LIST',
    9: 'REG_FULL_RESOURCE_DESCRIPTOR',
    10: 'REG_RESOURCE_REQUIREMENTS_LIST',
    11: 'REG_QWORD',
}


class HiveError(ValueError):
    """The bytes are not a hive, or it is damaged at the place that was asked for."""


def _rotate(x: int, n: int) -> int:
    return ((x << n) | (x >> (32 - n))) & _MASK


def marvin32(data: bytes, seed: int = 0x82EF4D887A4E55C5) -> int:
    """Marvin32 with the seed of the registry, as the 64-bit number that log entries store."""
    low, high = seed & _MASK, seed >> 32

    def mix(low: int, high: int) -> tuple[int, int]:
        high ^= low
        low = (_rotate(low, 20) + high) & _MASK
        high = _rotate(high, 9) ^ low
        low = (_rotate(low, 27) + high) & _MASK
        return low, _rotate(high, 19)

    whole = len(data) // 4
    for (word,) in struct.iter_unpack('<I', data[: 4 * whole]):
        low, high = mix((low + word) & _MASK, high)
    rest = data[4 * whole :]
    last = int.from_bytes(rest, 'little') | 0x80 << (8 * len(rest))
    low, high = mix((low + last) & _MASK, high)
    low, high = mix(low, high)
    return high << 32 | low


@dataclass(frozen=True)
class BaseBlock:
    sequence1: int
    sequence2: int
    version: tuple[int, int]
    root: int
    bins_size: int

    @classmethod
    def of(cls, data: bytes | bytearray) -> BaseBlock:
        if len(data) < LOG_ENTRIES or data[:4] != b'regf':
            raise HiveError('not a registry hive')
        sequence1, sequence2 = struct.unpack_from('<II', data, 4)
        major, minor = struct.unpack_from('<II', data, 0x14)
        root, bins_size = struct.unpack_from('<II', data, 0x24)
        return cls(sequence1, sequence2, (major, minor), root, bins_size)

    @property
    def dirty(self) -> bool:
        return self.sequence1 != self.sequence2


@dataclass(frozen=True)
class _LogEntry:
    sequence: int
    bins_size: int
    pages: list[tuple[int, bytes]]  # (offset into the bins, content)


def log_entries(log: bytes) -> Iterator[_LogEntry]:
    """The entries of a log file up to the first one that is torn, stale or not there."""
    at = LOG_ENTRIES
    while log[at : at + 4] == b'HvLE' and at + ENTRY_HEADER <= len(log):
        size, _flags, sequence, bins_size, count = struct.unpack_from('<IIIII', log, at + 4)
        body_hash, header_hash = struct.unpack_from('<QQ', log, at + 24)
        content = at + ENTRY_HEADER + 8 * count
        if size % 512 or at + size > len(log) or content > at + size:
            return
        if marvin32(log[at : at + 32]) != header_hash or marvin32(log[at + ENTRY_HEADER : at + size]) != body_hash:
            return
        pages = []
        for offset, length in struct.iter_unpack('<II', log[at + ENTRY_HEADER : content]):
            pages.append((offset, log[content : content + length]))
            content += length
        if content > at + size:
            return
        yield _LogEntry(sequence, bins_size, pages)
        at += size


def replay(hive: bytes, logs: list[bytes]) -> tuple[bytes | bytearray, int]:
    """The hive with the log entries that continue it, and how many there were (0: it was up to date)."""
    base = BaseBlock.of(hive)
    if not base.dirty or base.version < (1, 5):  # older logs have another format
        return hive, 0
    entries: dict[int, _LogEntry] = {}
    for log in logs:
        if log[:4] == b'regf':
            for entry in log_entries(log):
                entries.setdefault(entry.sequence, entry)
    current = bytearray(hive)
    applied = 0
    while (next_entry := entries.get(base.sequence2 + applied)) is not None:
        for offset, page in next_entry.pages:
            end = BINS + offset + len(page)
            if end > BINS + next_entry.bins_size:
                raise HiveError('log entry writes beyond the hive')
            current.extend(bytes(max(0, end - len(current))))
            current[BINS + offset : end] = page
        struct.pack_into('<I', current, 0x28, next_entry.bins_size)
        applied += 1
    return current, applied


@dataclass(frozen=True)
class Key:
    name: str
    subkeys: int  # cell of the subkey list
    subkey_count: int
    values: int  # cell of the value list
    value_count: int


@dataclass(frozen=True)
class Value:
    name: str
    type: int
    data: bytes

    @property
    def type_name(self) -> str:
        return TYPE_NAMES.get(self.type, f'UNKNOWN_TYPE_{self.type}')

    @property
    def typed(self) -> int | str | bytes | list[str]:
        """The data as ``winreg`` returns it."""
        if self.type in (1, 2):
            return self.data.decode('utf-16-le', 'replace').split('\0')[0]
        if self.type == 7:
            return [s for s in self.data.decode('utf-16-le', 'replace').split('\0') if s]
        if self.type in (4, 11):
            return int.from_bytes(self.data, 'little')
        return self.data


class Hive:
    """Keys and values of a hive (already replayed, if it was dirty)."""

    def __init__(self, data: bytes | bytearray):
        self._data = data
        self._base = BaseBlock.of(data)
        self._end = min(BINS + self._base.bins_size, len(data))

    def _cell(self, index: int, signature: bytes = b'') -> memoryview:
        start = BINS + index
        if start + 8 > self._end:
            raise HiveError(f'cell {index:#x} is outside the hive')
        size = -struct.unpack_from('<i', self._data, start)[0]
        if size < 8 or start + size > self._end:
            raise HiveError(f'cell {index:#x} is free or damaged')
        body = memoryview(self._data)[start + 4 : start + size]
        if signature and bytes(body[:2]) != signature:
            raise HiveError(f'cell {index:#x} is not a {signature.decode()} cell')
        return body

    @staticmethod
    def _name(cell: memoryview, at: int, length: int, ascii_name: bool) -> str:
        if at + length > len(cell):
            raise HiveError('name longer than its cell')
        return bytes(cell[at : at + length]).decode('latin-1' if ascii_name else 'utf-16-le', 'replace')

    @staticmethod
    def _numbers(cell: memoryview, at: int, count: int, step: int = 4) -> list[int]:
        if at + step * count > len(cell):
            raise HiveError('list longer than its cell')
        return [struct.unpack_from('<I', cell, at + step * i)[0] for i in range(count)]

    def _key(self, index: int) -> Key:
        cell = self._cell(index, b'nk')
        if len(cell) < 76:
            raise HiveError(f'key {index:#x} is too short')
        (flags,) = struct.unpack_from('<H', cell, 2)
        (subkey_count,) = struct.unpack_from('<I', cell, 0x14)
        (subkeys,) = struct.unpack_from('<I', cell, 0x1C)
        value_count, values = struct.unpack_from('<II', cell, 0x24)
        (length,) = struct.unpack_from('<H', cell, 0x48)
        name = self._name(cell, 76, length, bool(flags & _NAME_IS_ASCII))
        return Key(name, subkeys, subkey_count, values, value_count)

    def _subkey_cells(self, index: int, nested: bool = False) -> Iterator[int]:
        cell = self._cell(index)
        signature = bytes(cell[:2])
        (count,) = struct.unpack_from('<H', cell, 2)
        if signature in (b'lf', b'lh'):
            yield from self._numbers(cell, 4, count, step=8)
        elif signature == b'li':
            yield from self._numbers(cell, 4, count)
        elif signature == b'ri' and not nested:
            for part in self._numbers(cell, 4, count):
                yield from self._subkey_cells(part, nested=True)
        else:
            raise HiveError(f'cell {index:#x} is not a list of keys')

    def subkeys(self, key: Key) -> Iterator[Key]:
        if key.subkey_count and key.subkeys != NO_CELL:
            for index in self._subkey_cells(key.subkeys):
                yield self._key(index)

    def find(self, path: str) -> Key | None:
        r"""The key at ``path`` (``\``-separated from the root of the hive, not case-sensitive)."""
        key: Key | None = self._key(self._base.root)
        for part in filter(None, path.split('\\')):
            assert key is not None
            key = next((k for k in self.subkeys(key) if k.name.lower() == part.lower()), None)
            if key is None:
                return None
        return key

    def value(self, key: Key, name: str) -> Value | None:
        """The value ``name`` of ``key`` (``''``: its default value)."""
        if not key.value_count or key.values == NO_CELL:
            return None
        for index in self._numbers(self._cell(key.values), 0, key.value_count):
            cell = self._cell(index, b'vk')
            length, size, data, kind, flags = struct.unpack_from('<HIIIH', cell, 2)
            if self._name(cell, 20, length, bool(flags & 1)).lower() == name.lower():
                return Value(name, kind, self._value_data(size, data))
        return None

    def _value_data(self, size: int, data: int) -> bytes:
        if size & 0x80000000:  # up to four bytes are kept in place of the cell index
            return struct.pack('<I', data)[: size & 0x7FFFFFFF]
        if not size:
            return b''
        cell = self._cell(data)
        if size > SEGMENT and bytes(cell[:2]) == b'db':
            count, segments = struct.unpack_from('<HI', cell, 2)
            parts = self._numbers(self._cell(segments), 0, count)
            content = b''.join(bytes(self._cell(part)[:SEGMENT]) for part in parts)[:size]
        else:
            content = bytes(cell[:size])
        if len(content) < size:
            raise HiveError('value data is incomplete')
        return content

"""NTFS MFT parsing on synthetic records: names, sizes, timestamps, paths, volume layout."""

import struct

import pytest

from adarevm.platforms import mft_reader
from adarevm.platforms.mft_reader import (
    MFTParser,
    MFTParsingError,
    MFTReader,
    MFTRecord,
    NTFSBootSector,
    parse_data_runs,
    reconstruct_paths_memoized,
)

UNIX_TIME = 1_700_000_000
FILETIME = (UNIX_TIME + 11644473600) * 10_000_000
WIN32, DOS = 1, 2
ROOT = 5
IN_USE, DIRECTORY = 0x01, 0x02


# --- building records ---------------------------------------------------------------------


def _pad(data: bytes) -> bytes:
    return data + b'\0' * (-len(data) % 8)


def _resident(attr_type: int, content: bytes, name: str = '') -> bytes:
    raw_name = name.encode('utf-16le')
    offset = len(_pad(b'\0' * 24 + raw_name))
    length = len(_pad(b'\0' * offset + content))
    header = struct.pack('<IIBBHHHIHBB', attr_type, length, 0, len(name), 24, 0, 0, len(content), offset, 0, 0)
    return _pad(_pad(header + raw_name) + content)


def _non_resident_data(size: int, runs: bytes = b'\x11\x01\x05\x00', first_vcn: int = 0, name: str = '') -> bytes:
    raw_name = name.encode('utf-16le')
    runs_offset = len(_pad(b'\0' * 64 + raw_name))
    length = len(_pad(b'\0' * runs_offset + runs))
    header = struct.pack('<IIBBHHH', 0x80, length, 1, len(name), 64, 0, 0)
    header += struct.pack(
        '<QQHHIQQQ', first_vcn, first_vcn, runs_offset, 0, 0, (size + 4095) // 4096 * 4096, size, size
    )
    return _pad(_pad(header + raw_name) + runs)


def _standard_information(modified: int = FILETIME) -> bytes:
    return _resident(0x10, struct.pack('<QQQQ', FILETIME, modified, FILETIME + 10_000_000, FILETIME) + b'\0' * 40)


def _file_name(name: str, parent: int = ROOT, size: int = 0, namespace: int = WIN32, directory: bool = False) -> bytes:
    content = struct.pack('<Q', parent | (7 << 48))  # the sequence number in the high 16 bits is no part of the id
    content += struct.pack('<QQQQ', FILETIME, FILETIME, FILETIME, FILETIME)
    content += struct.pack('<QQII', size, size, 0x10000000 if directory else 0, 0)
    return _resident(0x30, content + struct.pack('<BB', len(name), namespace) + name.encode('utf-16le'))


def _record(*attributes: bytes, flags: int = IN_USE) -> bytes:
    body = b''.join(attributes) + struct.pack('<II', 0xFFFFFFFF, 0)
    header = b'FILE' + struct.pack('<HH', 48, 3) + b'\0' * 8
    header += struct.pack('<HHHHII', 1, 1, 56, flags, 56 + len(body), 1024)
    data = bytearray((header.ljust(48, b'\0') + b'\0' * 8 + body).ljust(1024, b'\0'))
    # Update sequence: the last two bytes of each sector move to the header, a number replaces them.
    data[48:50] = b'\x01\x00'
    for sector in (0, 1):
        end = (sector + 1) * 512
        data[50 + sector * 2 : 52 + sector * 2] = data[end - 2 : end]
        data[end - 2 : end] = b'\x01\x00'
    return bytes(data)


def _file(name: str, *data: bytes, **options) -> bytes:
    return _record(_standard_information(), _file_name(name, **options), *data)


ROOT_RECORD = _record(_standard_information(), _file_name('.', directory=True), flags=IN_USE | DIRECTORY)


def _parsed(**records: bytes) -> dict[int, MFTRecord]:
    """``_parsed(r40=...)`` -> parsed records by number, with the root directory."""
    parsed = {ROOT: MFTParser.parse_mft_entry(ROOT_RECORD, ROOT)}
    parsed.update({int(k[1:]): MFTParser.parse_mft_entry(v, int(k[1:])) for k, v in records.items()})
    return parsed


# --- root filter --------------------------------------------------------------------------


@pytest.mark.parametrize('root', [None, '', '/', '\\', 'C:', 'C:\\', 'C:/', 'c:\\'])
def test_the_whole_volume_is_listed_for_every_spelling_of_its_root(root):
    # '/' is what the host sends when an action (or the automatic snapshot) names no root
    assert list(reconstruct_paths_memoized(_parsed(r40=_file('a.txt')), root)) == ['C:\\a.txt']


@pytest.mark.parametrize('root', ['C:\\Users', 'c:/users', 'C:\\Users\\'])
def test_a_root_filter_keeps_only_paths_below_it(root):
    records = _parsed(
        r40=_file('Users', directory=True), r41=_file('a.txt', parent=40), r42=_file('b.txt'), r43=_file('Users2')
    )
    assert list(reconstruct_paths_memoized(records, root)) == ['C:\\Users\\a.txt']


# --- file size ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('data', 'size'),
    [
        ([_non_resident_data(123456)], 123456),
        ([_resident(0x80, b'x' * 17)], 17),
        ([_resident(0x80, b'')], 0),
        ([_resident(0x80, b'x' * 17), _resident(0x80, b'y' * 99, name='Zone.Identifier')], 17),
        ([_non_resident_data(5000), _non_resident_data(99, name='stream')], 5000),
        ([_non_resident_data(77, first_vcn=8)], 1),  # a continued extent has no valid sizes
        ([], 1),
    ],
    ids=['non-resident', 'resident', 'empty', 'resident+ads', 'non-resident+ads', 'later-extent', 'no-data'],
)
def test_file_size_is_that_of_the_unnamed_data_stream(data, size):
    # $FILE_NAME says 1: NTFS updates that copy only on renames and the like
    assert MFTParser.parse_mft_entry(_file('a', *data, size=1), 40).file_size == size


def test_a_grown_file_is_reported_with_its_current_size():
    records = _parsed(r40=_file('grown.log', _non_resident_data(123456)))
    assert reconstruct_paths_memoized(records)['C:\\grown.log'] == {
        'size': 123456,
        'mtime': UNIX_TIME,
        'timestamps': {
            'modified': UNIX_TIME,
            'accessed': UNIX_TIME,
            'created': UNIX_TIME,
            'mft_modified': UNIX_TIME + 1,
        },
    }


# --- records ------------------------------------------------------------------------------


def test_the_long_name_wins_over_the_dos_name():
    names = [_file_name('LONGNA~1.TXT', namespace=DOS), _file_name('long name.txt', namespace=WIN32)]
    for order in (names, names[::-1]):
        assert MFTParser.parse_mft_entry(_record(_standard_information(), *order), 40).filename == 'long name.txt'


def test_the_update_sequence_is_undone():
    # 300 characters cross the end of the first sector, whose last two bytes NTFS replaces
    name = ''.join(chr(ord('a') + i % 26) for i in range(230))
    record = MFTParser.parse_mft_entry(_file(name), 40)
    assert record.filename == name


@pytest.mark.parametrize(
    'data',
    [
        b'',
        b'\0' * 1024,
        b'BAAD' + b'\0' * 1020,
        _record(_standard_information(), _file_name('deleted'), flags=0),
        _record(_standard_information()),  # an extension record: no name
        _record(_file_name('no timestamps')),
    ],
)
def test_records_that_are_no_live_files_are_skipped(data):
    assert MFTParser.parse_mft_entry(data, 40) is None


# --- paths --------------------------------------------------------------------------------


def test_a_missing_parent_puts_the_file_below_the_volume():
    assert list(reconstruct_paths_memoized(_parsed(r40=_file('a', parent=999)))) == ['C:\\a']


def test_a_cycle_of_parents_ends():
    records = _parsed(r40=_file('a', parent=41), r41=_file('b', parent=40), r42=_file('c', parent=40))
    assert len(reconstruct_paths_memoized(records)) == 3


def test_very_deep_trees_do_not_depend_on_the_recursion_limit(monkeypatch):
    # Runs in a worker thread with a small stack, and the limit belongs to the whole process
    import sys

    monkeypatch.setattr(sys, 'setrecursionlimit', lambda limit: pytest.fail('changes the recursion limit'))
    records = _parsed()
    template = MFTParser.parse_mft_entry(_file('d', directory=True), 0)
    for number in range(100, 6100):
        record = MFTRecord(number)
        record.filename, record.parent_ref = 'd', (number - 1 if number > 100 else ROOT)
        record.modified = template.modified
        records[number] = record
    paths = reconstruct_paths_memoized(dict(reversed(records.items())))
    assert max(map(len, paths)) == len('C:') + 6000 * len('\\d')


# --- volume layout ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ('raw', 'runs'),
    [
        (b'\x11\x02\x05\x00', [(5, 2)]),
        (b'\x11\x02\x05\x11\x01\xff\x00', [(5, 2), (4, 1)]),  # the offset is relative and signed
        (b'\x21\x03\x00\x01\x01\x04\x11\x01\x02\x00', [(256, 3), (258, 1)]),  # sparse run in between
        (b'\x44\x01', []),  # truncated
        (b'', []),
    ],
)
def test_data_runs(raw, runs):
    assert parse_data_runs(raw) == runs


def _boot_sector(record_size_code: int = -10) -> bytes:
    boot = bytearray(512)
    boot[3:11] = b'NTFS    '
    boot[0x0B:0x0E] = struct.pack('<HB', 512, 8)
    boot[0x30:0x38] = struct.pack('<Q', 4)  # the MFT starts at cluster 4
    boot[0x40:0x41] = struct.pack('<b', record_size_code)
    return bytes(boot)


def test_boot_sector():
    boot = NTFSBootSector(_boot_sector())
    assert (boot.cluster_size, boot.mft_offset, boot.mft_record_size) == (4096, 16384, 1024)
    assert NTFSBootSector(_boot_sector(record_size_code=1)).mft_record_size == 4096
    with pytest.raises(MFTParsingError):
        NTFSBootSector(b'\0' * 512)


class FakeVolume:
    """A volume image in place of NTFSVolumeReader."""

    def __init__(self, image: bytes):
        self.image = image

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read_at(self, offset: int, size: int) -> bytes:
        return self.image[offset : offset + size]


def test_snapshot_of_a_volume_with_a_fragmented_mft(monkeypatch):
    # The MFT's 8 records lie in cluster 4 (records 0-3) and cluster 6 (records 4-7)
    mft = _file('$MFT', _non_resident_data(8192, runs=b'\x11\x01\x04\x11\x01\x02\x00'))
    records = [mft, b'', b'', b'', b'', ROOT_RECORD, _file('dir', directory=True), _file('a.txt', parent=6)]
    image = bytearray(7 * 4096)
    image[:512] = _boot_sector()
    for number, record in enumerate(records):
        offset = (4 if number < 4 else 6) * 4096 + number % 4 * 1024
        image[offset : offset + len(record)] = record
    monkeypatch.setattr(mft_reader, 'NTFSVolumeReader', lambda volume: FakeVolume(bytes(image)))
    monkeypatch.setattr(MFTReader, 'check_admin_privileges', lambda: (True, ''))

    assert set(MFTReader.get_mft_snapshot(root_path='/')) == {'C:\\$MFT', 'C:\\dir', 'C:\\dir\\a.txt'}


def test_snapshot_needs_administrator_rights(monkeypatch):
    monkeypatch.setattr(MFTReader, 'check_admin_privileges', lambda: (False, 'Administrator privileges required'))
    with pytest.raises(mft_reader.PrivilegeError, match='Administrator privileges required'):
        MFTReader.get_mft_snapshot()

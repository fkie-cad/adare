"""Installed software and OS details, parsed from sample command output."""

import subprocess

import pytest

from adarevm.platforms import linux, windows

RPM_QA = 'bash-5.2.15-3.fc39.x86_64\npython3-libs-3.12.1-2.fc39.x86_64\ngpg-pubkey-18b8e74c-62f2920f\n'
RPM_PACKAGES = [
    {'name': 'bash', 'version': '5.2.15-3.fc39.x86_64'},
    {'name': 'python3-libs', 'version': '3.12.1-2.fc39.x86_64'},
    {'name': 'gpg-pubkey', 'version': '18b8e74c-62f2920f'},
]
DPKG_L = (
    'Desired=Unknown/Install/Remove/Purge/Hold\n'
    '||/ Name           Version          Architecture Description\n'
    '+++-==============-================-============-=================\n'
    'ii  bash           5.2.15-2ubuntu1  amd64        GNU Bourne Again SHell\n'
    'rc  old-package    1.0              amd64        removed, config files remain\n'
    'ii  libc6:amd64    2.38-1ubuntu6    amd64        GNU C Library\n'
)


@pytest.fixture
def commands(monkeypatch):
    """Fakes ``subprocess.run``: maps the beginning of a command line to its output, all others fail."""
    answers: dict[str, str] = {}

    def run(command, **kwargs):
        text = command if isinstance(command, str) else ' '.join(command)
        for prefix, stdout in answers.items():
            if text.startswith(prefix):
                return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr='')
        if kwargs.get('check'):
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 1, stdout='', stderr='')

    monkeypatch.setattr(subprocess, 'run', run)
    return answers


@pytest.mark.parametrize(
    ('manager', 'command', 'output', 'packages'),
    [
        (
            'dpkg',
            'dpkg -l',
            DPKG_L,
            [{'name': 'bash', 'version': '5.2.15-2ubuntu1'}, {'name': 'libc6:amd64', 'version': '2.38-1ubuntu6'}],
        ),
        ('rpm', 'rpm -qa', RPM_QA, RPM_PACKAGES),
        ('pacman', 'pacman -Q', 'bash 5.2.021-1\n', [{'name': 'bash', 'version': '5.2.021-1'}]),
        ('zypper', 'rpm -qa', RPM_QA, RPM_PACKAGES),  # openSUSE: zypper prints a table for people, rpm knows
    ],
)
def test_installed_packages(commands, manager, command, output, packages):
    commands[command] = output
    assert linux.get_installed_packages(manager) == packages


def test_installed_packages_without_the_tool(commands):
    assert linux.get_installed_packages('dpkg') == []


@pytest.mark.parametrize(
    ('release_file', 'tools', 'manager'),
    [
        ('/etc/debian_version', ['dpkg', 'rpm'], 'dpkg'),
        ('/etc/redhat-release', ['rpm'], 'rpm'),
        (None, ['pacman'], 'pacman'),
        (None, ['zypper', 'rpm'], 'zypper'),
        (None, [], None),
    ],
)
def test_detect_package_manager(commands, monkeypatch, release_file, tools, manager):
    import os

    monkeypatch.setattr(os.path, 'exists', lambda path: path == release_file)
    commands.update({f'which {tool}': f'/usr/bin/{tool}\n' for tool in tools})
    assert linux.detect_package_manager() == manager


UNINSTALL_KEY = r'HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'
REG_QUERY = '\r\n'.join(
    [
        '',
        UNINSTALL_KEY + r'\7-Zip',
        '    DisplayName    REG_SZ    7-Zip 23.01 (x64)',
        '    DisplayVersion    REG_SZ    23.01',
        '    EstimatedSize    REG_DWORD    0x15be',
        '',
        UNINSTALL_KEY + r'\{90160000-008C}',
        '    DisplayName    REG_SZ    Office Extensibility Component',
        '    ParentDisplayName    REG_SZ    Office 16',
        '    DisplayVersion    REG_SZ    16.0.17126',
        '    Comments    REG_SZ    the DisplayName REG_SZ is shown to the user',
        '',
        UNINSTALL_KEY + r'\Größe',
        '    DisplayName    REG_EXPAND_SZ    Größe    mit Lücken',
        '',
        UNINSTALL_KEY + r'\Connection Manager',
        '    SystemComponent    REG_DWORD    0x1',
        '',
    ]
)
PROGRAMS = [
    {'name': '7-Zip 23.01 (x64)', 'version': '23.01'},
    {'name': 'Office Extensibility Component', 'version': '16.0.17126'},
    {'name': 'Größe    mit Lücken'},
]


def test_registry_programs():
    assert windows._parse_registry_programs(REG_QUERY) == PROGRAMS


def test_installed_programs_reads_names_and_versions(monkeypatch):
    seen = {}

    def run(command, **kwargs):
        seen.update(kwargs, command=command)
        # `reg query /f DisplayName` prints only the values that match, so the versions would be missing
        assert '/f' not in command
        return subprocess.CompletedProcess(command, 0, stdout=REG_QUERY, stderr='')

    monkeypatch.setattr(subprocess, 'run', run)
    assert windows.get_installed_programs() == PROGRAMS
    assert seen['command'].endswith(r'\Uninstall" /s')
    assert (seen['encoding'], seen['errors']) == ('oem', 'replace')  # what console tools write


def test_systeminfo():
    output = (
        'Host Name:  PC\nOS Name:  Microsoft Windows 11 Pro\nOS Version:  10.0.22631 N/A\nSystem Type:  x64-based PC\n'
    )
    assert windows._parse_systeminfo(output) == {
        'name': 'Microsoft Windows 11 Pro',
        'version': '10.0.22631 N/A',
        'architecture': 'x64-based PC',
    }

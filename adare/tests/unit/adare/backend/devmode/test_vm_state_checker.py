"""Is a dev session's VM running? "Could not find out" must not read as "not running"."""

from unittest.mock import MagicMock

import pytest

from adare.backend.devmode import vm_state_checker

pytestmark = pytest.mark.unit

libvirt = pytest.importorskip('libvirt')


def _error(code: int) -> Exception:
    error = libvirt.libvirtError('boom')
    error.err = (code, 0, 'boom', 0, '', None, None, 0, 0)
    return error


def _connection(monkeypatch, *, active=None, lookup_error=None):
    conn = MagicMock()
    if lookup_error is not None:
        conn.lookupByName.side_effect = lookup_error
    else:
        conn.lookupByName.return_value.isActive.return_value = active
    monkeypatch.setattr(libvirt, 'open', lambda uri: conn)
    return conn


@pytest.mark.parametrize('active', [1, 0])
def test_a_domain_libvirt_knows_is_running_or_not(monkeypatch, active):
    conn = _connection(monkeypatch, active=active)

    assert vm_state_checker.vm_running_state('vm-1', 'qemu') is bool(active)
    conn.close.assert_called_once()


def test_a_missing_domain_is_not_running(monkeypatch):
    conn = _connection(monkeypatch, lookup_error=_error(libvirt.VIR_ERR_NO_DOMAIN))

    assert vm_state_checker.vm_running_state('vm-1', 'qemu') is False
    conn.close.assert_called_once()


def test_an_unreachable_libvirtd_is_unknown(monkeypatch):
    def refuse(uri):
        raise _error(libvirt.VIR_ERR_NO_CONNECT)

    monkeypatch.setattr(libvirt, 'open', refuse)

    assert vm_state_checker.vm_running_state('vm-1', 'qemu') is None


def test_a_failing_lookup_is_unknown(monkeypatch):
    conn = _connection(monkeypatch, lookup_error=_error(libvirt.VIR_ERR_INTERNAL_ERROR))

    assert vm_state_checker.vm_running_state('vm-1', 'qemu') is None
    conn.close.assert_called_once()


def test_an_unknown_hypervisor_is_unknown():
    assert vm_state_checker.vm_running_state('vm-1', 'nope') is None


@pytest.mark.parametrize(('state', 'expected'), [(True, True), (False, False), (None, False)])
def test_is_vm_running_says_yes_only_when_it_is_known(monkeypatch, state, expected):
    monkeypatch.setattr(vm_state_checker, 'vm_running_state', lambda name, hypervisor: state)

    assert vm_state_checker.is_vm_running('vm-1', 'qemu') is expected

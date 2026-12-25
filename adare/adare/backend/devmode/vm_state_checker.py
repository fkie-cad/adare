"""
VM state checking utilities for dev mode.

This module provides centralized VM state checking across different hypervisors
to validate whether VMs are actually running before attempting session restoration.
"""

import logging

log = logging.getLogger(__name__)


def vm_running_state(vm_name: str, hypervisor_type: str) -> bool | None:
    """
    Ask the hypervisor whether a VM is running.

    Args:
        vm_name: Name of the VM to check
        hypervisor_type: Type of hypervisor ('qemu' or 'virtualbox')

    Returns:
        True if the VM is running, False if it is not (or does not exist), None if the
        hypervisor could not be asked. A caller that drops state for a VM that is gone
        must only do so on False.
    """
    try:
        if hypervisor_type == 'qemu':
            return _check_qemu_vm(vm_name)
        if hypervisor_type == 'virtualbox':
            return _check_virtualbox_vm(vm_name)
        log.warning(f"Unknown hypervisor type: {hypervisor_type}")
        return None
    except Exception as e:  # Intentionally broad: VM state check must not crash caller
        log.error(f"Error checking VM state for {vm_name}: {e}", exc_info=True)
        return None


def is_vm_running(vm_name: str, hypervisor_type: str) -> bool:
    """True only if the VM is known to be running; see :func:`vm_running_state` for "unknown"."""
    return vm_running_state(vm_name, hypervisor_type) is True


def _check_qemu_vm(vm_name: str) -> bool | None:
    """
    Check if a QEMU/libvirt VM is running.

    Uses libvirt lookupByName() to check if domain exists and is active.
    Follows the established codebase pattern for libvirt integration.

    Args:
        vm_name: Name of the VM domain

    Returns:
        True if running, False if stopped or not defined, None if libvirt could not be asked
    """
    try:
        import libvirt  # Import inside try block (codebase pattern)
    except ImportError:
        log.error("libvirt-python not installed. Install with: pip install libvirt-python")
        return None

    from adare.config import HYPERVISOR_CONFIGS
    from adare.hypervisor.qemu.libvirt_stderr_redirect import LibvirtStderrRedirect, get_experiment_log_file

    # Get libvirt connection using config pattern (not temp VM)
    libvirt_uri = HYPERVISOR_CONFIGS.get('qemu', {}).get('libvirt_uri', 'qemu:///session')

    try:
        conn = libvirt.open(libvirt_uri)
        try:
            with LibvirtStderrRedirect(log_file=get_experiment_log_file(), suppress_console=True):
                domain = conn.lookupByName(vm_name)
            is_active = bool(domain.isActive())
        finally:
            conn.close()
    except libvirt.libvirtError as e:
        if e.get_error_code() == libvirt.VIR_ERR_NO_DOMAIN:
            log.debug(f"QEMU VM '{vm_name}' not found: {e}")
            return False
        log.warning(f"Could not ask libvirt about VM '{vm_name}': {e}")
        return None
    except OSError as e:
        log.error(f"Error checking QEMU VM state: {e}", exc_info=True)
        return None

    log.debug(f"QEMU VM '{vm_name}' {'is running' if is_active else 'exists but is not running'}")
    return is_active


def _check_virtualbox_vm(vm_name: str) -> bool | None:
    """
    Check if a VirtualBox VM is running.

    Uses VirtualBox API to check VM state.

    Args:
        vm_name: Name of the VM

    Returns:
        True if running, False if stopped or not registered, None if VirtualBox could not be asked
    """
    try:
        import virtualbox

        vbox = virtualbox.VirtualBox()

        try:
            # Find machine by name
            machine = vbox.find_machine(vm_name)

            # Check state
            state = machine.state

            # VirtualBox states: Running, Paused, PoweredOff, Saved, etc.
            # We consider "Running" and "Paused" as "running" for restoration purposes
            if state == virtualbox.library.MachineState.running:
                log.debug(f"VirtualBox VM '{vm_name}' is running")
                return True
            if state == virtualbox.library.MachineState.paused:
                log.debug(f"VirtualBox VM '{vm_name}' is paused (considered running)")
                return True
            log.debug(f"VirtualBox VM '{vm_name}' is in state: {state}")
            return False

        except (ValueError, AttributeError) as e:
            log.debug(f"VirtualBox VM '{vm_name}' not found or error: {e}")
            return False

    except ImportError:
        log.error("virtualbox module not available")
        return None
    except OSError as e:
        log.error(f"Error checking VirtualBox VM state: {e}", exc_info=True)
        return None

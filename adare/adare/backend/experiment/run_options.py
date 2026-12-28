"""Which value an option of an experiment run gets: command line, playbook or default."""

import logging
from collections.abc import Mapping
from typing import Any

from adare.backend.experiment.runctx import ExperimentConfig
from adare.backend.hostside import resolve_backend

log = logging.getLogger(__name__)

WINDOWS_VM_MEMORY_MB = 8192
LINUX_VM_MEMORY_MB = 4096

# Fields of ExperimentConfig that a run option replaces when it is given, with their name in the log
_OVERRIDES = {
    'vm_cpus': 'VM CPUs',
    'gui_mode_override': 'GUI mode',
    'test_mode_override': 'test execution mode',
    'enable_diff': 'filesystem diff',
    'diff_mode': 'filesystem diff mode',
    'export_disk_image': 'disk image export',
    'capture_pcap': 'pcap capture',
    'filter_pcap': 'pcap ADARE-traffic filter',
    'export_memory_dump': 'memory dump',
}


def apply_run_options(
    config: ExperimentConfig,
    options: Mapping[str, Any],
    settings=None,
    guest_platform: str | None = None,
) -> None:
    """Set the options of a run on its ``config``.

    ``options`` holds what the caller asked for: ``vm_memory``, ``backend`` and the names in
    ``_OVERRIDES``. None means "not given" and never replaces anything, False does.
    ``settings`` are the playbook's settings, ``guest_platform`` is None when it is unknown.
    """
    memory, source = _vm_memory(options.get('vm_memory'), settings, guest_platform)
    if memory is not None:
        config.vm_memory = memory
        log.info(f"VM memory: {memory}MB ({source})")

    for field, label in _OVERRIDES.items():
        value = options.get(field)
        if value is not None:
            setattr(config, field, value)
            log.info(f"Run option {label}: {value}")

    # CLI > ADARE_BACKEND > playbook settings.backend > agent
    config.backend = resolve_backend(options.get('backend'), settings)
    if config.backend != 'agent':
        log.info(f"Using guest backend: {config.backend}")


def default_vm_memory(guest_platform: str) -> int:
    """RAM in MB of a VM for which nobody asked for a size."""
    return WINDOWS_VM_MEMORY_MB if 'windows' in guest_platform.lower() else LINUX_VM_MEMORY_MB


def _vm_memory(requested: int | None, settings, guest_platform: str | None) -> tuple[int | None, str]:
    """RAM in MB and where it comes from; None keeps what the config has."""
    if requested is not None:
        return requested, 'run option'
    # A RAM size that a prior run recorded as working, so replays boot there without rediscovery
    recorded = getattr(settings, 'vm_memory', None)
    if recorded:
        return recorded, 'playbook settings.vm_memory'
    if guest_platform is None:
        return None, ''
    return default_vm_memory(guest_platform), f'{guest_platform} default'

"""
Simple database-driven port allocation for VM instances.

Eliminates in-memory state synchronization issues by using the database
as the single source of truth for port allocations.

Uses Unit of Work pattern for atomic port reservation within database transactions.
"""

import logging

from sqlalchemy.exc import IntegrityError, OperationalError

from adare.hypervisor.exceptions import PortAllocationException

log = logging.getLogger(__name__)

# Port range for websocket allocation
PORT_RANGE_START = 18765
PORT_RANGE_END = 18799


def reserve_port_atomically(api_session, vm_id: str, instance_name: str, experiment_run_id: str) -> int | None:
    """
    Atomically reserve a websocket port within an existing database transaction.

    This function implements the Unit of Work pattern: it finds an available port
    and immediately creates a VmInstance record to reserve it, all within the same
    database transaction to prevent race conditions.

    Args:
        api_session: Active VmApi session with transaction
        vm_id: Source VM ID
        instance_name: Unique name for the VM instance
        experiment_run_id: Experiment run ID

    Returns:
        Reserved port number, or None if no ports available

    Raises:
        PortAllocationException: If port reservation fails due to database errors
    """
    # Get all currently allocated ports within this transaction
    active_instances = api_session.get_all_vm_instances()
    used_ports = set()

    for instance in active_instances:
        if (
            instance.status == 'active'
            and instance.websocket_port is not None
            and PORT_RANGE_START <= instance.websocket_port <= PORT_RANGE_END
        ):
            used_ports.add(instance.websocket_port)

    # Find first available port
    for port in range(PORT_RANGE_START, PORT_RANGE_END + 1):
        if port not in used_ports:
            log.debug(f"Attempting to reserve port {port} for instance {instance_name}")

            # Immediately create VmInstance record to reserve the port atomically
            try:
                instance = api_session.create_vm_instance(
                    vm_id=vm_id,
                    instance_name=instance_name,
                    experiment_run_id=experiment_run_id,
                    websocket_port=port,
                    status='active',
                )

                log.info(f"Successfully reserved port {port} for instance {instance_name}")
                return port

            except IntegrityError as db_error:
                # create_vm_instance's own `with` block already rolled the failed
                # insert back. Only a port collision (another process reserved
                # this port after our scan) is worth retrying; any other
                # constraint, e.g. a duplicate instance name, fails on every port.
                if 'websocket_port' not in str(db_error.orig):
                    raise
                log.info(f"Port {port} was taken by a concurrent reservation, trying the next port")
                continue
            except OperationalError as db_error:
                # Database operational error (connection, timeout, etc.)
                log.error(f"Database operational error during port reservation: {db_error}")
                raise PortAllocationException(
                    f"Database error during port reservation: {db_error}", port_range=(PORT_RANGE_START, PORT_RANGE_END)
                ) from db_error

    log.error(f"No available ports in range {PORT_RANGE_START}-{PORT_RANGE_END}")
    return None

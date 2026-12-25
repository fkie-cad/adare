"""
Event listener and flow console bootstrapping for experiment runs.

Extracted from run.py to keep the orchestrator focused on step sequencing.
"""

# configure logging
import logging
import threading
import time
from queue import Queue
from typing import NamedTuple

log = logging.getLogger(__name__)


class _Listener(NamedTuple):
    queue: Queue
    thread: threading.Thread


# The listener threads of each run that is in progress.
_listeners: dict[str, list[_Listener]] = {}


def start_event_listeners(experiment_run_ulid: str, db: bool = True) -> None:
    """Start the stage coordinator and the listeners that show and store the events of a run.

    ``db=False`` starts the console listener only, for runs that are not recorded in a
    database. End them with :func:`stop_event_listeners`.
    """
    from adare.backend.events import pubsub
    from adare.backend.events.coordinator import start_stage_coordinator
    from adare.backend.events.listener import event_listener_cli, event_listener_db

    start_stage_coordinator(experiment_run_ulid)

    targets = [(pubsub.cli_queues, event_listener_cli)]
    if db:
        targets.append((pubsub.db_queues, event_listener_db))
    listeners = []
    for queues, target in targets:
        # The queue exists before its thread does, so no event is missed while the thread starts.
        queue = queues[experiment_run_ulid]
        thread = threading.Thread(target=target, args=(experiment_run_ulid,), daemon=True, name=target.__name__)
        thread.start()
        listeners.append(_Listener(queue, thread))
    _listeners.setdefault(experiment_run_ulid, []).extend(listeners)
    log.info("Event listeners started")


def flush_events(experiment_run_ulid: str, timeout: float = 15.0) -> bool:
    """Block until every event the run emitted so far is on its console and in the database.

    Follows an event's way: coordinator, the run's console and database queues, then the
    database writer and the console completions that are held back for a moment.
    Returns False if that took longer than ``timeout`` seconds.
    """
    from adare.backend.events.coordinator import get_stage_coordinator
    from adare.backend.events.listener import drain_db_operations, wait_for_delayed_completions
    from adare.backend.events.pubsub import wait_until_processed

    deadline = time.monotonic() + timeout

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    done = get_stage_coordinator().wait_for_queue_drain(remaining())
    for listener in _listeners.get(experiment_run_ulid, []):
        # If a listener died, nothing will empty its queue
        if listener.thread.is_alive():
            done = wait_until_processed(listener.queue, deadline) and done
    done = drain_db_operations(remaining()) and done
    done = wait_for_delayed_completions(remaining()) and done
    if not done:
        log.warning(f"Not every event of run {experiment_run_ulid} was handled within {timeout}s")
    return done


def stop_event_listeners(experiment_run_ulid: str) -> bool:
    """Handle the events that are still queued, then end the run's listeners. Safe to call twice.

    The stage coordinator keeps running while another run in this process uses it.
    Returns whether every event was handled (see :func:`flush_events`).
    """
    from adare.backend.events import pubsub
    from adare.backend.events.coordinator import stop_stage_coordinator

    if experiment_run_ulid not in _listeners:
        return True
    done = flush_events(experiment_run_ulid)
    stop_stage_coordinator(experiment_run_ulid)
    listeners = _listeners.pop(experiment_run_ulid, [])
    for listener in listeners:
        pubsub.end_subscription(listener.queue)
    for listener in listeners:
        listener.thread.join(timeout=5.0)
    pubsub.forget(experiment_run_ulid)
    log.info("Event listeners stopped")
    return done


def create_and_start_flow_console(
    experiment_run_ulid: str,
    disable_printing: bool,
    external_stop_event: threading.Event = None,
):
    """Create (or reuse) an :class:`ExperimentFlowConsole` and start it.

    If a handler is already registered for *experiment_run_ulid* (e.g. a TUI
    widget), it is returned as-is.
    """
    from adare.backend.experiment.print import ExperimentFlowConsole, flowconsolemanager

    existing_handler = flowconsolemanager.get_handler(experiment_run_ulid)
    if existing_handler:
        log.info(f"Reusing existing flow console handler for {experiment_run_ulid}")
        return existing_handler

    # transient=True: the live tree is erased on stop() so that
    # print_final_output() (called by run.py) renders the full tree + summary
    # exactly once, in both a TTY and a redirected file.
    flow_console = ExperimentFlowConsole(disable_printing, external_stop_event, transient=True)
    flowconsolemanager.add_handler(experiment_run_ulid, flow_console)
    flow_console.start()
    return flow_console


def release_flow_console(experiment_run_ulid: str) -> None:
    """Forget the console of a finished run, or a batch or the web API keeps every run's messages.

    A handler that someone else registered (the TUI widget) is left to its owner.
    """
    from adare.backend.experiment.print import ExperimentFlowConsole, flowconsolemanager

    if isinstance(flowconsolemanager.get_handler(experiment_run_ulid), ExperimentFlowConsole):
        flowconsolemanager.remove_handler(experiment_run_ulid)

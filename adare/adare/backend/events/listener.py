import logging
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cattrs

from adare.backend.events.pubsub import subscribe_cli, subscribe_db
from adare.backend.experiment.print import flowconsolemanager
from adare.types.event_types import event_type_resolver
from adare.types.stages import Stage, _stage_registry
from adarelib.constants import StatusEnum

log = logging.getLogger(__name__)

# Terminal states that reveal an otherwise-collapsed stage as a top-level row.
# INTERRUPTED is intentionally omitted (Ctrl-C shows on the visible parent phase).
_COLLAPSE_REVEAL_STATUSES = frozenset(
    {
        StatusEnum.FAILED,
        StatusEnum.WARNING,
        StatusEnum.ERROR,
        StatusEnum.TEST_MISSING,
        StatusEnum.TEST_FAILED,
        StatusEnum.INCONCLUSIVE,
    }
)

# Cache for stage hierarchy levels to avoid repeated calculations
_stage_level_cache = {}

# Thread pool for async database operations
_db_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="EventDB")

# Database operations waiting for the writer thread
_db_operation_queue = queue.Queue()
_db_batch_processor_running = False
_db_batch_lock = threading.Lock()

# UI spinner debouncing to prevent flash effects
_spinner_timers = {}  # stage_id -> timer
_spinner_lock = threading.Lock()
_MIN_SPINNER_DISPLAY_TIME = 0.05  # Minimum 50ms spinner display (reduced from 100ms for better responsiveness)

# Simplified spinner management
_stage_tracking_lock = threading.Lock()

# Import shared action display logic
from datetime import UTC

from adare.frontend.terminal.action_display import (
    determine_action_status,
    format_action_message,
    get_action_display_info,
)


def _schedule_delayed_completion(stage_id: str, console, completion_callback, delay_ms: float = 100):
    """
    Schedule a delayed completion to ensure spinner stays visible for minimum time.

    Args:
        stage_id: Stage identifier
        console: Flow console instance
        completion_callback: Function to call for completion
        delay_ms: Delay in milliseconds
    """

    def delayed_complete():
        time.sleep(delay_ms / 1000.0)
        try:
            completion_callback()
        except Exception as e:
            log.error(f"Error in delayed completion for {stage_id}: {e}", exc_info=True)
        finally:
            with _spinner_lock:
                _spinner_timers.pop(stage_id, None)

    # Cancel any existing timer for this stage and wait for completion to avoid races
    with _spinner_lock:
        existing_timer = _spinner_timers.get(stage_id)
        if existing_timer and existing_timer.is_alive():
            # Let existing timer complete to prevent race conditions
            log.debug(f"[EventListener CLI] Timer already running for {stage_id}, skipping duplicate")
            return

        timer = threading.Thread(target=delayed_complete, daemon=True, name="delayed_complete")
        _spinner_timers[stage_id] = timer
        timer.start()


def wait_for_delayed_completions(timeout: float) -> bool:
    """Wait until every spinner whose completion was delayed is completed; False after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    with _spinner_lock:
        pending = list(_spinner_timers.values())
    for timer in pending:
        timer.join(timeout=max(0.0, deadline - time.monotonic()))
    return not any(timer.is_alive() for timer in pending)


def _queue_db_operation(operation_type: str, **kwargs):
    """
    Queue a database operation for asynchronous processing.

    Args:
        operation_type: Type of operation ('stage_update', 'action_event', 'test_event')
        **kwargs: Operation-specific parameters
    """
    operation = {
        'type': operation_type,
        'data': kwargs,
        'timestamp': threading.current_thread().ident,  # For debugging
    }

    try:
        _db_operation_queue.put_nowait(operation)
        _ensure_db_batch_processor()
    except queue.Full:
        log.warning(f"Database operation queue full, dropping {operation_type} operation")


def drain_db_operations(timeout: float = 15.0) -> bool:
    """Block until every queued database write has been executed.

    Event rows are persisted by a worker thread, so a reader that runs
    right after the last event was emitted can still see an incomplete picture.
    The run summary is recomputed from those rows (see
    :mod:`adare.backend.experiment.run_tally`), so it has to wait for the queue.

    Covers this last queue only. An event passes two others before it gets here;
    :func:`adare.backend.experiment.event_listeners.flush_events` waits for all of them.

    Returns True if the queue drained within *timeout*.
    """
    deadline = time.monotonic() + timeout
    while True:
        with _db_batch_lock:
            processor_idle = not _db_batch_processor_running
        if processor_idle and _db_operation_queue.empty():
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(0.02)

    log.warning(
        f"Queued database operations did not drain within {timeout}s ({_db_operation_queue.qsize()} still pending)"
    )
    return False


def _ensure_db_batch_processor():
    """Ensure the database batch processor is running."""
    global _db_batch_processor_running

    with _db_batch_lock:
        if not _db_batch_processor_running:
            _db_batch_processor_running = True
            _db_executor.submit(_process_db_operations)


def _process_db_operations():
    """Write the queued database operations until the queue is empty, then end."""
    global _db_batch_processor_running

    try:
        batch = []
        batch_timeout = 0.005  # 5ms batch timeout for good responsiveness

        while True:
            try:
                # Get operation with short timeout to allow batching
                operation = _db_operation_queue.get(timeout=batch_timeout)
                batch.append(operation)

                # Process batch when we hit a reasonable size or timeout
                if len(batch) >= 10:  # Process batches of 10 operations
                    _execute_db_batch(batch)
                    batch = []

            except queue.Empty:
                # Process any remaining operations in batch
                if batch:
                    _execute_db_batch(batch)
                    batch = []

                # Decide to stop under the lock: a producer enqueues first and then takes
                # the lock to check the flag, so its operation is either seen here or it
                # starts a new processor. Checked without the lock, an operation queued in
                # between was left behind.
                with _db_batch_lock:
                    if _db_operation_queue.empty():
                        _db_batch_processor_running = False
                        return

    except Exception as e:
        log.error(f"Error in database batch processor: {e}", exc_info=True)
        with _db_batch_lock:
            _db_batch_processor_running = False


def _execute_db_batch(batch):
    """Write these operations one after the other.

    Not one transaction: each event opens its own session, so one that cannot be
    written does not take the others with it. Sharing the session would save next to
    nothing (about 0.05 of 0.35 ms per event).
    """
    if not batch:
        return

    successful_operations = 0
    failed_operations = 0

    for operation in batch:
        try:
            operation_type = operation['type']
            data = operation['data']

            if operation_type == 'stage_update':
                from adare.backend.experiment.database import update_stage_in_run

                update_stage_in_run(stage=data['stage'], experimentrun_ulid=data['ulid'], stage_id=data['stage_id'])

            elif operation_type == 'action_event':
                from adare.database.api.event import EventDbApi

                with EventDbApi(experiment_run_ulid=data['ulid']) as api:
                    api.add_action_event(
                        data['action_data'], data['action_id'], data['ulid'], data.get('parent_group_id')
                    )

            elif operation_type == 'test_event':
                from adare.database.api.event import EventDbApi

                with EventDbApi(experiment_run_ulid=data['ulid']) as api:
                    api.add_test_event(
                        data['action_data'], data['action_id'], data['ulid'], data.get('parent_group_id')
                    )

            successful_operations += 1

        except ValueError as e:
            # Verify-only runs (`adare env verify`) intentionally have no
            # project row, so stage updates emitted late in the run unwind
            # cleanly raise here. Demote to DEBUG so the cascade does not
            # bury the real error in user-facing output.
            if str(e).startswith("Cannot find project for experiment run"):
                ulid = operation.get('data', {}).get('ulid', 'unknown')
                log.debug(
                    f"Skipping stage update for run {ulid} with no project row (verify-only or pre-init run): {e}"
                )
                successful_operations += 1
            else:
                failed_operations += 1
                operation_type = operation.get('type', 'unknown')
                ulid = operation.get('data', {}).get('ulid', 'unknown')
                log.error(f"Error executing {operation_type} operation for ULID {ulid}: {e}", exc_info=True)

        except Exception as e:
            failed_operations += 1
            operation_type = operation.get('type', 'unknown')
            ulid = operation.get('data', {}).get('ulid', 'unknown')
            log.error(f"Error executing {operation_type} operation for ULID {ulid}: {e}", exc_info=True)

    if failed_operations > 0:
        log.warning(
            f"Database batch completed with {successful_operations} successful and {failed_operations} failed operations"
        )
    else:
        log.debug(f"Database batch completed successfully with {successful_operations} operations")


def _get_stage_level(stage_name: str) -> int:
    """
    Get the display level for a stage, using caching for performance.

    Args:
        stage_name: Name of the stage to get level for

    Returns:
        Integer level (0 for root stages, incrementing for child stages)
    """
    if stage_name in _stage_level_cache:
        return _stage_level_cache[stage_name]

    # Calculate level by traversing parent hierarchy
    level = 0
    current_stage_name = stage_name

    while current_stage_name:
        stage_class = _stage_registry.get(current_stage_name)
        if not stage_class:
            log.warning(f"[EventListener CLI] Stage {current_stage_name} not found in registry")
            break

        stage_instance = stage_class()
        parent = getattr(stage_instance, 'parent', None)

        if not parent:
            break

        level += 1
        current_stage_name = parent

        if level > 10:
            log.warning(f"[EventListener CLI] Level too high for stage {stage_name}, breaking loop: {level}")
            break

    # Cache the result for future use
    _stage_level_cache[stage_name] = level
    return level


def _compute_display_level(action_data):
    """
    Compute display level based on parent relationships.
    Root level events have display_level = 1 (main playbook actions), each nested level adds 1.

    Now that `experiment_run` is a top-level (level-0) stage row ("Running the
    playbook"), its playbook actions sit at level 1 and sub-actions at level 2,
    lining up with the stage-based level from `_get_stage_level` so the tree
    prefixes (├─/└─) render correctly.

    This handles the common cases:
    - Level 1: Main playbook actions (no parent_event_id)
    - Level 2: Sub-actions like block actions, find/execute substages (has parent_event_id)

    For deeper nesting (parent->parent->parent chains), a per-experiment session cache
    or database traversal would be needed, but the current pattern handles the main use cases.
    """
    base_level = 1  # Flow console expects main playbook actions one level under "Running the playbook"

    if not action_data.get('parent_event_id'):
        return base_level  # Main playbook actions (level 1)
    # For sub-actions (with parent), add 1 to base level
    # This covers block sub-actions, find/execute substages, etc.
    return base_level + 1  # Sub-actions (level 2)


def event_listener_cli(ulid):
    console = flowconsolemanager.get_handler(ulid)
    if not console:
        log.error(f"[EventListener CLI] No console found for ULID: {ulid}")
        # Read on: the end of the run waits until its queues are empty
        for _ in subscribe_cli(ulid):
            pass
        return

    log.info("Event listener optimized with stage hierarchy caching and async DB operations")
    for event in subscribe_cli(ulid):
        try:
            log.info(f"[EventListener CLI] Processing event for {ulid}: {event}")

            # Determine event type (stage or action)
            event_type = event.get("type", "stage")  # Default to stage for backward compatibility

            if event_type == "stage":
                _handle_stage_event(event, console, ulid)
            elif event_type == "action":
                _handle_action_event(event, console, ulid)
            else:
                log.warning(f"[EventListener CLI] Unknown event type: {event_type}")

        except Exception as e:  # Intentionally broad: event loop must not crash on malformed events
            log.error(f"[EventListener CLI] Error processing event: {e}", exc_info=True)


def _handle_stage_event(event, console, ulid):
    """Handle stage events (restored to simple logic)."""
    stage = event.get("data", {})
    stage_id = event.get("stage_id")
    if not stage:
        log.warning(f"[EventListener CLI] No stage data found in event: {event}")
        return
    stage = Stage.from_dict(stage)

    # Skip hidden stages from console display (still recorded in database)
    # Uses should_hide() which checks both static hidden flag and dynamic SKIPPED sub_msg
    if stage.should_hide():
        log.debug(f"[EventListener CLI] Skipping hidden stage: {stage.name}")
        return

    # Collapsed stages never show a spinner during a clean run; they only surface
    # as a row if they finish in a problem state (see _COLLAPSE_REVEAL_STATUSES).
    # INTERRUPTED is deliberately excluded — on Ctrl-C the visible parent phase
    # already shows the interruption; we don't want a burst of collapsed rows.
    collapse = getattr(stage, "collapse", False)

    # Debug logging for duplicate stage investigation
    log.info(
        f"[EventListener CLI] Stage: {stage.name}, ID: {stage_id}, Start: {stage.start_time}, End: {stage.end_time}, Status: {stage.status}"
    )

    # Performance tracking: log event processing time for optimization
    import time

    event_start_time = time.time()

    # Check stage status first
    finished = stage.start_time and stage.end_time
    in_progress = stage.start_time and not stage.end_time

    # Calculate display level using cached hierarchy lookup
    level = _get_stage_level(stage.name)

    message = f"{stage.msg}: {stage.sub_msg}" if stage.sub_msg else stage.msg

    if finished:
        # Collapsed stage that finished cleanly: no spinner was ever created and
        # the outcome isn't a problem state, so leave the row hidden entirely.
        if collapse and (
            stage.status not in _COLLAPSE_REVEAL_STATUSES and stage.result_status not in _COLLAPSE_REVEAL_STATUSES
        ):
            log.debug(f"[EventListener CLI] Skipping collapsed stage (clean finish): {stage.name}")
            return

        # Calculate stage duration if both start and end times are available
        stage_duration = None
        if stage.start_time and stage.end_time:
            stage_duration = (stage.end_time - stage.start_time).total_seconds()

        def complete_stage():
            if console.exists(stage_id):
                # Add interrupt indication for spinner updates
                if stage.status == StatusEnum.INTERRUPTED:
                    final_message = f"{message} (interrupted by user)"
                else:
                    final_message = message

                if stage.result_status and stage.result_status != StatusEnum.NONE:
                    console.log_spinner_done(
                        identifier=stage_id,
                        status=StatusEnum.FINISHED,
                        message=final_message,
                        result_status=stage.result_status,
                        duration=stage_duration,
                    )
                else:
                    console.log_spinner_done(
                        identifier=stage_id, status=stage.status, message=final_message, duration=stage_duration
                    )
                log.debug(f"[EventListener CLI] Completed stage spinner for {ulid}: {stage.name}")
            else:
                # Handle stages that completed without ever showing a spinner
                if stage.status == StatusEnum.SUCCESS:
                    console.log_success(identifier=stage_id, message=message, level=level, duration=stage_duration)
                elif stage.status == StatusEnum.WARNING:
                    console.log_warning(identifier=stage_id, message=message, level=level, duration=stage_duration)
                elif stage.status == StatusEnum.ERROR:
                    console.log_error(identifier=stage_id, message=message, level=level, duration=stage_duration)
                elif stage.status == StatusEnum.INTERRUPTED:
                    interrupted_message = f"{message} (interrupted by user)"
                    console.log_interrupted(
                        identifier=stage_id, message=interrupted_message, level=level, duration=stage_duration
                    )
                elif stage.status == StatusEnum.FAILED:
                    console.log_failed(identifier=stage_id, message=message, level=level, duration=stage_duration)
                elif stage.status == StatusEnum.FINISHED:
                    console.log_finished(identifier=stage_id, message=message, level=level, duration=stage_duration)

        # Calculate how long the spinner has been visible
        spinner_visible_time = 0
        if console.exists(stage_id):
            try:
                current_time = time.time()
                spinner_visible_time = current_time - event_start_time
            except (TypeError, ValueError, AttributeError):
                spinner_visible_time = 0

        min_display_time_needed = max(0, _MIN_SPINNER_DISPLAY_TIME - spinner_visible_time)

        # Apply debouncing ONLY if spinner hasn't been visible long enough
        if min_display_time_needed > 0.001 and console.exists(stage_id):  # 1ms threshold (reduced from 10ms)
            log.debug(
                f"[EventListener CLI] Delaying completion of {stage.name} by {min_display_time_needed * 1000:.1f}ms for better UX"
            )
            _schedule_delayed_completion(stage_id, console, complete_stage, min_display_time_needed * 1000)
        else:
            complete_stage()  # Complete immediately if already visible long enough
    elif in_progress:
        # Collapsed stages never show a spinner while running; a row is only drawn
        # later (in the finished branch) if the stage ends in a problem state.
        if collapse:
            log.debug(f"[EventListener CLI] Suppressing spinner for collapsed stage: {stage.name}")
            return
        # Only add the stage if it doesn't already exist
        if not console.exists(stage_id):
            log.info(
                f"[EventListener CLI] Creating new console spinner for stage: {stage.name}, ID: {stage_id}, Level: {level}"
            )
            console.log_spinner(identifier=stage_id, message=message, level=level, start_time=stage.start_time)
        else:
            log.info(f"[EventListener CLI] Stage already exists in console: {stage.name}, ID: {stage_id}")

    # Performance tracking: log total event processing time
    event_end_time = time.time()
    processing_time_ms = (event_end_time - event_start_time) * 1000
    log.debug(
        f"[EventListener CLI] Processed stage event for {ulid}: {stage.name if stage else 'None'} (processing: {processing_time_ms:.2f}ms)"
    )


def _handle_action_event(event, console, ulid):
    """Handle action events using the new event type system."""
    action_data = event.get("data", {})
    action_id = event.get("action_id")

    if not action_data:
        log.warning(f"[EventListener CLI] No action data found in event: {event}")
        return

    try:
        # Use the event type resolver to determine event type
        event_type = event_type_resolver.resolve_event_type(action_data)
        action_type = event_type_resolver.get_action_type(event_type, action_data)

        # Debug logging with proper type information
        log.debug(
            f"[EventListener CLI] Processing action event: type={event_type.value}, action={action_type.value}, id={action_id}"
        )

        # Determine if this is a start or complete event
        is_start_event = event_type_resolver.is_start_event(event_type)
        is_complete_event = event_type_resolver.is_complete_event(event_type)

        # Compute display level from parent relationships
        level = _compute_display_level(action_data)

        if is_start_event:
            # Show spinner for action in progress with type-specific data
            display_info = get_action_display_info(action_type, action_data, is_complete=False)
            message = format_action_message(action_type, display_info)

            # Extract start time from action data for live duration tracking
            from datetime import datetime

            start_time = None
            if action_data.get('timestamp'):
                try:
                    start_time = datetime.fromisoformat(action_data['timestamp'].replace('Z', '+00:00'))
                except (ValueError, TypeError):
                    start_time = datetime.now(UTC)
            else:
                start_time = datetime.now(UTC)

            console.log_spinner(
                identifier=action_id,
                message=message,
                level=level,
                spinner='dots',
                spinner_style='bold blue',
                start_time=start_time,
            )
            log.info(f"[EventListener CLI] Action started: {action_type.value} with ID {action_id}")

        elif is_complete_event:
            # Update spinner with completion status and type-specific data
            display_info = get_action_display_info(action_type, action_data, is_complete=True)
            error_message = action_data.get('error_message') or action_data.get('error')
            message = format_action_message(action_type, display_info, error_message)

            # Determine status using shared logic
            status, result_status = determine_action_status(action_type, action_data)
            execution_time = action_data.get('execution_time')

            # Update the console
            if console.exists(action_id):
                console.log_spinner_done(
                    identifier=action_id,
                    status=status,
                    message=message,
                    result_status=result_status,
                    duration=execution_time,
                )
            else:
                # Direct log if spinner doesn't exist
                if status == StatusEnum.SUCCESS:
                    console.log_success(identifier=action_id, message=message, level=level, duration=execution_time)
                elif status == StatusEnum.TEST_FAILED or status == StatusEnum.FAILED:
                    console.log_failed(identifier=action_id, message=message, level=level, duration=execution_time)

            success = action_data.get('success', False)
            log.info(
                f"[EventListener CLI] Action completed: {action_type.value} with ID {action_id}, Success: {success}"
            )

        else:
            log.warning(f"[EventListener CLI] Unknown action event type: {event_type.value}")

    except Exception as e:
        log.error(f"[EventListener CLI] Error processing action event: {e}", exc_info=True)


def event_listener_db(ulid):
    for event in subscribe_db(ulid):
        # Handle different event types with async database operations
        event_type = event.get("type", "stage")

        if event_type == "stage":
            stage_data = event.get("data", {})
            stage_id = event.get("stage_id")
            if not stage_data:
                log.error(f"[EventListener DB] No stage data found in event: {event}")
                continue
            try:
                stage = Stage.from_dict(stage_data)
            except (KeyError, ValueError, TypeError, cattrs.BaseValidationError) as e:
                # One unreadable event must not end the listener: every later event would be lost.
                log.error(f"[EventListener DB] Cannot read stage event {stage_id}: {e}", exc_info=True)
                continue

            # Queue database operation for async processing
            _queue_db_operation('stage_update', stage=stage, ulid=ulid, stage_id=stage_id)
            log.debug(f"[EventListener DB] Queued stage event for {ulid}: {stage.name if stage else 'None'}")

            # ALSO store action substages (find/execute) as action events for better integration
            if stage.name in ['action_find', 'action_execute']:
                # Convert stage to action event data
                action_data = {
                    'action_description': stage.description if hasattr(stage, 'description') else stage.msg,
                    'success': stage.status == 2,  # StatusEnum.SUCCESS = 2
                    'execution_time': None,  # Could calculate from start/end times if needed
                    'timestamp': stage.start_time.isoformat() if stage.start_time else None,
                }

                _queue_db_operation('action_event', action_data=action_data, action_id=stage_id, ulid=ulid)
                log.debug(f"[EventListener DB] Queued substage as action event: {stage.name}")

        elif event_type == "action":
            # Store action events in the database for flow console history
            action_data = event.get("data", {})
            action_id = event.get("action_id")

            if not action_data:
                log.error(f"[EventListener DB] No action data found in event: {event}")
                continue

            try:
                from adare.types.event_types import event_type_resolver

                # Determine if this is a test event
                resolved_event_type = event_type_resolver.resolve_event_type(action_data)
                action_type = event_type_resolver.get_action_type(resolved_event_type)

                # The emitted event's ``parent_event_id`` is the enclosing action's
                # key (an event_group_id), not an event id: it is stored as
                # Event.parent_group_id.
                parent_group_id = action_data.get('parent_event_id')

                if action_type.value == 'test':
                    # Queue test event for async processing
                    _queue_db_operation(
                        'test_event',
                        action_data=action_data,
                        action_id=action_id,
                        ulid=ulid,
                        parent_group_id=parent_group_id,
                    )
                    log.debug(f"[EventListener DB] Queued test event in database: {action_id}")
                else:
                    # Queue action event for async processing
                    _queue_db_operation(
                        'action_event',
                        action_data=action_data,
                        action_id=action_id,
                        ulid=ulid,
                        parent_group_id=parent_group_id,
                    )
                    log.debug(f"[EventListener DB] Queued action event in database: {action_id}")
            except Exception as e:
                log.error(f"[EventListener DB] Failed to queue action event {action_id}: {e}", exc_info=True)
        else:
            log.warning(f"[EventListener DB] Unknown event type: {event_type}")

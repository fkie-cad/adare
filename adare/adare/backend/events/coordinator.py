import logging
import queue
import threading
import time

from adare.backend.events.pubsub import wait_until_processed
from adare.types.stages import Stage

log = logging.getLogger(__name__)

# Last item of the queue: the worker ends once it has handled everything before it.
_STOP = object()


class StageEventCoordinator:
    """
    Thread-safe coordinator for stage events that prevents duplicate messages
    and ensures proper parent-child stage relationship handling.

    One coordinator serves every run of the process (the web API can run several at
    once). Each start names its user, usually the run ULID; the worker ends with the
    last user, and what is remembered about stages is kept per run.
    """

    def __init__(self):
        self._event_queue = queue.Queue()
        self._active_stages: dict[tuple[str, str], str] = {}  # (run ulid, stage_name) -> stage_id mapping
        self._stage_hierarchy: dict[str, str] = {}  # child_stage_id -> parent_stage_id
        self._processed_events: set[tuple[str, str]] = set()  # (run ulid, event key), for deduplication
        self._users: set[str] = set()
        self._lock = threading.RLock()  # Use RLock for nested locking
        self._worker_thread: threading.Thread | None = None
        self._started = False

    def start(self, user: str = 'default'):
        """Start the event coordinator worker thread, or join it if it runs for another user."""
        with self._lock:
            self._users.add(user)
            if self._started:
                log.debug(f"StageEventCoordinator already started, now also used by {user}")
                return

            # A new queue: the worker of an earlier start may still be emptying the old one.
            self._event_queue = queue.Queue()
            self._worker_thread = threading.Thread(
                target=self._process_events, args=(self._event_queue,), daemon=True, name="StageEventCoordinator"
            )
            self._worker_thread.start()
            self._started = True
            log.debug("StageEventCoordinator started")

    def stop(self, user: str = 'default'):
        """Stop for this user. The last one ends the worker thread, after it handled the queued events."""
        with self._lock:
            if not self._started:
                return
            self._users.discard(user)
            self._forget_run(user)
            if self._users:
                log.debug(f"StageEventCoordinator keeps running for {len(self._users)} other user(s)")
                return
            self._started = False
            worker = self._worker_thread
            self._event_queue.put(_STOP)

        # Not under the lock: the worker takes it for every stage event it still has to handle.
        if worker is not None:
            worker.join(timeout=5.0)
            if worker.is_alive():
                log.warning("StageEventCoordinator worker thread did not stop gracefully")
        with self._lock:
            if not self._started:
                self.clear_state()
        log.debug("StageEventCoordinator stopped")

    def _forget_run(self, ulid: str):
        self._active_stages = {key: value for key, value in self._active_stages.items() if key[0] != ulid}
        self._processed_events = {key for key in self._processed_events if key[0] != ulid}

    def _enqueue(self, event_data: dict, description: str):
        # Checked and queued under the lock, so nothing lands behind the _STOP of stop().
        with self._lock:
            if not self._started:
                log.warning(f"StageEventCoordinator not started, dropping event: {description}")
                return
            self._event_queue.put(event_data)
        log.debug(f"Queued event: {description}")

    def emit_stage_event(self, ulid: str, stage: Stage, stage_id: str):
        """
        Thread-safe stage event emission.

        Args:
            ulid: Experiment run ULID
            stage: Stage instance
            stage_id: Unique stage identifier
        """
        event_data = {'type': 'stage', 'ulid': ulid, 'stage': stage, 'stage_id': stage_id, 'timestamp': time.time()}
        self._enqueue(event_data, f"{stage.name} ({stage_id})")

    def wait_for_queue_drain(self, timeout: float = 0.1) -> bool:
        """
        Wait until every queued event has been published.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            True if every event was published, False if timeout reached
        """
        return wait_until_processed(self._event_queue, time.monotonic() + timeout)

    def emit_action_event(self, ulid: str, action_event, action_id: str):
        """
        Thread-safe action event emission.

        Args:
            ulid: Experiment run ULID
            action_event: ActionEvent instance
            action_id: Unique action identifier
        """
        event_data = {
            'type': 'action',
            'ulid': ulid,
            'action_event': action_event,
            'action_id': action_id,
            'timestamp': time.time(),
        }
        self._enqueue(event_data, f"{action_event.action_type} ({action_id})")

    def _process_events(self, events: queue.Queue):
        """Single-threaded event processor that handles deduplication and ordering."""
        from adare.backend.events.pubsub import publish

        log.debug("StageEventCoordinator worker thread started")
        while (event := events.get()) is not _STOP:
            try:
                if event['type'] == 'stage':
                    if self._should_process_event(event):
                        self._publish_stage_event(event, publish)
                elif event['type'] == 'action':
                    self._publish_action_event(event, publish)
            except Exception as e:
                log.error(f"Error processing stage event: {e}", exc_info=True)
            finally:
                events.task_done()
        events.task_done()

        log.debug("StageEventCoordinator worker thread stopped")

    def _should_process_event(self, event: dict) -> bool:
        """
        Determine if an event should be processed to avoid duplicates.

        Args:
            event: Event data dictionary

        Returns:
            True if event should be processed, False otherwise
        """
        ulid = event['ulid']
        stage = event['stage']
        stage_id = event['stage_id']
        stage_name = stage.name

        with self._lock:
            # Create unique event identifier
            is_start_event = stage.start_time and not stage.end_time
            is_end_event = stage.end_time is not None
            event_type = "start" if is_start_event else "end"
            event_key = (ulid, f"{stage_name}:{stage_id}:{event_type}")

            # Check for duplicate events
            if event_key in self._processed_events:
                log.debug(f"Skipping duplicate event: {event_key[1]}")
                return False

            # For parent stages, check if we already have an active instance
            is_parent_stage = not (hasattr(stage, 'parent') and stage.parent)
            if is_parent_stage and is_start_event:
                existing_stage_id = self._active_stages.get((ulid, stage_name))
                if existing_stage_id and existing_stage_id != stage_id:
                    log.debug(f"Skipping duplicate parent stage start: {stage_name}")
                    return False

            # Mark event as processed
            self._processed_events.add(event_key)

            # Update active stages tracking
            if is_start_event:
                self._active_stages[ulid, stage_name] = stage_id
                log.debug(f"Started tracking stage: {stage_name} ({stage_id})")
            elif is_end_event:
                removed_id = self._active_stages.pop((ulid, stage_name), None)
                if removed_id:
                    log.debug(f"Stopped tracking stage: {stage_name} ({removed_id})")

            return True

    def _publish_stage_event(self, event: dict, publish_func):
        """
        Publish a stage event to the pubsub system.

        Args:
            event: Event data dictionary
            publish_func: Publish function to use
        """
        try:
            stage = event['stage']

            # Filter hidden stages from CLI display (still go to database)
            if stage.should_hide():
                log.debug(f"Filtering hidden stage from CLI: {stage.name} ({event['stage_id']})")
                # Import here to avoid circular dependency
                from adare.backend.events.pubsub import publish_db

                # Publish ONLY to database for audit trail
                publish_db(
                    event['ulid'],
                    {
                        "type": "stage",
                        "data": stage.to_dict(),
                        "stage_id": event['stage_id'],
                    },
                )
                return

            # Publish to both CLI and database for visible stages
            publish_func(
                event['ulid'],
                {
                    "type": "stage",
                    "data": stage.to_dict(),
                    "stage_id": event['stage_id'],
                },
            )
            log.debug(f"Published stage event: {stage.name} ({event['stage_id']})")
        except Exception as e:
            log.error(f"Failed to publish stage event: {e}", exc_info=True)

    def _publish_action_event(self, event: dict, publish_func):
        """
        Publish an action event to the pubsub system.

        Args:
            event: Event data dictionary
            publish_func: Publish function to use
        """
        try:
            publish_func(
                event['ulid'],
                {
                    "type": "action",
                    "data": event['action_event'].to_dict(),
                    "action_id": event['action_id'],
                },
            )
            log.debug(f"Published action event: {event['action_event'].action_type} ({event['action_id']})")
        except Exception as e:
            log.error(f"Failed to publish action event: {e}", exc_info=True)

    def get_active_stages(self) -> dict[tuple[str, str], str]:
        """Get currently active stages (for debugging)."""
        with self._lock:
            return self._active_stages.copy()

    def clear_state(self):
        """Clear internal state (useful for testing)."""
        with self._lock:
            self._active_stages.clear()
            self._stage_hierarchy.clear()
            self._processed_events.clear()
            log.debug("StageEventCoordinator state cleared")


# Global coordinator instance
_stage_coordinator: StageEventCoordinator | None = None
_coordinator_lock = threading.Lock()


def get_stage_coordinator() -> StageEventCoordinator:
    """Get the global stage event coordinator instance."""
    global _stage_coordinator

    with _coordinator_lock:
        if _stage_coordinator is None:
            _stage_coordinator = StageEventCoordinator()
        return _stage_coordinator


def start_stage_coordinator(user: str = 'default'):
    """Start the global stage event coordinator for ``user`` (a run ULID)."""
    get_stage_coordinator().start(user)


def stop_stage_coordinator(user: str = 'default'):
    """Stop the global stage event coordinator for ``user``; it keeps running for the others."""
    get_stage_coordinator().stop(user)

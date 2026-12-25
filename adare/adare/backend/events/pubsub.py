import time
from collections import defaultdict
from collections.abc import Generator
from queue import Queue

cli_queues: dict[str, Queue] = defaultdict(Queue)
db_queues: dict[str, Queue] = defaultdict(Queue)

# Ends the subscription that reads it.
_END = object()


def publish_cli(ulid: str, message: dict) -> None:
    cli_queues[ulid].put(message)


def subscribe_cli(ulid: str) -> Generator[dict]:
    return _messages(cli_queues[ulid])


def publish_db(ulid: str, message: dict) -> None:
    db_queues[ulid].put(message)


def subscribe_db(ulid: str) -> Generator[dict]:
    return _messages(db_queues[ulid])


def publish(ulid: str, message: dict) -> None:
    publish_cli(ulid, message)
    publish_db(ulid, message)


def _messages(queue: Queue) -> Generator[dict]:
    """The messages of a queue until :func:`end_subscription`; one counts as done when the next is asked for."""
    while True:
        message = queue.get()
        try:
            if message is _END:
                return
            yield message
        finally:
            queue.task_done()


def end_subscription(queue: Queue) -> None:
    """End the subscription of this queue after the messages that are already in it."""
    queue.put(_END)


def forget(ulid: str) -> None:
    """Drop the queues of a finished run."""
    cli_queues.pop(ulid, None)
    db_queues.pop(ulid, None)


def wait_until_processed(queue: Queue, deadline: float) -> bool:
    """``queue.join()`` that gives up at ``deadline`` (``time.monotonic()``) and then returns False."""
    with queue.all_tasks_done:
        return queue.all_tasks_done.wait_for(
            lambda: not queue.unfinished_tasks, timeout=max(0.0, deadline - time.monotonic())
        )

"""Cleanup deadlines must not wait indefinitely for cancellation acknowledgement."""
import asyncio
from contextlib import suppress


async def bounded_close(awaitable, seconds):
    task = asyncio.create_task(awaitable)
    try:
        done, pending = await asyncio.wait({task}, timeout=seconds)
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(observe_cleanup)
        raise
    if pending:
        task.cancel()
        # Observe any eventual exception without extending the caller's deadline.
        task.add_done_callback(observe_cleanup)
        return False
    with suppress(Exception, asyncio.CancelledError):
        task.result()
    return True


def observe_cleanup(task):
    with suppress(Exception, asyncio.CancelledError):
        task.result()

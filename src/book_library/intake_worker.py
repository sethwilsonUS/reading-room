"""Lifecycle adapter for the existing localhost service's durable intake queue."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging

from starlette.concurrency import run_in_threadpool

from .intake import _open_worker_lock, flush_pending_refreshes, run_next

LOG = logging.getLogger(__name__)


async def _loop(library, stop):
    while not stop.is_set():
        try:
            progressed = await run_in_threadpool(run_next, library)
        except Exception:
            # No provider body, source text, or credentials in server logs.
            LOG.error('The intake worker stopped a stage; its durable progress is retained.')
            progressed = False
        if not progressed:
            try:
                await asyncio.wait_for(stop.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass


@contextlib.asynccontextmanager
async def worker_lifespan(library):
    """Only pre-authorized durable jobs run; a page view never creates one."""
    stop = asyncio.Event()
    alive_lock = _open_worker_lock(library.state / 'intake-worker-alive.lock')
    alive_claimed = False
    try:
        try:
            fcntl.flock(alive_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            alive_claimed = True
        except BlockingIOError:
            alive_claimed = False
        task = asyncio.create_task(_loop(library, stop))
        try:
            yield
        finally:
            stop.set()
            # Requests already started have their existing bounded deadlines. A
            # process kill leaves a running attempt for explicit recovery, not replay.
            await task
            await run_in_threadpool(flush_pending_refreshes, library)
    finally:
        if alive_claimed:
            try:
                fcntl.flock(alive_lock, fcntl.LOCK_UN)
            except OSError:
                pass
        alive_lock.close()

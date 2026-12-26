"""Lets long loops report progress and stop between items.

Services wrap their loops with ``track(items)``. Outside the job queue (CLI, tests) it
just yields the items. Inside a queue worker, the current monitor hears about every item
and can end the loop early; the service then finishes normally with what it has done.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Protocol, TypeVar

T = TypeVar("T")


class Monitor(Protocol):
    def update(self, done: int, total: int, *, force: bool = False) -> None: ...

    def should_stop(self) -> bool: ...


_monitor: ContextVar[Monitor | None] = ContextVar("job_monitor", default=None)


@contextmanager
def monitored_by(monitor: Monitor) -> Iterator[None]:
    token = _monitor.set(monitor)
    try:
        yield
    finally:
        _monitor.reset(token)


def track(items: Sequence[T]) -> Iterator[T]:
    monitor = _monitor.get()
    if monitor is None:
        yield from items
        return

    total = len(items)
    done = 0
    monitor.update(done, total, force=True)
    try:
        for item in items:
            if monitor.should_stop():
                return
            try:
                yield item
            finally:
                # Also runs when the service breaks out of its loop on this item.
                done += 1
                monitor.update(done, total)
    finally:
        monitor.update(done, total, force=True)

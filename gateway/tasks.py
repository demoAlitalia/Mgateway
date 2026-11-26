"""Background task supervisor.

Every long-running loop is registered here instead of being created ad-hoc with
``asyncio.create_task`` so that failures are visible (logged, counted, exposed
via ``/admin/tasks``) rather than silently swallowed by a bare ``except``.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from . import metrics


@dataclass
class TaskState:
    name: str
    fn: Callable[[], Awaitable[None]]
    interval: float | Callable[[], float]
    last_run: float | None = None
    last_ok: float | None = None
    last_error: str | None = None
    runs: int = 0
    failures: int = 0
    next_run: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    def interval_seconds(self) -> float:
        value = self.interval() if callable(self.interval) else self.interval
        return max(1.0, float(value))

    def view(self) -> dict:
        now = time.time()
        return {
            "name": self.name,
            "running": bool(self.task and not self.task.done()),
            "runs": self.runs,
            "failures": self.failures,
            "last_run": self.last_run,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
            "next_run_in_s": round(max(0.0, (self.next_run or now) - now), 1),
        }


_registry: dict[str, TaskState] = {}


def register(name: str, fn: Callable[[], Awaitable[None]],
             interval: float | Callable[[], float]) -> TaskState:
    state = TaskState(name=name, fn=fn, interval=interval)
    _registry[name] = state
    return state


async def _loop(state: TaskState) -> None:
    backoff = 0
    while True:
        started = time.time()
        try:
            await state.fn()
            state.last_ok = time.time()
            state.last_error = None
            backoff = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - surfaced via status/metrics
            state.last_error = f"{type(exc).__name__}: {exc}"
            state.failures += 1
            metrics.TASK_FAILURES.inc({"task": state.name})
            backoff = min(300, 30 * (2 ** min(state.failures, 4)))
        state.runs += 1
        state.last_run = started
        delay = backoff or state.interval_seconds()
        state.next_run = time.time() + delay
        await asyncio.sleep(delay)


def start_all() -> list[asyncio.Task]:
    tasks = []
    for state in _registry.values():
        state.task = asyncio.create_task(_loop(state), name=f"gw-task:{state.name}")
        tasks.append(state.task)
    return tasks


async def stop_all() -> None:
    tasks = [s.task for s in _registry.values() if s.task]
    for task in tasks:
        task.cancel()
    for task in tasks:
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    for state in _registry.values():
        state.task = None


def status() -> list[dict]:
    return [state.view() for state in sorted(_registry.values(), key=lambda s: s.name)]

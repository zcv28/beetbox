"""Things beetbox does on its own now and then: one thread, a list of tasks.

When each last ran is kept in the state database, so a restart neither repeats nor skips
one. A task that takes a while puts a job in the queue instead of working here.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from .state import State

log = logging.getLogger("beetbox.schedule")

META_KEY = "schedule"


class Scheduler:
    def __init__(self, state: State, interval: float = 60):
        self.state = state
        self.interval = interval
        self._tasks: dict[str, tuple[Callable[[], float], Callable[[], None]]] = {}
        self._stop = threading.Event()

    def add(self, name: str, every: Callable[[], float], run: Callable[[], None]) -> None:
        """``every`` says how many seconds between runs, asked each time (0: off)."""
        self._tasks[name] = (every, run)

    def last(self, name: str) -> float:
        return float((self.state.meta(META_KEY) or {}).get(name) or 0)

    def tick(self, now: float | None = None) -> list[str]:
        """Run what is due. Returns their names."""
        now = now or time.time()
        ran = []
        for name, (every, run) in self._tasks.items():
            try:
                wait = every()
                # A clock set back must not hold a task up until it catches up.
                if not wait or 0 <= now - self.last(name) < wait:
                    continue
                # Noted first: one that fails waits for its next turn too.
                self.state.edit_meta(META_KEY, lambda m, name=name: m.update({name: now}))
                run()
                ran.append(name)
            except Exception:  # one task must not stop the others
                log.exception("scheduled %s", name)
        return ran

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def start(self) -> None:
        threading.Thread(target=self._run, name="beetbox-schedule", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

"""One place for the small background jobs outside the update pipeline.

The window uses this for copying download links, self-update and drag-and-drop
installs. Each job has a key, a cooperative cancellation token and a result
that is always delivered on the UI thread — including failures — so the UI
can never stay stuck waiting for a signal that never arrives.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..core.cancellation import CancellationToken


@dataclass(frozen=True)
class TaskResult:
    ok: bool
    value: Any = None
    error: BaseException | None = None


class _Signals(QObject):
    result = Signal(str, object)
    finished = Signal(str)


class _Job(QRunnable):
    def __init__(self, key: str, fn: Callable[[CancellationToken], Any],
                 token: CancellationToken, signals: _Signals) -> None:
        super().__init__()
        self.key = key
        self.fn = fn
        self.token = token
        self.signals = signals

    def run(self) -> None:
        try:
            result = TaskResult(True, self.fn(self.token))
        except Exception as exc:
            result = TaskResult(False, None, exc)
        self.signals.result.emit(self.key, result)
        self.signals.finished.emit(self.key)


class BackgroundTasks(QObject):
    """Keyed, cancellable background jobs with UI-thread completion."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._signals = _Signals()
        self._signals.result.connect(self._on_result)
        self._signals.finished.connect(self._on_finished)
        self._tokens: dict[str, CancellationToken] = {}
        self._callbacks: dict[str, Callable[[TaskResult], None]] = {}
        self._lock = threading.Lock()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(4)

    def submit(self, key: str, fn: Callable[[CancellationToken], Any],
               on_done: Callable[[TaskResult], None]) -> bool:
        """Run ``fn(token)``, unless ``key`` is already busy. Returns whether started."""
        with self._lock:
            if key in self._tokens:
                return False
            token = CancellationToken()
            self._tokens[key] = token
            self._callbacks[key] = on_done
        self.pool.start(_Job(key, fn, token, self._signals))
        return True

    def _on_result(self, key: str, result: TaskResult) -> None:
        with self._lock:
            callback = self._callbacks.get(key)
        if callback is not None:
            callback(result)

    def _on_finished(self, key: str) -> None:
        with self._lock:
            self._tokens.pop(key, None)
            self._callbacks.pop(key, None)

    # -------------------------------------------------------------- lifecycle
    def is_active(self, key: str) -> bool:
        with self._lock:
            return key in self._tokens

    def cancel(self, key: str) -> None:
        with self._lock:
            token = self._tokens.get(key)
        if token is not None:
            token.cancel()

    def cancel_all(self) -> None:
        with self._lock:
            tokens = list(self._tokens.values())
        for token in tokens:
            token.cancel()

    def wait_for_done(self, msecs: int = 5000) -> None:
        self.pool.waitForDone(msecs)

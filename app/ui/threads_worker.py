from __future__ import annotations

import logging
from typing import Any, Callable

from PySide6.QtCore import QObject, QThread, Signal

logger = logging.getLogger(__name__)


class ThreadsTaskThread(QThread):
    """Chạy một tác vụ nặng (Playwright/ThreadsService) ngoài UI thread."""

    succeeded = Signal(object)
    failed = Signal(object)

    _active: set["ThreadsTaskThread"] = set()

    def __init__(self, task: Callable[[], Any], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._task = task
        self._result: Any = None
        self._error: Exception | None = None
        self.finished.connect(self._on_finished)

    def start(self, priority: QThread.Priority = QThread.Priority.InheritPriority) -> None:  # noqa: A003
        ThreadsTaskThread._active.add(self)
        super().start(priority)

    def run(self) -> None:
        self._result = None
        self._error = None
        try:
            self._result = self._task()
        except Exception as exc:  # noqa: BLE001
            logger.exception("Tác vụ Threads thất bại")
            self._error = exc

    def _on_finished(self) -> None:
        # Chỉ phát kết quả sau khi run() đã thoát hoàn toàn và giải phóng tài nguyên Playwright.
        try:
            if self._error is not None:
                self.failed.emit(self._error)
            else:
                self.succeeded.emit(self._result)
        finally:
            ThreadsTaskThread._active.discard(self)
            self.deleteLater()

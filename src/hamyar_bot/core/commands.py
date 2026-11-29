"""Cooperative deadlines and progress for a single background AI command."""

import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field


class CommandTimedOut(TimeoutError):
    pass


@dataclass
class CommandRun:
    timeout_seconds: float
    started_at: float = field(default_factory=time.monotonic)
    cancelled: threading.Event = field(default_factory=threading.Event)
    completed_calls: int = 0
    expected_calls: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def remaining(self):
        return max(0.0, self.timeout_seconds - (time.monotonic() - self.started_at))

    def check(self):
        if self.cancelled.is_set() or self.remaining <= 0:
            raise CommandTimedOut(
                "زمان پردازش این درخواست بیش از حد طول کشید. "
                "نتیجه قبلی و پیام‌های جدید برای تلاش بعدی محفوظ هستند."
            )

    def set_expected_calls(self, count):
        with self._lock:
            self.expected_calls = count

    def call_completed(self):
        with self._lock:
            self.completed_calls += 1

    def progress_text(self, action_name, *, queued=False):
        elapsed = int(time.monotonic() - self.started_at)
        if queued:
            return f"⏳ {action_name} در صف پردازش است؛ {elapsed} ثانیه گذشته."
        with self._lock:
            completed, expected = self.completed_calls, self.expected_calls
        detail = f"؛ {completed} از {expected} فراخوانی انجام شده" if expected else ""
        return f"⏳ {action_name} در حال پردازش است{detail}؛ {elapsed} ثانیه گذشته."


CURRENT_COMMAND = ContextVar("current_ai_command", default=None)


def set_expected_calls(count):
    run = CURRENT_COMMAND.get()
    if run is not None:
        run.set_expected_calls(count)

"""UI-independent, best-effort observations. Never drive business decisions."""
from dataclasses import dataclass
from typing import Optional
import logging
import threading


@dataclass(frozen=True)
class ProgressEvent:
    kind: str
    name: str = ""
    total: Optional[int] = None
    status: str = ""
    unit: str = "项"
    completed: Optional[int] = None
    key: str = ""
    failed: Optional[int] = None  # activity: how many failed / were skipped (completed: how many went through)
    skipped: Optional[int] = None


class Reporter:
    def __init__(self, on_progress=None):
        self.callback = on_progress

    def emit(self, kind, name="", total=None, status="", unit="项", completed=None, key=""):
        if self.callback is not None:
            try:
                self.callback(ProgressEvent(kind, str(name), total, status, unit, completed, str(key)))
            except Exception:
                # Rendering must not stop a course, retry a request or a submission.
                logging.getLogger(__name__).debug("Progress observer failed", exc_info=True)

    def begin(self, name, total=None, unit="项"):
        self.emit("begin", name, total=total, unit=unit)

    def add_total(self, count):
        self.emit("add_total", total=count)

    def detail(self, name):
        self.emit("detail", name)

    def result(self, name, status):
        self.emit("result", name, status=status)

    def resources(self, name, completed, total=None):
        self.emit("resources", name, total=total, completed=completed, unit="项资源")

    def questions(self, name, completed, total=None):
        self.emit("questions", name, total=total, completed=completed, unit="题")

    def unit(self, key, name, state):
        """One learning unit changed state: running, done, skipped or failed."""
        self.emit("unit", name, status=state, key=key)

    def activity(self, key, name, status, *, done=None, failed=None, skipped=None):
        """How a course activity ended (key: discussion / evaluation), for the site's 时间线 and rerun checks."""
        if self.callback is not None:
            try:
                self.callback(ProgressEvent("activity", str(name), None, status, "项", done, str(key), failed, skipped))
            except Exception:
                logging.getLogger(__name__).debug("Progress observer failed", exc_info=True)


def child_thread_name(kind):
    """Name a helper thread after the thread starting it, so the web UI can tell which job logged a line."""
    return f"{threading.current_thread().name}/{kind}"

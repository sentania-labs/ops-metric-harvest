"""Independent, cancellable Qt jobs. Results cross to the UI only by signals."""
from threading import Event
from PySide6.QtCore import QThread, Signal
from ..engine import Cancelled


class Worker(QThread):
    succeeded = Signal(object)
    failed = Signal(object)
    update = Signal(object)

    def __init__(self, work, parent=None):
        super().__init__(parent)
        self.work = work
        self.cancelled = Event()

    def cancel(self):
        self.cancelled.set()

    def run(self):
        try:
            self.succeeded.emit(self.work(self.cancelled.is_set, self.update.emit))
        except Cancelled:
            self.failed.emit(Cancelled())
        except Exception as exc:
            self.failed.emit(exc)
        finally:
            self.work = None

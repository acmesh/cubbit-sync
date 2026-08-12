"""Qt bridge: runs engine cycles off the GUI thread and reports back as signals."""

from __future__ import annotations

from PyQt5.QtCore import QThread, pyqtSignal

from .engine import Plan, Reporter, Result, SyncAborted, SyncEngine
from .rclone import RcloneError, TransferStats
from .state import SyncLock

MODE_PREVIEW = "preview"     # plan only, change nothing
MODE_SYNC = "sync"           # plan, safety-check, apply
MODE_APPLY = "apply"         # apply a plan the user already approved
MODE_ADOPT = "adopt"         # record current state as the baseline, transfer nothing


class SyncWorker(QThread):
    log_line = pyqtSignal(str)
    file_event = pyqtSignal(str, str, str)          # kind, path, detail
    phase_changed = pyqtSignal(str, int, int)       # name, current, total
    transfer_stats = pyqtSignal(object)             # TransferStats
    planned = pyqtSignal(object)                    # Plan
    cycle_done = pyqtSignal(object, object)         # Plan, Result
    adopted = pyqtSignal(int)
    blocked = pyqtSignal(object, str)               # Plan, reason
    failed = pyqtSignal(str)

    def __init__(self, engine: SyncEngine, mode: str, plan: Plan | None = None,
                 lock_path=None):
        super().__init__()
        self.engine = engine
        self.mode = mode
        self.plan = plan
        self.lock_path = lock_path
        self._cancel = False
        self.engine.reporter = _SignalReporter(self)

    def cancel(self) -> None:
        self._cancel = True

    def is_cancelled(self) -> bool:
        return self._cancel

    def run(self) -> None:
        lock = SyncLock(self.lock_path) if self.lock_path else None
        if lock and not lock.acquire():
            self.failed.emit(
                "Another CubbitSync process is already syncing this directory."
            )
            return
        try:
            self._run_mode()
        except SyncAborted as exc:
            self.blocked.emit(self.plan, str(exc))
        except RcloneError as exc:
            detail = f"\n{exc.output}" if exc.output else ""
            self.failed.emit(f"{exc}{detail}")
        except Exception as exc:                       # pragma: no cover - defensive
            self.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            if lock:
                lock.release()

    def _run_mode(self) -> None:
        if self.mode == MODE_ADOPT:
            self.adopted.emit(self.engine.adopt_baseline())
            return

        if self.mode == MODE_PREVIEW:
            plan, _local, _remote, _ignored = self.engine.plan_cycle()
            self.plan = plan
            self.planned.emit(plan)
            self.phase_changed.emit("Idle", 0, 0)
            return

        if self.mode == MODE_APPLY:
            if self.plan is None:
                self.failed.emit("no plan to apply")
                return
            self._apply_and_verify(self.plan)
            return

        # MODE_SYNC
        plan, _local, _remote, _ignored = self.engine.plan_cycle()
        self.plan = plan
        self.planned.emit(plan)

        if plan.is_empty():
            self.phase_changed.emit("Idle", 0, 0)
            self.cycle_done.emit(plan, Result())
            return

        problems = self.engine.check_safety(plan, plan.local_count)
        if problems:
            self.blocked.emit(plan, "; ".join(problems))
            return

        self._apply_and_verify(plan)

    def _apply_and_verify(self, plan: Plan) -> None:
        result = self.engine.apply(plan)
        if not result.cancelled:
            self.engine.verify_and_rebaseline(result)
        self.phase_changed.emit("Idle", 0, 0)
        self.cycle_done.emit(plan, result)


class _SignalReporter(Reporter):
    """Turns engine callbacks into Qt signals on the owning worker."""

    def __init__(self, worker: SyncWorker):
        self.worker = worker

    def log(self, message: str) -> None:
        self.worker.log_line.emit(message)

    def event(self, kind: str, path: str, detail: str = "") -> None:
        self.worker.file_event.emit(kind, path, detail)

    def phase(self, name: str, current: int = 0, total: int = 0) -> None:
        self.worker.phase_changed.emit(name, current, total)

    def stats(self, stats: TransferStats) -> None:
        self.worker.transfer_stats.emit(stats)

    def cancelled(self) -> bool:
        return self.worker.is_cancelled()

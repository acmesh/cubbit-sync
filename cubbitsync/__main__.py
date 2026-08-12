"""Entry point: `python3 -m cubbitsync` or the installed `cubbit-sync` launcher."""

from __future__ import annotations

import argparse
import sys

from . import APP_NAME, APP_VERSION
from .config import CONFIG_FILE, FILTERS_FILE, STATE_DB, Config, machine_id
from .filters import Filters
from .rclone import Rclone
from .state import State


def _bootstrap() -> tuple[Config, Filters, State, Rclone]:
    cfg = Config()
    if not CONFIG_FILE.exists():
        cfg.save()

    filters = Filters.load(FILTERS_FILE)
    if not FILTERS_FILE.exists():
        filters.save(FILTERS_FILE)

    state = State(STATE_DB)
    rclone = Rclone(cfg["rclone_binary"], cfg["rclone_config"])
    return cfg, filters, state, rclone


def run_cli(args: argparse.Namespace) -> int:
    """Headless preview/sync, useful over SSH and for cron."""
    from .engine import Reporter, SyncEngine, SyncAborted
    from .state import SyncLock
    from .config import DATA_DIR

    cfg, filters, state, rclone = _bootstrap()

    class PrintReporter(Reporter):
        def log(self, message: str) -> None:
            print(message, file=sys.stderr)

        def event(self, kind: str, path: str, detail: str = "") -> None:
            if args.verbose:
                print(f"{kind:<16} {path} {detail}".rstrip())

        def phase(self, name: str, current: int = 0, total: int = 0) -> None:
            if name != "Idle":
                suffix = f" {current}/{total}" if total else ""
                print(f"── {name}{suffix}", file=sys.stderr)

    engine = SyncEngine(cfg, filters, state, rclone, machine_id(), PrintReporter())

    lock = SyncLock(DATA_DIR / "sync.lock")
    if not lock.acquire():
        print("another CubbitSync process is syncing this directory", file=sys.stderr)
        return 4

    try:
        plan, _local, _remote, _ignored = engine.plan_cycle()
        print(f"plan: {plan.summary()}")
        if args.dry_run or plan.is_empty():
            for action in plan.all_actions[:200]:
                print(f"  {action.kind:<16} {action.describe()}")
            if len(plan.all_actions) > 200:
                print(f"  … and {len(plan.all_actions) - 200} more")
            return 0

        problems = engine.check_safety(plan, plan.local_count)
        if problems and not args.force:
            print("aborted: " + "; ".join(problems), file=sys.stderr)
            return 3

        result = engine.apply(plan)
        if not result.cancelled:
            engine.verify_and_rebaseline(result)
        print(result.summary())
        return 0 if result.ok else 1
    except SyncAborted as exc:
        print(f"aborted: {exc}", file=sys.stderr)
        return 3
    finally:
        lock.release()
        state.close()


def run_gui() -> int:
    from PyQt5.QtWidgets import QApplication

    from .gui import MainWindow

    cfg, filters, state, rclone = _bootstrap()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setQuitOnLastWindowClosed(False)

    window = MainWindow(cfg, filters, state, rclone)
    if not cfg["start_minimized"]:
        window.show()
    return app.exec_()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cubbit-sync",
        description=f"{APP_NAME} {APP_VERSION} — bidirectional sync for Cubbit / rclone remotes",
    )
    parser.add_argument("--version", action="version",
                        version=f"{APP_NAME} {APP_VERSION}")
    parser.add_argument("--cli", action="store_true",
                        help="run one sync cycle in the terminal instead of the GUI")
    parser.add_argument("--dry-run", action="store_true",
                        help="with --cli: show the plan and exit without changing anything")
    parser.add_argument("--force", action="store_true",
                        help="with --cli: run even if a safety limit is exceeded")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="with --cli: print every file action")
    args = parser.parse_args(argv)

    if args.cli or args.dry_run:
        args.cli = True
        return run_cli(args)
    return run_gui()


if __name__ == "__main__":
    sys.exit(main())

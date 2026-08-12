"""Local filesystem watcher built on `inotifywait`.

Kept free of Qt so the engine and the watcher can be driven from a script as
well as from the GUI.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Callable

WATCHED_EVENTS = "close_write,create,delete,move,moved_to,moved_from"

_LIMIT_HINT = (
    "inotify ran out of watches. Raise the kernel limit with:\n"
    "  echo 'fs.inotify.max_user_watches=524288' | "
    "sudo tee /etc/sysctl.d/60-inotify.conf && sudo sysctl --system\n"
    "…or add more ignore patterns in the Filters tab so fewer directories "
    "need watching."
)


class FileWatcher(threading.Thread):
    """Streams local change events until `stop()` is called."""

    def __init__(
        self,
        root: Path,
        exclude_regex: str | None,
        on_change: Callable[[str], None],
        on_error: Callable[[str], None],
    ):
        super().__init__(daemon=True, name="cubbitsync-watcher")
        self.root = root
        self.exclude_regex = exclude_regex
        self.on_change = on_change
        self.on_error = on_error
        self._running = threading.Event()
        self._proc: subprocess.Popen | None = None

    @staticmethod
    def available() -> bool:
        return shutil.which("inotifywait") is not None

    def run(self) -> None:
        self._running.set()

        if not self.available():
            self.on_error(
                "inotifywait not found — install the inotify-tools package "
                "to get instant upload on local changes."
            )
            return

        args = [
            "inotifywait",
            "--recursive",
            "--monitor",
            "--quiet",
            "--event", WATCHED_EVENTS,
            "--format", "%e\t%w%f",
        ]
        if self.exclude_regex:
            args += ["--exclude", self.exclude_regex]
        args.append(str(self.root))

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self.on_error(f"could not start inotifywait: {exc}")
            return

        stderr_reader = threading.Thread(
            target=self._drain_stderr, daemon=True, name="cubbitsync-watcher-err"
        )
        stderr_reader.start()

        try:
            assert self._proc.stdout is not None
            for line in self._proc.stdout:
                if not self._running.is_set():
                    break
                line = line.rstrip("\n")
                if not line:
                    continue
                _events, _, path = line.partition("\t")
                if path:
                    try:
                        relative = str(Path(path).relative_to(self.root))
                    except ValueError:
                        relative = path
                    self.on_change(relative)
        except Exception as exc:
            if self._running.is_set():
                self.on_error(f"watcher stopped: {exc}")

    def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        for line in proc.stderr:
            text = line.strip()
            if not text or not self._running.is_set():
                continue
            lowered = text.lower()
            if "upper limit" in lowered or "no space left" in lowered:
                self.on_error(_LIMIT_HINT)
            elif "failed to watch" in lowered:
                self.on_error(text[:300])

    def stop(self) -> None:
        self._running.clear()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._proc = None

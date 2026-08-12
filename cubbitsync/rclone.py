"""Thin, batched wrapper around the rclone binary.

Everything that touches the network goes through here. Transfers are issued in
batches via `--files-from-raw` rather than one process per file: at ~230k
candidate paths, per-file process spawning would dominate the runtime.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, NamedTuple

# Matches RFC3339 with an arbitrary number of fractional digits, which is what
# rclone emits and what datetime.fromisoformat refuses to parse.
_RFC3339 = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[Tt]"
    r"(\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d+))?"
    r"(?:([Zz])|([+-])(\d{2}):(\d{2}))$"
)


class RcloneError(RuntimeError):
    """An rclone invocation failed."""

    def __init__(self, message: str, returncode: int = -1, output: str = ""):
        super().__init__(message)
        self.returncode = returncode
        self.output = output


class RemoteEntry(NamedTuple):
    size: int
    mtime: float
    hash: str | None


@dataclass
class TransferStats:
    bytes_done: int = 0
    bytes_total: int = 0
    files_done: int = 0
    files_total: int = 0
    speed: float = 0.0
    eta: int | None = None


LogCb = Callable[[str], None]
FileCb = Callable[[str, str], None]          # (action, path)
StatsCb = Callable[[TransferStats], None]
CancelCb = Callable[[], bool]


def parse_rfc3339(value: str) -> float:
    """Parse an rclone timestamp into epoch seconds. Returns 0.0 if unparseable."""
    if not value:
        return 0.0
    m = _RFC3339.match(value.strip())
    if not m:
        return 0.0
    year, month, day, hour, minute, second = (int(m.group(i)) for i in range(1, 7))
    frac = m.group(7) or ""
    fraction = float("0." + frac) if frac else 0.0

    import calendar

    epoch = calendar.timegm((year, month, day, hour, minute, second, 0, 0, 0))
    if m.group(8) is None:      # not Z → explicit offset
        sign = -1 if m.group(9) == "-" else 1
        offset = sign * (int(m.group(10)) * 3600 + int(m.group(11)) * 60)
        epoch -= offset
    return epoch + fraction


class Rclone:
    """Stateless helper bound to one binary + config file."""

    def __init__(self, binary: str = "rclone", config_path: str = ""):
        self.binary = binary or "rclone"
        self.config_path = config_path or ""

    # ── environment ───────────────────────────────────────────────────────

    def available(self) -> bool:
        return shutil.which(self.binary) is not None

    def version(self) -> tuple[int, int, int]:
        try:
            out = subprocess.run(
                [self.binary, "version"], capture_output=True, text=True, timeout=20
            ).stdout
        except Exception:
            return (0, 0, 0)
        m = re.search(r"v(\d+)\.(\d+)(?:\.(\d+))?", out)
        if not m:
            return (0, 0, 0)
        return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))

    def _base_args(self) -> list[str]:
        args = [self.binary]
        if self.config_path:
            args += ["--config", self.config_path]
        return args

    def config_file_path(self) -> Path:
        if self.config_path:
            return Path(self.config_path)
        env = os.environ.get("RCLONE_CONFIG")
        if env:
            return Path(env)
        return Path(
            os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
        ) / "rclone" / "rclone.conf"

    def list_remotes(self) -> list[str]:
        """Remote names from rclone.conf, read directly so it works without a TTY."""
        path = self.config_file_path()
        if not path.exists():
            return []
        parser = configparser.ConfigParser()
        try:
            parser.read(path)
        except Exception:
            return []
        return list(parser.sections())

    def remote_details(self, remote_name: str) -> dict[str, str]:
        path = self.config_file_path()
        parser = configparser.ConfigParser()
        try:
            parser.read(path)
        except Exception:
            return {}
        if remote_name not in parser:
            return {}
        redacted = {"secret_access_key", "access_key_id", "token", "pass", "password"}
        return {
            k: ("<set>" if k in redacted and v else v)
            for k, v in parser[remote_name].items()
        }

    # ── read-only operations ──────────────────────────────────────────────

    def check_access(self, remote: str, timeout: int = 60) -> tuple[bool, str]:
        """Verify the remote resolves and is reachable."""
        try:
            proc = subprocess.run(
                self._base_args() + ["lsd", "--max-depth", "1", remote],
                capture_output=True, text=True, timeout=timeout,
            )
        except FileNotFoundError:
            return False, f"rclone binary not found: {self.binary}"
        except subprocess.TimeoutExpired:
            return False, f"timed out after {timeout}s contacting {remote}"
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout).strip()[:400]
        return True, "reachable"

    def lsjson(
        self,
        remote: str,
        filter_args: Iterable[str] = (),
        with_hashes: bool = True,
        server_modtime: bool = True,
        timeout: int = 900,
        on_log: LogCb | None = None,
    ) -> dict[str, RemoteEntry]:
        """Recursive file listing of `remote` as {relative path: RemoteEntry}.

        `server_modtime` trades rclone's stored mtime for the backend's own
        LastModified. On S3 that is the difference between one HEAD request per
        object and none at all — on a 30k-object bucket, minutes versus seconds.
        """
        args = self._base_args() + [
            "lsjson", "--recursive", "--fast-list", "--files-only",
            "--no-mimetype",
        ]
        if server_modtime:
            args.append("--use-server-modtime")
        if with_hashes:
            args += ["--hash", "--hash-type", "md5"]
        args += list(filter_args)
        args.append(remote)

        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise RcloneError(f"rclone binary not found: {self.binary}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RcloneError(f"listing {remote} timed out after {timeout}s") from exc

        if proc.returncode != 0:
            raise RcloneError(
                f"rclone lsjson failed (exit {proc.returncode})",
                proc.returncode,
                (proc.stderr or "").strip()[:1000],
            )

        try:
            entries = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise RcloneError(f"could not parse rclone lsjson output: {exc}") from exc

        out: dict[str, RemoteEntry] = {}
        for item in entries:
            if item.get("IsDir"):
                continue
            digest = None
            hashes = item.get("Hashes") or {}
            if hashes:
                digest = hashes.get("md5") or hashes.get("MD5") or None
                if digest == "":
                    digest = None
            out[item["Path"]] = RemoteEntry(
                size=int(item.get("Size", 0)),
                mtime=parse_rfc3339(item.get("ModTime", "")),
                hash=digest,
            )
        if on_log:
            on_log(f"listed {len(out)} object(s) on {remote}")
        return out

    def object_mtime(self, remote_path: str, timeout: int = 60) -> float | None:
        """rclone's stored mtime for one object (one HEAD request).

        Used only to break ties for objects with no usable checksum, so the
        per-object cost never applies to a whole listing.
        """
        args = self._base_args() + [
            "lsjson", "--files-only", "--no-mimetype", remote_path
        ]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except Exception:
            return None
        if proc.returncode != 0:
            return None
        try:
            entries = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError:
            return None
        if not entries:
            return None
        return parse_rfc3339(entries[0].get("ModTime", "")) or None

    def list_trash_batches(self, trash_root: str, timeout: int = 300) -> list[str]:
        """Top-level directory names under the trash prefix (one per delete batch)."""
        args = self._base_args() + ["lsjson", "--dirs-only", trash_root]
        try:
            proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        except Exception:
            return []
        if proc.returncode != 0:
            return []          # trash prefix does not exist yet — nothing to purge
        try:
            return [d["Path"] for d in json.loads(proc.stdout or "[]") if d.get("IsDir")]
        except Exception:
            return []

    # ── streaming command runner ──────────────────────────────────────────

    def _run_streaming(
        self,
        args: list[str],
        on_log: LogCb | None,
        on_file: FileCb | None,
        on_stats: StatsCb | None,
        should_cancel: CancelCb | None,
        files_total: int = 0,
    ) -> int:
        """Run rclone with JSON logging, translating each line into callbacks."""
        stats = TransferStats(files_total=files_total)
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except FileNotFoundError as exc:
            raise RcloneError(f"rclone binary not found: {self.binary}") from exc

        cancelled = False
        try:
            assert proc.stderr is not None
            for raw in proc.stderr:
                if should_cancel and should_cancel() and not cancelled:
                    cancelled = True
                    proc.terminate()
                    if on_log:
                        on_log("cancellation requested — terminating rclone")
                    continue

                line = raw.strip()
                if not line:
                    continue

                if not line.startswith("{"):
                    if on_log:
                        on_log(line[:500])
                    continue

                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    if on_log:
                        on_log(line[:500])
                    continue

                self._dispatch_event(event, stats, on_log, on_file, on_stats)
        finally:
            proc.wait()

        if cancelled:
            raise RcloneError("cancelled", -2)
        return proc.returncode

    @staticmethod
    def _dispatch_event(
        event: dict,
        stats: TransferStats,
        on_log: LogCb | None,
        on_file: FileCb | None,
        on_stats: StatsCb | None,
    ) -> None:
        msg = str(event.get("msg", "")).strip()
        obj = event.get("object")
        level = event.get("level", "info")

        raw_stats = event.get("stats")
        if isinstance(raw_stats, dict):
            stats.bytes_done = int(raw_stats.get("bytes", 0))
            stats.bytes_total = int(raw_stats.get("totalBytes", 0))
            stats.files_done = int(raw_stats.get("transfers", 0))
            stats.speed = float(raw_stats.get("speed", 0.0))
            eta = raw_stats.get("eta")
            stats.eta = int(eta) if isinstance(eta, (int, float)) else None
            if on_stats:
                on_stats(stats)
            return

        if obj and on_file:
            lowered = msg.lower()
            if lowered.startswith("copied"):
                on_file("copied", obj)
            elif lowered.startswith("deleted"):
                on_file("deleted", obj)
            elif lowered.startswith("moved"):
                on_file("moved", obj)
            elif lowered.startswith("renamed"):
                on_file("moved", obj)

        if level in ("error", "critical") and on_log:
            on_log(f"ERROR {obj + ': ' if obj else ''}{msg}"[:500])
        elif on_log and obj and msg:
            on_log(f"{msg}: {obj}"[:500])

    # ── transfer operations ───────────────────────────────────────────────

    def _transfer_flags(self, opts: dict) -> list[str]:
        flags = [
            "--use-json-log",
            "-v",
            "--stats", "1s",
            "--stats-log-level", "NOTICE",
            "--transfers", str(opts.get("transfers", 16)),
            "--checkers", str(opts.get("checkers", 8)),
            "--retries", "3",
            "--low-level-retries", "10",
            "--contimeout", "60s",
            "--timeout", "300s",
        ]
        if opts.get("follow_symlinks", True):
            flags.append("--copy-links")
        bwlimit = str(opts.get("bwlimit", "")).strip()
        if bwlimit:
            flags += ["--bwlimit", bwlimit]
        flags += list(opts.get("extra_flags", []))
        return flags

    @staticmethod
    def _write_file_list(paths: Iterable[str]) -> str:
        fd, name = tempfile.mkstemp(prefix="cubbitsync-files-", suffix=".txt")
        with os.fdopen(fd, "w") as handle:
            for path in paths:
                handle.write(path + "\n")
        return name

    def copy_batch(
        self,
        src: str,
        dst: str,
        paths: list[str],
        opts: dict,
        on_log: LogCb | None = None,
        on_file: FileCb | None = None,
        on_stats: StatsCb | None = None,
        should_cancel: CancelCb | None = None,
    ) -> None:
        """Copy the listed relative paths from `src` to `dst`, preserving layout."""
        if not paths:
            return
        listing = self._write_file_list(paths)
        try:
            args = (
                self._base_args()
                + ["copy", "--files-from-raw", listing]
                + self._transfer_flags(opts)
                + [src, dst]
            )
            code = self._run_streaming(
                args, on_log, on_file, on_stats, should_cancel, len(paths)
            )
            if code != 0:
                raise RcloneError(f"rclone copy failed (exit {code})", code)
        finally:
            _unlink(listing)

    def move_batch(
        self,
        src: str,
        dst: str,
        paths: list[str],
        opts: dict,
        on_log: LogCb | None = None,
        on_file: FileCb | None = None,
        should_cancel: CancelCb | None = None,
    ) -> None:
        """Move the listed relative paths from `src` to `dst` (server-side on S3)."""
        if not paths:
            return
        listing = self._write_file_list(paths)
        try:
            args = (
                self._base_args()
                + ["move", "--files-from-raw", listing]
                + self._transfer_flags(opts)
                + [src, dst]
            )
            code = self._run_streaming(
                args, on_log, on_file, None, should_cancel, len(paths)
            )
            if code != 0:
                raise RcloneError(f"rclone move failed (exit {code})", code)
        finally:
            _unlink(listing)

    def delete_batch(
        self,
        remote: str,
        paths: list[str],
        opts: dict,
        on_log: LogCb | None = None,
        on_file: FileCb | None = None,
        should_cancel: CancelCb | None = None,
    ) -> None:
        if not paths:
            return
        listing = self._write_file_list(paths)
        try:
            args = (
                self._base_args()
                + ["delete", "--files-from-raw", listing]
                + self._transfer_flags(opts)
                + [remote]
            )
            code = self._run_streaming(
                args, on_log, on_file, None, should_cancel, len(paths)
            )
            if code != 0:
                raise RcloneError(f"rclone delete failed (exit {code})", code)
        finally:
            _unlink(listing)

    def moveto(self, src: str, dst: str, opts: dict, timeout: int = 600) -> None:
        """Rename a single object, server-side where the backend supports it."""
        args = self._base_args() + ["moveto"] + self._transfer_flags(opts) + [src, dst]
        # A single rename does not need streaming output.
        args = [a for a in args if a not in ("--use-json-log", "-v")]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone moveto failed (exit {proc.returncode})",
                proc.returncode,
                (proc.stderr or "").strip()[:500],
            )

    def copyto(self, src: str, dst: str, opts: dict, timeout: int = 3600) -> None:
        """Copy a single object to an explicit destination name."""
        args = self._base_args() + ["copyto"] + self._transfer_flags(opts) + [src, dst]
        args = [a for a in args if a not in ("--use-json-log", "-v")]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone copyto failed (exit {proc.returncode})",
                proc.returncode,
                (proc.stderr or "").strip()[:500],
            )

    def purge(self, remote_path: str, timeout: int = 1800) -> None:
        args = self._base_args() + ["purge", remote_path]
        proc = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RcloneError(
                f"rclone purge failed (exit {proc.returncode})",
                proc.returncode,
                (proc.stderr or "").strip()[:500],
            )


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def trash_batch_name() -> str:
    """Timestamped directory name for one batch of trashed objects."""
    return time.strftime("%Y-%m-%dT%H-%M-%S", time.localtime())


def parse_trash_batch(name: str) -> float | None:
    """Epoch seconds encoded in a trash batch directory name, if it is one."""
    try:
        parsed = time.strptime(name.strip("/"), "%Y-%m-%dT%H-%M-%S")
    except ValueError:
        return None
    return time.mktime(parsed)

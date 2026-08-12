"""Three-way reconciliation engine.

Each cycle compares three pictures of the tree:

    LOCAL    what is on disk right now
    REMOTE   what is in the bucket right now
    BASELINE what both sides looked like when they last agreed

Comparing LOCAL and REMOTE alone is ambiguous — a path present on one side only
could be a creation there or a deletion here, and guessing wrong is what makes
naive "copy both ways" sync produce duplicate files. The baseline removes the
ambiguity, so deletions, renames and edits all propagate exactly once.
"""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, NamedTuple

from .config import (
    CONFLICT_KEEP_BOTH,
    CONFLICT_LOCAL_WINS,
    CONFLICT_NEWER_WINS,
    CONFLICT_REMOTE_WINS,
    DELETE_HARD,
    DELETE_NEVER,
    DELETE_TRASH,
    Config,
)
from .filters import Filters
from .rclone import (
    Rclone,
    RcloneError,
    RemoteEntry,
    TransferStats,
    parse_trash_batch,
    trash_batch_name,
)
from .state import BaselineEntry, State

# Action kinds
UPLOAD = "upload"
DOWNLOAD = "download"
DELETE_REMOTE = "delete_remote"
DELETE_LOCAL = "delete_local"
RENAME_REMOTE = "rename_remote"
RENAME_LOCAL = "rename_local"
CONFLICT = "conflict"

# Per-path side states
SAME, CHANGED, DELETED, CREATED, ABSENT = "same", "changed", "deleted", "created", "absent"


class LocalEntry(NamedTuple):
    size: int
    mtime: float


class SyncAborted(RuntimeError):
    """A safety check refused to run the plan."""


@dataclass
class Action:
    kind: str
    path: str
    size: int = 0
    to_path: str = ""
    reason: str = ""
    winner: str = ""          # conflict only: 'local' | 'remote' | 'both'
    loser_local: str = ""     # conflict only: new name for the local version
    loser_remote: str = ""    # conflict only: new name for the remote version

    def describe(self) -> str:
        if self.kind in (RENAME_REMOTE, RENAME_LOCAL):
            return f"{self.path} → {self.to_path}"
        return self.path


@dataclass
class Plan:
    uploads: list[Action] = field(default_factory=list)
    downloads: list[Action] = field(default_factory=list)
    remote_renames: list[Action] = field(default_factory=list)
    local_renames: list[Action] = field(default_factory=list)
    remote_deletes: list[Action] = field(default_factory=list)
    local_deletes: list[Action] = field(default_factory=list)
    conflicts: list[Action] = field(default_factory=list)

    local_count: int = 0
    remote_count: int = 0
    baseline_count: int = 0
    unchanged: int = 0
    is_first_run: bool = False

    upload_bytes: int = 0
    download_bytes: int = 0

    @property
    def all_actions(self) -> list[Action]:
        return (
            self.local_renames
            + self.remote_renames
            + self.conflicts
            + self.downloads
            + self.uploads
            + self.remote_deletes
            + self.local_deletes
        )

    @property
    def delete_count(self) -> int:
        return len(self.remote_deletes) + len(self.local_deletes)

    def is_empty(self) -> bool:
        return not self.all_actions

    def summary(self) -> str:
        bits = []
        if self.uploads:
            bits.append(f"{len(self.uploads)} up")
        if self.downloads:
            bits.append(f"{len(self.downloads)} down")
        if self.remote_renames or self.local_renames:
            bits.append(f"{len(self.remote_renames) + len(self.local_renames)} renamed")
        if self.remote_deletes:
            bits.append(f"{len(self.remote_deletes)} deleted remotely")
        if self.local_deletes:
            bits.append(f"{len(self.local_deletes)} deleted locally")
        if self.conflicts:
            bits.append(f"{len(self.conflicts)} conflicts")
        return ", ".join(bits) if bits else "nothing to do"


@dataclass
class Result:
    uploaded: int = 0
    downloaded: int = 0
    renamed: int = 0
    trashed: int = 0
    deleted_remote: int = 0
    deleted_local: int = 0
    conflicts: int = 0
    errors: list[str] = field(default_factory=list)
    # Paths whose action failed. They are kept out of the refreshed baseline so
    # the next cycle plans them again instead of treating them as synced.
    failed_paths: set[str] = field(default_factory=set)
    duration: float = 0.0
    cancelled: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors and not self.cancelled

    def summary(self) -> str:
        bits = []
        for count, label in (
            (self.uploaded, "uploaded"),
            (self.downloaded, "downloaded"),
            (self.renamed, "renamed"),
            (self.trashed, "trashed"),
            (self.deleted_remote, "deleted on remote"),
            (self.deleted_local, "deleted locally"),
            (self.conflicts, "conflicts"),
        ):
            if count:
                bits.append(f"{count} {label}")
        text = ", ".join(bits) if bits else "already in sync"
        if self.errors:
            text += f" — {len(self.errors)} error(s)"
        if self.cancelled:
            text += " — cancelled"
        return text


class Reporter:
    """Callback sink. The GUI subclasses this; the CLI prints."""

    def log(self, message: str) -> None: ...
    def event(self, kind: str, path: str, detail: str = "") -> None: ...
    def phase(self, name: str, current: int = 0, total: int = 0) -> None: ...
    def stats(self, stats: TransferStats) -> None: ...

    def cancelled(self) -> bool:
        return False


def md5_file(path: Path, chunk: int = 1 << 20) -> str | None:
    try:
        digest = hashlib.md5()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(chunk), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


class SyncEngine:
    def __init__(
        self,
        cfg: Config,
        filters: Filters,
        state: State,
        rclone: Rclone,
        machine: str,
        reporter: Reporter | None = None,
    ):
        self.cfg = cfg
        self.filters = filters
        self.state = state
        self.rclone = rclone
        self.machine = machine
        self.reporter = reporter or Reporter()

    # ── options passed down to rclone ─────────────────────────────────────

    def _opts(self) -> dict:
        return {
            "transfers": self.cfg["transfers"],
            "checkers": self.cfg["checkers"],
            "bwlimit": self.cfg["bwlimit"],
            "follow_symlinks": self.cfg["follow_symlinks"],
            "extra_flags": self.cfg.extra_flag_list(),
        }

    # ── scanning ──────────────────────────────────────────────────────────

    def scan_local(self) -> tuple[dict[str, LocalEntry], int]:
        """Walk the sync root. Returns (entries, number of ignored paths)."""
        root = self.cfg.local_dir
        follow = self.cfg["follow_symlinks"]
        entries: dict[str, LocalEntry] = {}
        ignored = 0
        seen_dirs: set[tuple[int, int]] = set()

        if not root.is_dir():
            return entries, ignored

        stack = [(root, "")]
        while stack:
            directory, prefix = stack.pop()
            try:
                scan = list(os.scandir(directory))
            except OSError as exc:
                self.reporter.log(f"cannot read {directory}: {exc}")
                continue

            for item in scan:
                rel = f"{prefix}{item.name}"
                try:
                    is_dir = item.is_dir(follow_symlinks=follow)
                except OSError:
                    continue

                if is_dir:
                    if self.filters.ignores_dir(rel):
                        ignored += 1
                        continue
                    if follow and item.is_symlink():
                        # Guard against symlink loops.
                        try:
                            info = item.stat()
                            key = (info.st_dev, info.st_ino)
                        except OSError:
                            continue
                        if key in seen_dirs:
                            self.reporter.log(f"symlink loop skipped: {rel}")
                            continue
                        seen_dirs.add(key)
                    stack.append((Path(item.path), rel + "/"))
                    continue

                if not follow and item.is_symlink():
                    continue
                if self.filters.is_ignored(rel, is_dir=False):
                    ignored += 1
                    continue
                try:
                    info = item.stat(follow_symlinks=follow)
                except OSError:
                    continue
                entries[rel] = LocalEntry(size=info.st_size, mtime=info.st_mtime)

            if self.reporter.cancelled():
                break

        return entries, ignored

    def scan_remote(self) -> dict[str, RemoteEntry]:
        return self.rclone.lsjson(
            self.cfg.remote,
            filter_args=self.filters.rclone_args(),
            with_hashes=self.cfg["use_hashes"],
            server_modtime=self.cfg["use_server_modtime"],
            on_log=self.reporter.log,
        )

    # ── comparison helpers ────────────────────────────────────────────────

    def _local_state(self, local: LocalEntry | None, base: BaselineEntry | None) -> str:
        window = self.cfg["modify_window"]
        if base is None:
            return CREATED if local else ABSENT
        if local is None:
            return DELETED
        if local.size != base.local_size:
            return CHANGED
        if abs(local.mtime - base.local_mtime) > window:
            return CHANGED
        return SAME

    def _remote_state(self, remote: RemoteEntry | None, base: BaselineEntry | None) -> str:
        window = self.cfg["modify_window"]
        if base is None:
            return CREATED if remote else ABSENT
        if remote is None:
            return DELETED
        if remote.size != base.remote_size:
            return CHANGED
        if abs(remote.mtime - base.remote_mtime) > window:
            return CHANGED
        return SAME

    def _same_content(self, path: str, local: LocalEntry, remote: RemoteEntry) -> bool:
        """Do the two sides hold the same bytes?

        Timestamps cannot be compared across sides when the remote reports the
        server's LastModified rather than the file's own mtime, so the checksum
        is the primary evidence. S3 hands us the MD5 free of charge in the
        ETag; only multipart objects lack one, and those fall back to a single
        metadata lookup.
        """
        if local.size != remote.size:
            return False

        if self.cfg["use_hashes"] and remote.hash:
            digest = md5_file(self.cfg.local_dir / path)
            if digest is not None:
                return digest == remote.hash

        remote_mtime = remote.mtime
        if self.cfg["use_server_modtime"]:
            stored = self.rclone.object_mtime(f"{self.cfg.remote}/{path}")
            if stored is None:
                # Same size, no checksum, no comparable timestamp: assume the
                # sides agree rather than manufacture a spurious conflict.
                return True
            remote_mtime = stored
        return abs(local.mtime - remote_mtime) <= self.cfg["modify_window"]

    def _conflict_name(self, path: str, tag: str) -> str:
        stem, ext = os.path.splitext(path)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        return f"{stem}.conflict-{tag}-{stamp}{ext}"

    # ── planning ──────────────────────────────────────────────────────────

    def build_plan(
        self,
        local: dict[str, LocalEntry],
        remote: dict[str, RemoteEntry],
        baseline: dict[str, BaselineEntry],
    ) -> Plan:
        plan = Plan(
            local_count=len(local),
            remote_count=len(remote),
            baseline_count=len(baseline),
            is_first_run=not baseline,
        )

        for path in set(local) | set(remote) | set(baseline):
            L = local.get(path)
            R = remote.get(path)
            B = baseline.get(path)

            ls = self._local_state(L, B)
            rs = self._remote_state(R, B)

            if ls == SAME and rs == SAME:
                plan.unchanged += 1
                continue

            # ── no baseline: we have no evidence of divergence ────────────
            if B is None:
                if L and R:
                    if self._same_content(path, L, R):
                        plan.unchanged += 1        # adopt silently into baseline
                    else:
                        plan.conflicts.append(self._make_conflict(path, L, R))
                elif L:
                    plan.uploads.append(Action(UPLOAD, path, L.size, reason="new locally"))
                elif R:
                    plan.downloads.append(
                        Action(DOWNLOAD, path, R.size, reason="new on remote")
                    )
                continue

            # ── baseline present: full matrix ─────────────────────────────
            if ls == CHANGED and rs == SAME:
                plan.uploads.append(Action(UPLOAD, path, L.size, reason="modified locally"))
            elif ls == SAME and rs == CHANGED:
                plan.downloads.append(
                    Action(DOWNLOAD, path, R.size, reason="modified on remote")
                )
            elif ls == DELETED and rs == SAME:
                plan.remote_deletes.append(
                    Action(DELETE_REMOTE, path, B.remote_size, reason="deleted locally")
                )
            elif ls == SAME and rs == DELETED:
                plan.local_deletes.append(
                    Action(DELETE_LOCAL, path, B.local_size, reason="deleted on remote")
                )
            elif ls == CHANGED and rs == CHANGED:
                if self._same_content(path, L, R):
                    plan.unchanged += 1
                else:
                    plan.conflicts.append(self._make_conflict(path, L, R))
            elif ls == DELETED and rs == CHANGED:
                plan.downloads.append(
                    Action(DOWNLOAD, path, R.size,
                           reason="deleted here but changed on remote — remote wins")
                )
            elif ls == CHANGED and rs == DELETED:
                plan.uploads.append(
                    Action(UPLOAD, path, L.size,
                           reason="deleted on remote but changed here — local wins")
                )
            # ls == DELETED and rs == DELETED → gone on both sides, nothing to do

        if self.cfg["delete_policy"] == DELETE_NEVER:
            for action in plan.remote_deletes:
                self.reporter.event(
                    "skipped", action.path, "local deletion not propagated (policy)"
                )
            plan.remote_deletes = []

        if self.cfg["detect_renames"]:
            self._detect_renames(plan, local, remote, baseline)

        plan.upload_bytes = sum(a.size for a in plan.uploads)
        plan.download_bytes = sum(a.size for a in plan.downloads)
        return plan

    def _make_conflict(self, path: str, local: LocalEntry, remote: RemoteEntry) -> Action:
        policy = self.cfg["conflict_policy"]
        window = self.cfg["modify_window"]

        if policy == CONFLICT_LOCAL_WINS:
            winner = "local"
        elif policy == CONFLICT_REMOTE_WINS:
            winner = "remote"
        elif policy == CONFLICT_KEEP_BOTH:
            winner = "both"
        else:  # CONFLICT_NEWER_WINS
            if abs(local.mtime - remote.mtime) <= window:
                # Same timestamp, different bytes: no defensible winner.
                winner = "both"
            else:
                winner = "local" if local.mtime > remote.mtime else "remote"

        action = Action(
            CONFLICT, path,
            size=max(local.size, remote.size),
            winner=winner,
            reason=f"edited on both sides ({policy})",
        )
        if winner in ("remote", "both"):
            action.loser_local = self._conflict_name(path, self.machine)
        if winner in ("local", "both"):
            action.loser_remote = self._conflict_name(path, "remote")
        return action

    def _detect_renames(
        self,
        plan: Plan,
        local: dict[str, LocalEntry],
        remote: dict[str, RemoteEntry],
        baseline: dict[str, BaselineEntry],
    ) -> None:
        """Turn delete+create pairs with identical content into cheap renames.

        Without this a renamed file is re-uploaded under the new name while the
        old object is trashed — correct, but wasteful, and on the other machine
        it looks like a full re-download.
        """
        # ── remote side: created locally + deleted locally → rename on remote ──
        new_uploads = [a for a in plan.uploads if a.reason == "new locally"]
        pairs = self._pair_by_content(
            olds=[(a, baseline[a.path]) for a in plan.remote_deletes if a.path in baseline],
            news=[(a, local.get(a.path)) for a in new_uploads],
            old_hash=lambda b: b.hash,
            new_hash=lambda path, _e: self._local_hash(path),
        )
        if pairs:
            paired_old = {old.path for old, _ in pairs}
            paired_new = {new.path for _, new in pairs}
            plan.remote_deletes = [a for a in plan.remote_deletes if a.path not in paired_old]
            plan.uploads = [a for a in plan.uploads if a.path not in paired_new]
            for old, new in pairs:
                plan.remote_renames.append(
                    Action(RENAME_REMOTE, old.path, old.size, to_path=new.path,
                           reason="renamed locally")
                )

        # ── local side: created on remote + deleted on remote → rename locally ──
        new_downloads = [a for a in plan.downloads if a.reason == "new on remote"]
        pairs = self._pair_by_content(
            olds=[(a, baseline[a.path]) for a in plan.local_deletes if a.path in baseline],
            news=[(a, remote.get(a.path)) for a in new_downloads],
            old_hash=lambda b: b.hash,
            new_hash=lambda _p, entry: entry.hash if entry else None,
        )
        if pairs:
            paired_old = {old.path for old, _ in pairs}
            paired_new = {new.path for _, new in pairs}
            plan.local_deletes = [a for a in plan.local_deletes if a.path not in paired_old]
            plan.downloads = [a for a in plan.downloads if a.path not in paired_new]
            for old, new in pairs:
                plan.local_renames.append(
                    Action(RENAME_LOCAL, old.path, old.size, to_path=new.path,
                           reason="renamed on remote")
                )

    def _local_hash(self, path: str) -> str | None:
        if not self.cfg["use_hashes"]:
            return None
        return md5_file(self.cfg.local_dir / path)

    @staticmethod
    def _pair_by_content(olds, news, old_hash, new_hash) -> list[tuple[Action, Action]]:
        """Match deletions to creations of identical content, conservatively.

        Pairs only when hashes agree, or when a size is unique on both sides —
        a wrong pairing would move the wrong object, so ambiguity means no pair.
        """
        if not olds or not news:
            return []

        by_size_old: dict[int, list] = {}
        by_size_new: dict[int, list] = {}
        for action, meta in olds:
            if action.size > 0:
                by_size_old.setdefault(action.size, []).append((action, meta))
        for action, meta in news:
            if action.size > 0 and meta is not None:
                by_size_new.setdefault(action.size, []).append((action, meta))

        pairs: list[tuple[Action, Action]] = []
        for size, old_group in by_size_old.items():
            new_group = by_size_new.get(size)
            if not new_group:
                continue

            if len(old_group) == 1 and len(new_group) == 1:
                old_action, old_meta = old_group[0]
                new_action, new_meta = new_group[0]
                h_old = old_hash(old_meta)
                h_new = new_hash(new_action.path, new_meta)
                if h_old and h_new and h_old != h_new:
                    continue          # same size, different bytes — not a rename
                pairs.append((old_action, new_action))
                continue

            # Ambiguous size group: only hashes can disambiguate.
            remaining = list(new_group)
            for old_action, old_meta in old_group:
                h_old = old_hash(old_meta)
                if not h_old:
                    continue
                for index, (new_action, new_meta) in enumerate(remaining):
                    if new_hash(new_action.path, new_meta) == h_old:
                        pairs.append((old_action, new_action))
                        remaining.pop(index)
                        break
        return pairs

    # ── safety ────────────────────────────────────────────────────────────

    def check_safety(self, plan: Plan, local_count: int) -> list[str]:
        """Return a list of blocking reasons; empty means the plan may run."""
        problems = []
        root = self.cfg.local_dir

        if not root.is_dir():
            problems.append(f"local directory does not exist: {root}")
            return problems

        if (
            self.cfg["abort_if_local_missing"]
            and plan.baseline_count > 0
            and local_count == 0
        ):
            problems.append(
                f"the local directory is empty but the baseline holds "
                f"{plan.baseline_count} file(s) — refusing to delete the remote copy. "
                f"Check that {root} is mounted."
            )

        if plan.delete_count:
            cap_abs = int(self.cfg["max_delete_files"])
            cap_pct = int(self.cfg["max_delete_percent"])
            pct_limit = max(1, plan.baseline_count * cap_pct // 100) if plan.baseline_count else cap_abs
            limit = max(cap_abs, pct_limit)
            if plan.delete_count > limit:
                problems.append(
                    f"{plan.delete_count} deletions exceed the safety limit of "
                    f"{limit} (max_delete_files={cap_abs}, "
                    f"max_delete_percent={cap_pct}%). Review the plan and approve "
                    f"it explicitly, or raise the limit in Settings."
                )
        return problems

    # ── execution ─────────────────────────────────────────────────────────

    def apply(self, plan: Plan) -> Result:
        result = Result()
        started = time.time()
        root = self.cfg.local_dir
        remote = self.cfg.remote
        opts = self._opts()
        history: list[tuple[str, str, str, bool]] = []

        def cancelled() -> bool:
            return self.reporter.cancelled()

        def note(kind: str, path: str, detail: str = "", ok: bool = True) -> None:
            self.reporter.event(kind, path, detail)
            history.append((kind, path, detail, ok))
            if not ok:
                result.failed_paths.add(path)

        try:
            # 1. Local renames first — they are free and shrink the transfer set.
            if plan.local_renames:
                self.reporter.phase("Renaming local files", 0, len(plan.local_renames))
                for index, action in enumerate(plan.local_renames, 1):
                    if cancelled():
                        raise _Cancelled()
                    try:
                        target = root / action.to_path
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(root / action.path, target)
                        result.renamed += 1
                        note(RENAME_LOCAL, action.path, f"→ {action.to_path}")
                    except OSError as exc:
                        result.errors.append(f"rename {action.path}: {exc}")
                        note(RENAME_LOCAL, action.path, str(exc), ok=False)
                    self.reporter.phase(
                        "Renaming local files", index, len(plan.local_renames)
                    )

            # 2. Remote renames — server-side copy+delete, no data leaves the bucket.
            if plan.remote_renames:
                self.reporter.phase("Renaming remote files", 0, len(plan.remote_renames))
                for index, action in enumerate(plan.remote_renames, 1):
                    if cancelled():
                        raise _Cancelled()
                    try:
                        self.rclone.moveto(
                            f"{remote}/{action.path}", f"{remote}/{action.to_path}", opts
                        )
                        result.renamed += 1
                        note(RENAME_REMOTE, action.path, f"→ {action.to_path}")
                    except RcloneError as exc:
                        result.errors.append(f"remote rename {action.path}: {exc}")
                        note(RENAME_REMOTE, action.path, str(exc), ok=False)
                    self.reporter.phase(
                        "Renaming remote files", index, len(plan.remote_renames)
                    )

            # 3. Conflicts — prepare loser copies, then fold into the transfers.
            extra_uploads: list[str] = []
            extra_downloads: list[str] = []
            if plan.conflicts:
                self.reporter.phase("Resolving conflicts", 0, len(plan.conflicts))
                for index, action in enumerate(plan.conflicts, 1):
                    if cancelled():
                        raise _Cancelled()
                    try:
                        self._resolve_conflict(
                            action, extra_uploads, extra_downloads, opts
                        )
                        result.conflicts += 1
                        note(
                            CONFLICT, action.path,
                            f"{action.winner} wins; kept "
                            f"{action.loser_local or action.loser_remote}",
                        )
                    except (OSError, RcloneError) as exc:
                        result.errors.append(f"conflict {action.path}: {exc}")
                        note(CONFLICT, action.path, str(exc), ok=False)
                    self.reporter.phase("Resolving conflicts", index, len(plan.conflicts))

            # 4. Downloads.
            download_paths = [a.path for a in plan.downloads] + extra_downloads
            if download_paths:
                total = len(download_paths)
                self.reporter.phase("Downloading", 0, total)
                done = _Counter()

                def on_downloaded(_kind: str, path: str) -> None:
                    done.bump()
                    note(DOWNLOAD, path)
                    self.reporter.phase("Downloading", done.value, total)

                self.rclone.copy_batch(
                    remote, str(root), download_paths, opts,
                    on_log=self.reporter.log,
                    on_file=on_downloaded,
                    on_stats=self.reporter.stats,
                    should_cancel=cancelled,
                )
                result.downloaded = done.value

            # 5. Uploads.
            upload_paths = [a.path for a in plan.uploads] + extra_uploads
            if upload_paths:
                total = len(upload_paths)
                self.reporter.phase("Uploading", 0, total)
                done = _Counter()

                def on_uploaded(_kind: str, path: str) -> None:
                    done.bump()
                    note(UPLOAD, path)
                    self.reporter.phase("Uploading", done.value, total)

                self.rclone.copy_batch(
                    str(root), remote, upload_paths, opts,
                    on_log=self.reporter.log,
                    on_file=on_uploaded,
                    on_stats=self.reporter.stats,
                    should_cancel=cancelled,
                )
                result.uploaded = done.value

            # 6. Remote deletions (trash or hard delete).
            if plan.remote_deletes:
                paths = [a.path for a in plan.remote_deletes]
                policy = self.cfg["delete_policy"]

                def on_removed(_kind: str, path: str) -> None:
                    note(DELETE_REMOTE, path, detail)

                if policy == DELETE_TRASH:
                    detail = "moved to trash"
                    batch = f"{self.cfg.trash_root}/{trash_batch_name()}"
                    self.reporter.phase("Moving remote files to trash", 0, len(paths))
                    self.rclone.move_batch(
                        remote, batch, paths, opts,
                        on_log=self.reporter.log,
                        on_file=on_removed,
                        should_cancel=cancelled,
                    )
                    result.trashed = len(paths)
                elif policy == DELETE_HARD:
                    detail = "deleted"
                    self.reporter.phase("Deleting remote files", 0, len(paths))
                    self.rclone.delete_batch(
                        remote, paths, opts,
                        on_log=self.reporter.log,
                        on_file=on_removed,
                        should_cancel=cancelled,
                    )
                    result.deleted_remote = len(paths)

            # 7. Local deletions.
            if plan.local_deletes:
                self.reporter.phase("Deleting local files", 0, len(plan.local_deletes))
                touched_dirs: set[Path] = set()
                for index, action in enumerate(plan.local_deletes, 1):
                    if cancelled():
                        raise _Cancelled()
                    target = root / action.path
                    try:
                        target.unlink()
                        touched_dirs.add(target.parent)
                        result.deleted_local += 1
                        note(DELETE_LOCAL, action.path, "deleted on remote")
                    except FileNotFoundError:
                        result.deleted_local += 1
                    except OSError as exc:
                        result.errors.append(f"delete {action.path}: {exc}")
                        note(DELETE_LOCAL, action.path, str(exc), ok=False)
                    self.reporter.phase(
                        "Deleting local files", index, len(plan.local_deletes)
                    )
                if self.cfg["remove_empty_dirs"]:
                    self._prune_empty_dirs(touched_dirs, root)

        except _Cancelled:
            result.cancelled = True
            self.reporter.log("sync cancelled")
        except RcloneError as exc:
            if exc.returncode == -2:
                result.cancelled = True
                self.reporter.log("sync cancelled")
            else:
                result.errors.append(str(exc))
                if exc.output:
                    self.reporter.log(exc.output)
        except Exception as exc:                      # pragma: no cover - defensive
            result.errors.append(f"{type(exc).__name__}: {exc}")

        if history:
            try:
                self.state.add_history(history)
            except Exception:
                pass

        result.duration = time.time() - started
        return result

    def _resolve_conflict(
        self,
        action: Action,
        extra_uploads: list[str],
        extra_downloads: list[str],
        opts: dict,
    ) -> None:
        root = self.cfg.local_dir
        remote = self.cfg.remote
        path = action.path

        if action.winner == "local":
            # Keep the remote version alongside, then let the upload overwrite.
            local_copy = root / action.loser_remote
            local_copy.parent.mkdir(parents=True, exist_ok=True)
            self.rclone.copyto(f"{remote}/{path}", str(local_copy), opts)
            extra_uploads.append(path)
            extra_uploads.append(action.loser_remote)

        elif action.winner == "remote":
            # Step the local version aside, then download the remote one back.
            target = root / action.loser_local
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(root / path, target)
            extra_downloads.append(path)
            extra_uploads.append(action.loser_local)

        else:  # both
            target = root / action.loser_local
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(root / path, target)
            remote_copy = root / action.loser_remote
            remote_copy.parent.mkdir(parents=True, exist_ok=True)
            self.rclone.copyto(f"{remote}/{path}", str(remote_copy), opts)
            extra_uploads.append(action.loser_local)
            extra_uploads.append(action.loser_remote)

    @staticmethod
    def _prune_empty_dirs(dirs: Iterable[Path], root: Path) -> None:
        for directory in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
            current = directory
            while current != root and root in current.parents:
                try:
                    if any(current.iterdir()):
                        break
                    current.rmdir()
                except OSError:
                    break
                current = current.parent

    # ── baseline refresh ──────────────────────────────────────────────────

    def refresh_baseline(
        self,
        local: dict[str, LocalEntry],
        remote: dict[str, RemoteEntry],
        exclude: set[str] | None = None,
    ) -> int:
        """Record every path the two sides now agree on.

        Anything still divergent — or that just failed to transfer — is left
        out, so the next cycle retries it instead of the app assuming success.
        Each side's own timestamp is stored; they are never compared to each
        other, only to that side's previous value.
        """
        skip = exclude or set()
        now = time.time()
        agreed: list[BaselineEntry] = []
        for path, l_entry in local.items():
            if path in skip:
                continue
            r_entry = remote.get(path)
            if r_entry is None or r_entry.size != l_entry.size:
                continue
            agreed.append(
                BaselineEntry(
                    path=path,
                    local_size=l_entry.size,
                    local_mtime=l_entry.mtime,
                    remote_size=r_entry.size,
                    remote_mtime=r_entry.mtime,
                    hash=r_entry.hash,
                    synced_at=now,
                )
            )

        self.state.clear_baseline()
        for chunk in _chunks(agreed, 5000):
            self.state.upsert_many(chunk)
        self.state.set_meta("last_sync", str(now))
        return len(agreed)

    # ── trash retention ───────────────────────────────────────────────────

    def purge_expired_trash(self) -> int:
        if self.cfg["delete_policy"] != DELETE_TRASH:
            return 0
        days = int(self.cfg["trash_retention_days"])
        if days <= 0:
            return 0

        cutoff = time.time() - days * 86400
        purged = 0
        for name in self.rclone.list_trash_batches(self.cfg.trash_root):
            stamp = parse_trash_batch(name)
            if stamp is None or stamp >= cutoff:
                continue
            try:
                self.rclone.purge(f"{self.cfg.trash_root}/{name}")
                purged += 1
                self.reporter.log(f"purged expired trash batch {name}")
            except RcloneError as exc:
                self.reporter.log(f"could not purge trash batch {name}: {exc}")
        return purged

    # ── one full cycle ────────────────────────────────────────────────────

    def plan_cycle(self) -> tuple[Plan, dict[str, LocalEntry], dict[str, RemoteEntry], int]:
        self.reporter.phase("Scanning local files")
        local, ignored = self.scan_local()
        self.reporter.log(f"local: {len(local)} file(s), {ignored} path(s) ignored")

        self.reporter.phase("Listing remote objects")
        remote = self.scan_remote()

        self.reporter.phase("Comparing")
        baseline = self.state.load_baseline()
        plan = self.build_plan(local, remote, baseline)
        return plan, local, remote, ignored

    def run_cycle(self, plan: Plan | None = None, force: bool = False) -> tuple[Plan, Result]:
        """Plan (unless given one) and apply it, then re-verify and re-baseline."""
        if plan is None:
            plan, local, _remote, _ignored = self.plan_cycle()
        else:
            local, _ = self.scan_local()

        if plan.is_empty():
            self.reporter.phase("Idle")
            return plan, Result()

        problems = [] if force else self.check_safety(plan, len(local))
        if problems:
            raise SyncAborted("; ".join(problems))

        result = self.apply(plan)

        if not result.cancelled:
            self.verify_and_rebaseline(result)

        self.reporter.phase("Idle")
        return plan, result

    def verify_and_rebaseline(self, result: Result) -> int:
        """Re-read both sides after a sync and record what now agrees."""
        self.reporter.phase("Verifying")
        new_local, _ = self.scan_local()
        new_remote = self.scan_remote()
        kept = self.refresh_baseline(new_local, new_remote, result.failed_paths)
        self.reporter.log(f"baseline now tracks {kept} file(s)")
        try:
            self.purge_expired_trash()
        except Exception as exc:
            self.reporter.log(f"trash purge skipped: {exc}")
        return kept

    def adopt_baseline(self) -> int:
        """Record the current state of both sides without transferring anything."""
        local, _ = self.scan_local()
        remote = self.scan_remote()
        return self.refresh_baseline(local, remote)


class _Cancelled(Exception):
    pass


class _Counter:
    __slots__ = ("value",)

    def __init__(self):
        self.value = 0

    def bump(self) -> None:
        self.value += 1


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]

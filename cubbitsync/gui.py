"""PyQt5 front end."""

from __future__ import annotations

import os
import time
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QFont
from PyQt5.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
    QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSystemTrayIcon,
    QTableWidget, QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)

from . import APP_NAME, APP_VERSION
from .config import (
    AUTOSTART_FILE, CONFIG_FILE, CONFLICT_KEEP_BOTH, CONFLICT_LOCAL_WINS,
    CONFLICT_NEWER_WINS, CONFLICT_REMOTE_WINS, DATA_DIR, DELETE_HARD,
    DELETE_NEVER, DELETE_TRASH, FILTERS_FILE, STATE_DB, Config, machine_id,
)
from .engine import (
    CONFLICT, DELETE_LOCAL, DELETE_REMOTE, DOWNLOAD, Plan, RENAME_LOCAL,
    RENAME_REMOTE, Result, SyncEngine, UPLOAD,
)
from .filters import DEFAULT_PATTERNS, Filters
from .icons import STATUS_COLORS, human_bytes, make_icon
from .rclone import Rclone
from .state import State
from .watcher import FileWatcher
from .worker import MODE_ADOPT, MODE_APPLY, MODE_PREVIEW, MODE_SYNC, SyncWorker

LOCK_FILE = DATA_DIR / "sync.lock"

ACTION_COLORS = {
    UPLOAD: "#27ae60",
    DOWNLOAD: "#3498db",
    RENAME_LOCAL: "#f1c40f",
    RENAME_REMOTE: "#f1c40f",
    DELETE_REMOTE: "#e74c3c",
    DELETE_LOCAL: "#e67e22",
    CONFLICT: "#9b59b6",
    "skipped": "#95a5a6",
}

ACTION_LABELS = {
    UPLOAD: "upload",
    DOWNLOAD: "download",
    RENAME_LOCAL: "rename (local)",
    RENAME_REMOTE: "rename (remote)",
    DELETE_REMOTE: "delete (remote)",
    DELETE_LOCAL: "delete (local)",
    CONFLICT: "conflict",
    "skipped": "skipped",
}

MONO = QFont("Monospace", 9)
MONO.setStyleHint(QFont.TypeWriter)


# ── Plan preview dialog ──────────────────────────────────────────────────────

class PlanDialog(QDialog):
    """Shows exactly what a sync would do, before anything moves."""

    MAX_ROWS = 3000

    edit_filters_requested = pyqtSignal()

    def __init__(self, plan: Plan, cfg: Config, parent=None, blocked_reason: str = ""):
        super().__init__(parent)
        self.plan = plan
        self.cfg = cfg
        self.blocked_reason = blocked_reason
        self.setWindowTitle(f"{APP_NAME} — sync preview")
        self.setMinimumSize(880, 560)
        self._build()

    def _build(self) -> None:
        layout = QVBoxLayout(self)

        title = QLabel(
            "<b>Initial reconciliation</b>" if self.plan.is_first_run
            else "<b>Pending changes</b>"
        )
        title.setStyleSheet("font-size:14px;")
        layout.addWidget(title)

        summary = QLabel(self._summary_html())
        summary.setTextFormat(Qt.RichText)
        summary.setStyleSheet(
            "background:#1e1e1e; color:#d4d4d4; padding:10px; border:1px solid #444;"
        )
        layout.addWidget(summary)

        if self.blocked_reason:
            warning = QLabel(
                "⚠  <b>Safety check failed.</b><br>" + self.blocked_reason
            )
            warning.setWordWrap(True)
            warning.setStyleSheet(
                "background:#4a1d1d; color:#f5b7b1; padding:10px; "
                "border:1px solid #e74c3c;"
            )
            layout.addWidget(warning)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Action", "Path", "Size", "Why"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.setFont(MONO)
        layout.addWidget(self.table)

        self._fill_table()

        self.note = QLabel("")
        self.note.setStyleSheet("color:#888;")
        layout.addWidget(self.note)

        actions = self.plan.all_actions
        if len(actions) > self.MAX_ROWS:
            self.note.setText(
                f"Showing the first {self.MAX_ROWS:,} of {len(actions):,} actions. "
                f"Use “Save full plan…” to inspect all of them."
            )

        buttons = QHBoxLayout()
        self.btn_filters = QPushButton("Edit filters…")
        self.btn_filters.clicked.connect(self._edit_filters)
        self.btn_save = QPushButton("Save full plan…")
        self.btn_save.clicked.connect(self._save_plan)
        buttons.addWidget(self.btn_filters)
        buttons.addWidget(self.btn_save)
        buttons.addStretch()

        box = QDialogButtonBox()
        apply_text = "Apply anyway" if self.blocked_reason else "Apply"
        self.btn_apply = box.addButton(apply_text, QDialogButtonBox.AcceptRole)
        box.addButton("Cancel", QDialogButtonBox.RejectRole)
        box.accepted.connect(self.accept)
        box.rejected.connect(self.reject)
        if self.blocked_reason:
            self.btn_apply.setStyleSheet("color:#e74c3c; font-weight:bold;")
        if self.plan.is_empty():
            self.btn_apply.setEnabled(False)
        buttons.addWidget(box)
        layout.addLayout(buttons)

    def _summary_html(self) -> str:
        plan = self.plan
        rows = [
            ("upload", len(plan.uploads), human_bytes(plan.upload_bytes), ACTION_COLORS[UPLOAD]),
            ("download", len(plan.downloads), human_bytes(plan.download_bytes), ACTION_COLORS[DOWNLOAD]),
            ("rename", len(plan.remote_renames) + len(plan.local_renames), "—", ACTION_COLORS[RENAME_REMOTE]),
            ("conflict", len(plan.conflicts), "—", ACTION_COLORS[CONFLICT]),
        ]
        policy = self.cfg["delete_policy"]
        delete_label = {
            DELETE_TRASH: "delete (to remote trash)",
            DELETE_HARD: "delete (permanent)",
            DELETE_NEVER: "delete (disabled by policy)",
        }[policy]
        rows.append(("  " + delete_label, plan.delete_count, "—", ACTION_COLORS[DELETE_REMOTE]))

        cells = "".join(
            f'<tr><td style="color:{color};padding-right:18px;">{label}</td>'
            f'<td align="right" style="padding-right:18px;">{count:,}</td>'
            f'<td style="color:#888;">{size}</td></tr>'
            for label, count, size, color in rows
        )
        return (
            f'<table>{cells}</table>'
            f'<div style="color:#888;margin-top:8px;">'
            f'{plan.local_count:,} local file(s) · {plan.remote_count:,} remote object(s) · '
            f'{plan.unchanged:,} already in sync · baseline {plan.baseline_count:,}</div>'
        )

    def _fill_table(self) -> None:
        actions = self.plan.all_actions[: self.MAX_ROWS]
        self.table.setRowCount(len(actions))
        for row, action in enumerate(actions):
            label = ACTION_LABELS.get(action.kind, action.kind)
            if action.kind == CONFLICT:
                label = f"conflict ({action.winner} wins)"

            kind_item = QTableWidgetItem(label)
            kind_item.setForeground(QColor(ACTION_COLORS.get(action.kind, "#cccccc")))
            self.table.setItem(row, 0, kind_item)
            self.table.setItem(row, 1, QTableWidgetItem(action.describe()))
            size_item = QTableWidgetItem(human_bytes(action.size) if action.size else "")
            size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            self.table.setItem(row, 2, size_item)
            self.table.setItem(row, 3, QTableWidgetItem(action.reason))
        self.table.resizeColumnsToContents()
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)

    def _edit_filters(self) -> None:
        self.edit_filters_requested.emit()
        self.reject()

    def _save_plan(self) -> None:
        default = str(Path.home() / f"cubbitsync-plan-{time.strftime('%Y%m%d-%H%M%S')}.txt")
        path, _ = QFileDialog.getSaveFileName(self, "Save plan", default)
        if not path:
            return
        lines = [
            f"{APP_NAME} {APP_VERSION} sync plan — {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"local  : {self.cfg.local_dir}",
            f"remote : {self.cfg.remote}",
            f"summary: {self.plan.summary()}",
            "",
        ]
        for action in self.plan.all_actions:
            lines.append(
                f"{ACTION_LABELS.get(action.kind, action.kind):<18} "
                f"{action.describe()}"
                + (f"   [{action.reason}]" if action.reason else "")
            )
        try:
            Path(path).write_text("\n".join(lines) + "\n")
        except OSError as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not save the plan: {exc}")


# ── Tabs ─────────────────────────────────────────────────────────────────────

class StatusTab(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)

        group = QGroupBox("Current status")
        form = QFormLayout(group)

        self.state = QLabel("Starting…")
        self.state.setStyleSheet("font-weight:bold; color:#4a90d9;")
        form.addRow("State:", self.state)

        self.local_dir = QLabel("—")
        form.addRow("Local directory:", self.local_dir)

        self.remote = QLabel("—")
        form.addRow("Remote:", self.remote)

        self.machine = QLabel("—")
        form.addRow("This machine:", self.machine)

        self.tracked = QLabel("—")
        form.addRow("Tracked files:", self.tracked)

        self.last_sync = QLabel("Never")
        form.addRow("Last sync:", self.last_sync)

        self.last_result = QLabel("—")
        self.last_result.setWordWrap(True)
        form.addRow("Last result:", self.last_result)

        self.watcher = QLabel("Inactive")
        form.addRow("Local watcher:", self.watcher)

        self.poller = QLabel("Inactive")
        form.addRow("Remote polling:", self.poller)

        self.policies = QLabel("—")
        form.addRow("Policies:", self.policies)

        layout.addWidget(group)

        self.banner = QLabel("")
        self.banner.setWordWrap(True)
        self.banner.setTextFormat(Qt.RichText)
        self.banner.setVisible(False)
        layout.addWidget(self.banner)

        advanced = QGroupBox("Baseline")
        arow = QVBoxLayout(advanced)
        explain = QLabel(
            "The baseline is CubbitSync's record of how the two sides last "
            "agreed. It is what lets the app tell a deletion apart from a "
            "creation. Adopting means “treat both sides as already in sync”; "
            "resetting forces a fresh reconciliation with a preview."
        )
        explain.setWordWrap(True)
        explain.setStyleSheet("color:#888;")
        arow.addWidget(explain)

        buttons = QHBoxLayout()
        self.btn_adopt = QPushButton("Adopt current state")
        self.btn_reset = QPushButton("Reset baseline")
        buttons.addWidget(self.btn_adopt)
        buttons.addWidget(self.btn_reset)
        buttons.addStretch()
        arow.addLayout(buttons)
        layout.addWidget(advanced)

        layout.addStretch()

    def show_banner(self, html: str, color: str = "#e67e22") -> None:
        self.banner.setText(html)
        self.banner.setStyleSheet(
            f"background:#2b2b2b; color:#e0e0e0; padding:10px; border-left:4px solid {color};"
        )
        self.banner.setVisible(True)

    def hide_banner(self) -> None:
        self.banner.setVisible(False)


class ActivityTab(QWidget):
    def __init__(self, max_lines: int = 2000):
        super().__init__()
        self._max = max_lines
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Activity log</b>"))
        header.addStretch()
        clear = QPushButton("Clear")
        clear.setFixedWidth(60)
        clear.clicked.connect(self.clear)
        header.addWidget(clear)
        layout.addLayout(header)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(MONO)
        self.text.setMaximumBlockCount(max_lines)
        self.text.setStyleSheet(
            "background:#1e1e1e; color:#d4d4d4; border:1px solid #444;"
        )
        layout.addWidget(self.text)

    def append(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.text.appendPlainText(f"[{stamp}] {line}")

    def clear(self) -> None:
        self.text.clear()


class ChangesTab(QWidget):
    """Persistent, colour-coded record of every file the app has moved."""

    def __init__(self, state: State, max_entries: int = 1000):
        super().__init__()
        self.state = state
        self._max = max_entries

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        header.addWidget(QLabel("<b>Recent changes</b>"))
        header.addStretch()
        self.filter_box = QComboBox()
        self.filter_box.addItem("All actions", "")
        for kind, label in ACTION_LABELS.items():
            self.filter_box.addItem(label, kind)
        self.filter_box.currentIndexChanged.connect(self.reload)
        header.addWidget(self.filter_box)
        reload_btn = QPushButton("Reload")
        reload_btn.setFixedWidth(70)
        reload_btn.clicked.connect(self.reload)
        header.addWidget(reload_btn)
        clear = QPushButton("Clear")
        clear.setFixedWidth(60)
        clear.clicked.connect(self._clear)
        header.addWidget(clear)
        layout.addLayout(header)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Time", "Action", "Path", "Detail"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setFont(MONO)
        layout.addWidget(self.table)

        self.reload()

    def reload(self) -> None:
        wanted = self.filter_box.currentData()
        rows = self.state.recent_history(self._max)
        if wanted:
            rows = [r for r in rows if r.action == wanted]

        self.table.setRowCount(len(rows))
        for index, row in enumerate(reversed(rows)):
            stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(row.ts))
            self.table.setItem(index, 0, QTableWidgetItem(stamp))

            label = ACTION_LABELS.get(row.action, row.action)
            item = QTableWidgetItem(label if row.ok else f"{label} ✗")
            item.setForeground(
                QColor("#e74c3c" if not row.ok else ACTION_COLORS.get(row.action, "#cccccc"))
            )
            self.table.setItem(index, 1, item)
            self.table.setItem(index, 2, QTableWidgetItem(row.path))
            self.table.setItem(index, 3, QTableWidgetItem(row.detail))
        self.table.resizeColumnToContents(0)
        self.table.resizeColumnToContents(1)

    def _clear(self) -> None:
        confirm = QMessageBox.question(
            self, APP_NAME,
            "Clear the change history? This does not touch any files.",
        )
        if confirm == QMessageBox.Yes:
            self.state.clear_history()
            self.reload()


class FiltersTab(QWidget):
    filters_saved = pyqtSignal()

    def __init__(self, cfg: Config, filters: Filters):
        super().__init__()
        self.cfg = cfg
        self.filters = filters

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Paths matching these patterns are never uploaded, downloaded or "
            "deleted. Gitignore syntax: <code>node_modules/</code>, "
            "<code>*.tmp</code>, <code>/anchored/path</code>, "
            "<code>!re-include</code>."
        )
        intro.setWordWrap(True)
        intro.setTextFormat(Qt.RichText)
        layout.addWidget(intro)

        self.editor = QPlainTextEdit()
        self.editor.setFont(MONO)
        self.editor.setPlainText(filters.text())
        self.editor.setStyleSheet(
            "background:#1e1e1e; color:#d4d4d4; border:1px solid #444;"
        )
        layout.addWidget(self.editor)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        buttons = QHBoxLayout()
        test = QPushButton("Test against local files")
        test.clicked.connect(self._test)
        defaults = QPushButton("Restore defaults")
        defaults.clicked.connect(self._restore)
        save = QPushButton("Save filters")
        save.setDefault(True)
        save.clicked.connect(self._save)
        buttons.addWidget(test)
        buttons.addWidget(defaults)
        buttons.addStretch()
        buttons.addWidget(save)
        layout.addLayout(buttons)

    def _current(self) -> Filters:
        return Filters(self.editor.toPlainText().splitlines())

    def _save(self) -> None:
        candidate = self._current()
        if candidate.errors:
            QMessageBox.warning(
                self, APP_NAME,
                "Some patterns could not be compiled:\n\n" + "\n".join(candidate.errors),
            )
            return
        candidate.save(FILTERS_FILE)
        self.filters.set_lines(candidate.lines)
        self.status.setText(
            f"Saved {len(candidate.rules)} pattern(s) to {FILTERS_FILE}."
        )
        self.filters_saved.emit()

    def _restore(self) -> None:
        self.editor.setPlainText("\n".join(DEFAULT_PATTERNS) + "\n")
        self.status.setText("Defaults loaded — click “Save filters” to apply them.")

    def _test(self) -> None:
        candidate = self._current()
        root = self.cfg.local_dir
        if not root.is_dir():
            self.status.setText(f"Local directory not found: {root}")
            return

        kept = ignored = 0
        stack = [(root, "")]
        while stack:
            directory, prefix = stack.pop()
            try:
                entries = list(os.scandir(directory))
            except OSError:
                continue
            for item in entries:
                rel = f"{prefix}{item.name}"
                try:
                    is_dir = item.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if candidate.ignores_dir(rel):
                        ignored += 1
                    else:
                        stack.append((Path(item.path), rel + "/"))
                elif candidate.is_ignored(rel):
                    ignored += 1
                else:
                    kept += 1

        self.status.setText(
            f"{kept:,} file(s) would sync · {ignored:,} path(s) excluded "
            f"(directories counted once, their contents not walked)."
        )


class SettingsTab(QWidget):
    settings_saved = pyqtSignal()

    def __init__(self, cfg: Config, rclone: Rclone):
        super().__init__()
        self.cfg = cfg
        self.rclone = rclone
        self._build()

    def _build(self) -> None:
        outer = QVBoxLayout(self)

        # ── Paths ──
        paths = QGroupBox("What to sync")
        form = QFormLayout(paths)

        self.local = QLineEdit(str(self.cfg["local_dir"]))
        browse = QPushButton("…")
        browse.setFixedWidth(32)
        browse.clicked.connect(self._pick_dir)
        row = QHBoxLayout()
        row.addWidget(self.local)
        row.addWidget(browse)
        form.addRow("Local directory:", row)

        self.remote_name = QComboBox()
        self.remote_name.setEditable(True)
        remotes = self.rclone.list_remotes()
        self.remote_name.addItems(remotes)
        self.remote_bucket = QLineEdit()
        current = self.cfg.remote
        if ":" in current:
            name, _, bucket = current.partition(":")
            self.remote_name.setCurrentText(name)
            self.remote_bucket.setText(bucket)
        remote_row = QHBoxLayout()
        remote_row.addWidget(self.remote_name, 1)
        remote_row.addWidget(QLabel(":"))
        remote_row.addWidget(self.remote_bucket, 2)
        form.addRow("Remote (rclone):", remote_row)

        self.test_result = QLabel("")
        self.test_result.setWordWrap(True)
        test = QPushButton("Test connection")
        test.clicked.connect(self._test_remote)
        form.addRow(test, self.test_result)

        outer.addWidget(paths)

        # ── Policy ──
        policy = QGroupBox("Sync behaviour")
        pform = QFormLayout(policy)

        self.delete_policy = QComboBox()
        for value, label in (
            (DELETE_TRASH, "Move to remote trash (recoverable)"),
            (DELETE_HARD, "Delete permanently"),
            (DELETE_NEVER, "Never delete on the remote"),
        ):
            self.delete_policy.addItem(label, value)
        self._select(self.delete_policy, self.cfg["delete_policy"])
        pform.addRow("When a file is deleted:", self.delete_policy)

        self.retention = QSpinBox()
        self.retention.setRange(0, 3650)
        self.retention.setValue(int(self.cfg["trash_retention_days"]))
        self.retention.setSuffix(" days  (0 = keep forever)")
        pform.addRow("Keep trash for:", self.retention)

        self.conflict_policy = QComboBox()
        for value, label in (
            (CONFLICT_NEWER_WINS, "Newer version wins, older kept alongside"),
            (CONFLICT_KEEP_BOTH, "Keep both, rename each"),
            (CONFLICT_REMOTE_WINS, "Remote always wins"),
            (CONFLICT_LOCAL_WINS, "Local always wins"),
        ):
            self.conflict_policy.addItem(label, value)
        self._select(self.conflict_policy, self.cfg["conflict_policy"])
        pform.addRow("Edited on both sides:", self.conflict_policy)

        self.detect_renames = QCheckBox(
            "Detect renames and move objects server-side instead of re-uploading"
        )
        self.detect_renames.setChecked(bool(self.cfg["detect_renames"]))
        pform.addRow(self.detect_renames)

        self.use_hashes = QCheckBox(
            "Use MD5 checksums when the remote provides them"
        )
        self.use_hashes.setChecked(bool(self.cfg["use_hashes"]))
        pform.addRow(self.use_hashes)

        self.server_modtime = QCheckBox("Use the server's timestamps when listing")
        self.server_modtime.setChecked(bool(self.cfg["use_server_modtime"]))
        self.server_modtime.setToolTip(
            "S3 keeps rclone's real modification time in object metadata, which "
            "a bucket listing does not return — reading it costs one extra "
            "request per object and takes minutes on a large bucket. The "
            "server's own timestamp comes free and changes on every upload, "
            "which is all that change detection needs. Leave this on unless "
            "your remote reports no usable checksums."
        )
        pform.addRow(self.server_modtime)

        self.follow_symlinks = QCheckBox("Follow symbolic links (upload their target)")
        self.follow_symlinks.setChecked(bool(self.cfg["follow_symlinks"]))
        pform.addRow(self.follow_symlinks)

        self.remove_empty = QCheckBox("Remove local directories left empty by a sync")
        self.remove_empty.setChecked(bool(self.cfg["remove_empty_dirs"]))
        pform.addRow(self.remove_empty)

        outer.addWidget(policy)

        # ── Automation ──
        auto = QGroupBox("Automation")
        aform = QFormLayout(auto)

        self.auto_sync = QCheckBox("Sync automatically")
        self.auto_sync.setChecked(bool(self.cfg["auto_sync"]))
        aform.addRow(self.auto_sync)

        self.watch_local = QCheckBox("Watch local files with inotify")
        self.watch_local.setChecked(bool(self.cfg["watch_local"]))
        aform.addRow(self.watch_local)

        self.poll_remote = QCheckBox("Poll the remote for changes")
        self.poll_remote.setChecked(bool(self.cfg["poll_remote"]))
        aform.addRow(self.poll_remote)

        self.interval = QSpinBox()
        self.interval.setRange(30, 86400)
        self.interval.setValue(int(self.cfg["check_interval"]))
        self.interval.setSuffix(" s")
        aform.addRow("Remote poll interval:", self.interval)

        self.debounce = QSpinBox()
        self.debounce.setRange(1, 600)
        self.debounce.setValue(int(self.cfg["debounce_seconds"]))
        self.debounce.setSuffix(" s")
        aform.addRow("Quiet period after a local change:", self.debounce)

        outer.addWidget(auto)

        # ── Safety ──
        safety = QGroupBox("Safety limits")
        sform = QFormLayout(safety)

        self.max_delete_files = QSpinBox()
        self.max_delete_files.setRange(0, 1_000_000)
        self.max_delete_files.setValue(int(self.cfg["max_delete_files"]))
        sform.addRow("Ask before deleting more than:", self.max_delete_files)

        self.max_delete_percent = QSpinBox()
        self.max_delete_percent.setRange(1, 100)
        self.max_delete_percent.setValue(int(self.cfg["max_delete_percent"]))
        self.max_delete_percent.setSuffix(" % of tracked files")
        sform.addRow("…or more than:", self.max_delete_percent)

        self.abort_if_missing = QCheckBox(
            "Refuse to sync if the local directory is empty but files are tracked"
        )
        self.abort_if_missing.setChecked(bool(self.cfg["abort_if_local_missing"]))
        sform.addRow(self.abort_if_missing)

        self.first_run_approval = QCheckBox(
            "Require approval before the first reconciliation"
        )
        self.first_run_approval.setChecked(bool(self.cfg["require_approval_first_run"]))
        sform.addRow(self.first_run_approval)

        outer.addWidget(safety)

        # ── Transfer + startup ──
        tuning = QGroupBox("Transfers and startup")
        tform = QFormLayout(tuning)

        self.transfers = QSpinBox()
        self.transfers.setRange(1, 128)
        self.transfers.setValue(int(self.cfg["transfers"]))
        tform.addRow("Parallel transfers:", self.transfers)

        self.checkers = QSpinBox()
        self.checkers.setRange(1, 128)
        self.checkers.setValue(int(self.cfg["checkers"]))
        tform.addRow("Parallel checkers:", self.checkers)

        self.bwlimit = QLineEdit(str(self.cfg["bwlimit"]))
        self.bwlimit.setPlaceholderText("e.g. 50M — leave empty for unlimited")
        tform.addRow("Bandwidth limit:", self.bwlimit)

        self.extra_flags = QLineEdit(str(self.cfg["extra_flags"]))
        self.extra_flags.setPlaceholderText("extra rclone flags, space separated")
        tform.addRow("Extra rclone flags:", self.extra_flags)

        self.start_minimized = QCheckBox("Start minimised to the system tray")
        self.start_minimized.setChecked(bool(self.cfg["start_minimized"]))
        tform.addRow(self.start_minimized)

        self.autostart = QCheckBox("Launch automatically at login")
        self.autostart.setChecked(bool(self.cfg["autostart"]))
        tform.addRow(self.autostart)

        self.notifications = QCheckBox("Show desktop notifications")
        self.notifications.setChecked(bool(self.cfg["notifications"]))
        tform.addRow(self.notifications)

        outer.addWidget(tuning)

        save = QPushButton("Save settings")
        save.setFixedHeight(34)
        save.clicked.connect(self._save)
        outer.addWidget(save)
        outer.addStretch()

    @staticmethod
    def _select(combo: QComboBox, value: str) -> None:
        index = combo.findData(value)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _pick_dir(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self, "Select the directory to sync", self.local.text()
        )
        if chosen:
            self.local.setText(chosen)

    def _remote_string(self) -> str:
        name = self.remote_name.currentText().strip().rstrip(":")
        bucket = self.remote_bucket.text().strip().strip("/")
        return f"{name}:{bucket}" if name else ""

    def _test_remote(self) -> None:
        remote = self._remote_string()
        if not remote:
            self.test_result.setText("Set a remote name first.")
            return
        self.test_result.setText("Testing…")
        QApplication.processEvents()
        ok, message = self.rclone.check_access(remote)
        color = "#27ae60" if ok else "#e74c3c"
        self.test_result.setText(f'<span style="color:{color}">{message}</span>')

    def _save(self) -> None:
        remote = self._remote_string()
        if ":" not in remote:
            QMessageBox.warning(
                self, APP_NAME,
                "The remote must be an rclone remote name plus a bucket, "
                "for example  cubbit:my-bucket",
            )
            return

        local_path = Path(os.path.expanduser(self.local.text().strip()))
        if not local_path.is_dir():
            QMessageBox.warning(
                self, APP_NAME, f"Local directory does not exist:\n{local_path}"
            )
            return

        old_local = self.cfg["local_dir"]
        old_remote = self.cfg.remote

        self.cfg["local_dir"] = str(local_path)
        self.cfg["remote_path"] = remote
        self.cfg["delete_policy"] = self.delete_policy.currentData()
        self.cfg["trash_retention_days"] = self.retention.value()
        self.cfg["conflict_policy"] = self.conflict_policy.currentData()
        self.cfg["detect_renames"] = self.detect_renames.isChecked()
        self.cfg["use_hashes"] = self.use_hashes.isChecked()
        self.cfg["use_server_modtime"] = self.server_modtime.isChecked()
        self.cfg["follow_symlinks"] = self.follow_symlinks.isChecked()
        self.cfg["remove_empty_dirs"] = self.remove_empty.isChecked()
        self.cfg["auto_sync"] = self.auto_sync.isChecked()
        self.cfg["watch_local"] = self.watch_local.isChecked()
        self.cfg["poll_remote"] = self.poll_remote.isChecked()
        self.cfg["check_interval"] = self.interval.value()
        self.cfg["debounce_seconds"] = self.debounce.value()
        self.cfg["max_delete_files"] = self.max_delete_files.value()
        self.cfg["max_delete_percent"] = self.max_delete_percent.value()
        self.cfg["abort_if_local_missing"] = self.abort_if_missing.isChecked()
        self.cfg["require_approval_first_run"] = self.first_run_approval.isChecked()
        self.cfg["transfers"] = self.transfers.value()
        self.cfg["checkers"] = self.checkers.value()
        self.cfg["bwlimit"] = self.bwlimit.text().strip()
        self.cfg["extra_flags"] = self.extra_flags.text().strip()
        self.cfg["start_minimized"] = self.start_minimized.isChecked()
        self.cfg["autostart"] = self.autostart.isChecked()
        self.cfg["notifications"] = self.notifications.isChecked()
        self.cfg.save()

        if str(local_path) != old_local or remote != old_remote:
            QMessageBox.information(
                self, APP_NAME,
                "The sync pair changed, so the tracked baseline no longer "
                "applies. CubbitSync will reconcile the new pair from scratch "
                "and show you a preview before moving anything.",
            )
        self.settings_saved.emit()


# ── Main window ──────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):
    def __init__(self, cfg: Config, filters: Filters, state: State, rclone: Rclone):
        super().__init__()
        self.cfg = cfg
        self.filters = filters
        self.state = state
        self.rclone = rclone
        self.machine = machine_id()

        self.worker: SyncWorker | None = None
        self.watcher: FileWatcher | None = None
        self.paused = False
        self.pending_sync = False
        self.last_plan: Plan | None = None
        self._pair_key = self._current_pair_key()

        self.debounce_timer = QTimer(self, singleShot=True)
        self.debounce_timer.timeout.connect(lambda: self.request_sync("local change"))

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(lambda: self.request_sync("scheduled check"))

        self._build_ui()
        self._build_tray()
        self._check_environment()
        self.apply_settings()
        self._first_run_check()

    # ── construction ──────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        self.setWindowTitle(f"{APP_NAME} {APP_VERSION}")
        self.setWindowIcon(make_icon("idle", 32))
        self.setMinimumSize(860, 620)
        self.resize(940, 700)

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(8, 8, 8, 4)
        layout.setSpacing(6)

        bar = QHBoxLayout()
        self.btn_sync = QPushButton("⇅  Sync now")
        self.btn_sync.setFixedHeight(34)
        self.btn_sync.setToolTip("Reconcile both sides now")
        self.btn_sync.clicked.connect(lambda: self.request_sync("manual", force_ui=True))

        self.btn_preview = QPushButton("👁  Preview")
        self.btn_preview.setFixedHeight(34)
        self.btn_preview.setToolTip("Show what a sync would do, without changing anything")
        self.btn_preview.clicked.connect(self.run_preview)

        self.btn_pause = QPushButton("⏸  Pause")
        self.btn_pause.setCheckable(True)
        self.btn_pause.setFixedHeight(34)
        self.btn_pause.clicked.connect(self.toggle_pause)

        self.btn_cancel = QPushButton("✕  Cancel")
        self.btn_cancel.setFixedHeight(34)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self.cancel_sync)

        bar.addWidget(self.btn_sync)
        bar.addWidget(self.btn_preview)
        bar.addStretch()
        bar.addWidget(self.btn_pause)
        bar.addWidget(self.btn_cancel)
        layout.addLayout(bar)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)

        self.status_tab = StatusTab()
        self.status_tab.btn_adopt.clicked.connect(self.adopt_baseline)
        self.status_tab.btn_reset.clicked.connect(self.reset_baseline)
        self.tabs.addTab(self.status_tab, "Status")

        self.activity_tab = ActivityTab(int(self.cfg["max_log_lines"]))
        self.tabs.addTab(self.activity_tab, "Activity")

        self.changes_tab = ChangesTab(self.state, int(self.cfg["max_change_entries"]))
        self.tabs.addTab(self.changes_tab, "Changes")

        self.filters_tab = FiltersTab(self.cfg, self.filters)
        self.filters_tab.filters_saved.connect(self._on_filters_saved)
        self.tabs.addTab(self.filters_tab, "Filters")

        self.settings_tab = SettingsTab(self.cfg, self.rclone)
        self.settings_tab.settings_saved.connect(self._on_settings_saved)
        self.tabs.addTab(self.settings_tab, "Settings")

        footer = QFrame()
        footer.setFrameStyle(QFrame.StyledPanel | QFrame.Sunken)
        frow = QHBoxLayout(footer)
        frow.setContentsMargins(8, 3, 8, 3)
        self.status_dot = QLabel("●")
        self.status_dot.setFixedWidth(16)
        self.status_text = QLabel("Starting…")
        self.progress = QProgressBar()
        self.progress.setFixedWidth(220)
        self.progress.setVisible(False)
        self.status_extra = QLabel("")
        self.status_extra.setStyleSheet("color:#888;")
        frow.addWidget(self.status_dot)
        frow.addWidget(self.status_text)
        frow.addStretch()
        frow.addWidget(self.status_extra)
        frow.addWidget(self.progress)
        layout.addWidget(footer)

    def _build_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return

        self.tray = QSystemTrayIcon(make_icon("idle"), self)
        self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(
            lambda reason: self.show_window()
            if reason == QSystemTrayIcon.DoubleClick else None
        )

        menu = QMenu()
        self.tray_state = menu.addAction("● Idle")
        self.tray_state.setEnabled(False)
        menu.addSeparator()
        menu.addAction("Show window", self.show_window)
        menu.addSeparator()
        menu.addAction("⇅  Sync now", lambda: self.request_sync("tray", force_ui=True))
        menu.addAction("👁  Preview changes", self.run_preview)
        menu.addAction("📋  Recent changes", self.show_changes)
        menu.addSeparator()
        self.tray_pause = menu.addAction("⏸  Pause")
        self.tray_pause.setCheckable(True)
        self.tray_pause.triggered.connect(self._toggle_pause_from_tray)
        menu.addSeparator()
        menu.addAction("Quit", self.quit)

        self.tray.setContextMenu(menu)
        self.tray.show()

    # ── environment checks ────────────────────────────────────────────────

    def _check_environment(self) -> None:
        if not self.rclone.available():
            self.status_tab.show_banner(
                "<b>rclone is not installed.</b> CubbitSync cannot transfer "
                "anything without it. Install it with "
                "<code>sudo apt install rclone</code>.",
                "#e74c3c",
            )
            self.activity_tab.append("rclone binary not found")
            return

        version = self.rclone.version()
        self.activity_tab.append(
            "rclone v" + ".".join(str(part) for part in version)
            + f" · config {self.rclone.config_file_path()}"
        )
        if not FileWatcher.available():
            self.activity_tab.append(
                "inotifywait not found — install inotify-tools for instant "
                "upload on local changes; scheduled polling still works."
            )

    def _current_pair_key(self) -> str:
        return f"{self.cfg.local_dir}→{self.cfg.remote}"

    def _first_run_check(self) -> None:
        stored = self.state.get_meta("pair_key")
        if stored and stored != self._pair_key:
            self.state.clear_baseline()
            self.activity_tab.append(
                "sync pair changed — baseline cleared, will reconcile from scratch"
            )
        self.state.set_meta("pair_key", self._pair_key)

        if self.state.baseline_count() == 0:
            self.status_tab.show_banner(
                "<b>Not reconciled yet.</b> CubbitSync has no record of how the "
                "two sides relate, so automatic sync is on hold. Click "
                "<b>Preview</b> to see exactly what the first sync would do — "
                "nothing moves until you approve it.",
                "#e67e22",
            )
            self.set_status("paused", "Awaiting first reconciliation")

    # ── settings application ──────────────────────────────────────────────

    def apply_settings(self) -> None:
        self.status_tab.local_dir.setText(str(self.cfg.local_dir))
        self.status_tab.remote.setText(self.cfg.remote)
        self.status_tab.machine.setText(self.machine)
        self.status_tab.tracked.setText(f"{self.state.baseline_count():,}")

        policy_labels = {
            DELETE_TRASH: f"deletions → remote trash, kept {self.cfg['trash_retention_days']}d",
            DELETE_HARD: "deletions → permanent",
            DELETE_NEVER: "deletions → not propagated",
        }
        conflict_labels = {
            CONFLICT_NEWER_WINS: "conflicts → newer wins, loser kept",
            CONFLICT_KEEP_BOTH: "conflicts → keep both",
            CONFLICT_REMOTE_WINS: "conflicts → remote wins",
            CONFLICT_LOCAL_WINS: "conflicts → local wins",
        }
        self.status_tab.policies.setText(
            policy_labels.get(self.cfg["delete_policy"], "?")
            + " · "
            + conflict_labels.get(self.cfg["conflict_policy"], "?")
        )

        last = self.state.get_meta("last_sync")
        if last:
            self.status_tab.last_sync.setText(
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(last)))
            )

        self._restart_watcher()
        self._restart_poller()
        self._manage_autostart()

    def _restart_watcher(self) -> None:
        if self.watcher:
            self.watcher.stop()
            self.watcher = None

        active = (
            self.cfg["auto_sync"] and self.cfg["watch_local"] and not self.paused
        )
        if not active:
            self.status_tab.watcher.setText("Paused" if self.paused else "Disabled")
            self.status_tab.watcher.setStyleSheet("color:#95a5a6;")
            return

        root = self.cfg.local_dir
        if not root.is_dir():
            self.status_tab.watcher.setText(f"Directory not found: {root}")
            self.status_tab.watcher.setStyleSheet("color:#e74c3c;")
            return

        self.watcher = FileWatcher(
            root,
            self.filters.inotify_exclude(root),
            on_change=self._on_local_change,
            on_error=self._on_watcher_error,
        )
        self.watcher.start()
        self.status_tab.watcher.setText(f"Watching {root}")
        self.status_tab.watcher.setStyleSheet("color:#27ae60;")

    def _restart_poller(self) -> None:
        self.poll_timer.stop()
        active = (
            self.cfg["auto_sync"] and self.cfg["poll_remote"] and not self.paused
        )
        if not active:
            self.status_tab.poller.setText("Paused" if self.paused else "Disabled")
            self.status_tab.poller.setStyleSheet("color:#95a5a6;")
            return
        interval = max(30, int(self.cfg["check_interval"]))
        self.poll_timer.start(interval * 1000)
        self.status_tab.poller.setText(f"Every {interval}s")
        self.status_tab.poller.setStyleSheet("color:#27ae60;")

    def _manage_autostart(self) -> None:
        try:
            AUTOSTART_FILE.parent.mkdir(parents=True, exist_ok=True)
            if self.cfg["autostart"]:
                AUTOSTART_FILE.write_text(
                    "[Desktop Entry]\n"
                    "Type=Application\n"
                    f"Name={APP_NAME}\n"
                    "Exec=/usr/bin/cubbit-sync\n"
                    "Icon=cubbit-sync\n"
                    "Terminal=false\n"
                    "X-GNOME-Autostart-enabled=true\n"
                    "Comment=Bidirectional file sync with Cubbit\n"
                )
            elif AUTOSTART_FILE.exists():
                AUTOSTART_FILE.unlink()
        except OSError as exc:
            self.activity_tab.append(f"could not update autostart entry: {exc}")

    def _on_settings_saved(self) -> None:
        new_key = self._current_pair_key()
        if new_key != self._pair_key:
            self._pair_key = new_key
            self.state.clear_baseline()
            self.state.set_meta("pair_key", new_key)
        self.apply_settings()
        self._first_run_check()
        self.activity_tab.append("settings saved")

    def _on_filters_saved(self) -> None:
        self._restart_watcher()
        self.activity_tab.append("filters saved — watcher restarted")

    # ── event handlers ────────────────────────────────────────────────────

    def _on_local_change(self, relative_path: str) -> None:
        if self.paused or not self.cfg["auto_sync"]:
            return
        if self.state.baseline_count() == 0:
            return          # not reconciled yet; do not act on changes
        self.activity_tab.append(f"local change: {relative_path}")
        self.debounce_timer.start(int(self.cfg["debounce_seconds"]) * 1000)

    def _on_watcher_error(self, message: str) -> None:
        self.activity_tab.append(f"watcher: {message}")
        self.status_tab.watcher.setText(message.splitlines()[0][:120])
        self.status_tab.watcher.setStyleSheet("color:#e74c3c;")
        if "inotify ran out of watches" in message:
            self.status_tab.show_banner(
                "<b>inotify ran out of watches.</b><br>"
                + message.replace("\n", "<br>"),
                "#e74c3c",
            )

    # ── sync orchestration ────────────────────────────────────────────────

    def request_sync(self, trigger: str, force_ui: bool = False) -> None:
        if self.worker and self.worker.isRunning():
            self.pending_sync = True
            self.activity_tab.append(f"{trigger}: sync already running, queued")
            return
        if not force_ui:
            if self.paused or not self.cfg["auto_sync"]:
                return
            if self.state.baseline_count() == 0:
                return
        self.activity_tab.append(f"sync triggered by {trigger}")
        self._start_worker(MODE_SYNC)

    def run_preview(self) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(
                self, APP_NAME, "A sync is already running. Wait for it to finish."
            )
            return
        self._start_worker(MODE_PREVIEW)

    def adopt_baseline(self) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, APP_NAME, "Wait for the current sync to finish.")
            return
        confirm = QMessageBox.question(
            self, APP_NAME,
            "Record the current state of both sides as already synchronised?\n\n"
            "No file is uploaded, downloaded or deleted. Anything that exists "
            "on only one side stays there and will not be propagated — only "
            "changes made from now on will sync.",
        )
        if confirm == QMessageBox.Yes:
            self._start_worker(MODE_ADOPT)

    def reset_baseline(self) -> None:
        if self.worker and self.worker.isRunning():
            QMessageBox.information(self, APP_NAME, "Wait for the current sync to finish.")
            return
        confirm = QMessageBox.question(
            self, APP_NAME,
            "Discard the tracked baseline?\n\n"
            "No file is touched. The next sync starts from scratch and shows "
            "you a preview before moving anything.",
        )
        if confirm == QMessageBox.Yes:
            self.state.clear_baseline()
            self.status_tab.tracked.setText("0")
            self.activity_tab.append("baseline reset")
            self._first_run_check()

    def _start_worker(self, mode: str, plan: Plan | None = None) -> None:
        engine = SyncEngine(
            self.cfg, self.filters, self.state, self.rclone, self.machine
        )
        self.worker = SyncWorker(engine, mode, plan, lock_path=LOCK_FILE)
        self.worker.log_line.connect(self.activity_tab.append)
        self.worker.file_event.connect(self._on_file_event)
        self.worker.phase_changed.connect(self._on_phase)
        self.worker.transfer_stats.connect(self._on_stats)
        self.worker.planned.connect(self._on_planned)
        self.worker.cycle_done.connect(self._on_cycle_done)
        self.worker.adopted.connect(self._on_adopted)
        self.worker.blocked.connect(self._on_blocked)
        self.worker.failed.connect(self._on_failed)
        self.worker.finished.connect(self._on_worker_finished)

        self.btn_cancel.setEnabled(True)
        self.btn_sync.setEnabled(False)
        self.btn_preview.setEnabled(False)
        self.worker.start()

    def cancel_sync(self) -> None:
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.activity_tab.append("cancellation requested")
            self.btn_cancel.setEnabled(False)

    def _on_worker_finished(self) -> None:
        self.btn_cancel.setEnabled(False)
        self.btn_sync.setEnabled(True)
        self.btn_preview.setEnabled(True)
        self.progress.setVisible(False)
        self.status_tab.tracked.setText(f"{self.state.baseline_count():,}")
        if self.pending_sync and not self.paused:
            self.pending_sync = False
            QTimer.singleShot(1000, lambda: self.request_sync("queued change"))

    def _on_file_event(self, kind: str, path: str, detail: str) -> None:
        if kind in (CONFLICT, DELETE_REMOTE, DELETE_LOCAL, RENAME_LOCAL, RENAME_REMOTE):
            label = ACTION_LABELS.get(kind, kind)
            self.activity_tab.append(f"{label}: {path} {detail}".rstrip())

    def _on_phase(self, name: str, current: int, total: int) -> None:
        status_map = {
            "Scanning local files": "scanning",
            "Listing remote objects": "scanning",
            "Comparing": "scanning",
            "Verifying": "scanning",
            "Uploading": "uploading",
            "Downloading": "downloading",
            "Resolving conflicts": "conflict",
            "Idle": "idle",
        }
        state = status_map.get(name, "scanning")
        if name == "Idle":
            self.set_status("idle", "Idle — watching for changes")
            self.progress.setVisible(False)
            self.status_extra.setText("")
            return

        self.set_status(state, name)
        if total:
            self.progress.setVisible(True)
            self.progress.setMaximum(total)
            self.progress.setValue(current)
            self.status_extra.setText(f"{current:,}/{total:,}")
        else:
            self.progress.setVisible(True)
            self.progress.setMaximum(0)

    def _on_stats(self, stats) -> None:
        if stats.bytes_total:
            self.status_extra.setText(
                f"{human_bytes(stats.bytes_done)} / {human_bytes(stats.bytes_total)}"
                f"  ·  {human_bytes(stats.speed)}/s"
            )
        elif stats.speed:
            self.status_extra.setText(f"{human_bytes(stats.speed)}/s")

    def _on_planned(self, plan: Plan) -> None:
        self.last_plan = plan
        self.activity_tab.append(f"plan: {plan.summary()}")
        if self.worker and self.worker.mode == MODE_PREVIEW:
            self._show_plan_dialog(plan)

    def _show_plan_dialog(self, plan: Plan, blocked_reason: str = "") -> None:
        dialog = PlanDialog(plan, self.cfg, self, blocked_reason)
        dialog.edit_filters_requested.connect(
            lambda: (self.show_window(), self.tabs.setCurrentWidget(self.filters_tab))
        )
        if dialog.exec_() == QDialog.Accepted and not plan.is_empty():
            self.activity_tab.append("plan approved — applying")
            self._start_worker(MODE_APPLY, plan)

    def _on_cycle_done(self, plan: Plan, result: Result) -> None:
        self.status_tab.last_result.setText(result.summary())
        self.activity_tab.append(f"sync finished: {result.summary()}")
        for error in result.errors[:10]:
            self.activity_tab.append(f"error: {error}")

        last = self.state.get_meta("last_sync")
        if last:
            self.status_tab.last_sync.setText(
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(last)))
            )
        self.changes_tab.reload()
        self.state.prune_history()

        if self.state.baseline_count() > 0:
            self.status_tab.hide_banner()

        if result.errors:
            self.set_status("error", "Finished with errors — see Activity")
        elif result.cancelled:
            self.set_status("paused", "Sync cancelled")

        if self.cfg["notifications"] and self.tray and not result.summary().startswith("already"):
            self.tray.showMessage(
                APP_NAME,
                result.summary(),
                QSystemTrayIcon.Warning if result.errors else QSystemTrayIcon.Information,
                4000,
            )

    def _on_adopted(self, count: int) -> None:
        self.activity_tab.append(f"baseline adopted: {count:,} file(s) recorded")
        self.status_tab.tracked.setText(f"{count:,}")
        self.status_tab.hide_banner()

    def _on_blocked(self, plan: Plan, reason: str) -> None:
        self.activity_tab.append(f"safety check blocked the sync: {reason}")
        self.set_status("error", "Sync blocked by a safety check")
        if plan is not None:
            self.show_window()
            self._show_plan_dialog(plan, blocked_reason=reason)
        else:
            QMessageBox.warning(self, APP_NAME, reason)

    def _on_failed(self, message: str) -> None:
        self.activity_tab.append(f"sync failed: {message}")
        self.set_status("error", "Sync failed — see Activity")
        if self.cfg["notifications"] and self.tray:
            self.tray.showMessage(
                APP_NAME, message.splitlines()[0][:200],
                QSystemTrayIcon.Critical, 6000,
            )

    # ── pause ─────────────────────────────────────────────────────────────

    def toggle_pause(self) -> None:
        self.paused = self.btn_pause.isChecked()
        self._apply_pause()

    def _toggle_pause_from_tray(self, checked: bool) -> None:
        self.paused = checked
        self.btn_pause.setChecked(checked)
        self._apply_pause()

    def _apply_pause(self) -> None:
        if self.paused:
            self.btn_pause.setText("▶  Resume")
            self.set_status("paused", "Automatic sync paused")
            self.debounce_timer.stop()
        else:
            self.btn_pause.setText("⏸  Pause")
            self.set_status("idle", "Idle — watching for changes")
        self._restart_watcher()
        self._restart_poller()
        if hasattr(self, "tray_pause") and self.tray_pause:
            self.tray_pause.setChecked(self.paused)

    # ── status plumbing ───────────────────────────────────────────────────

    def set_status(self, state: str, message: str) -> None:
        color = STATUS_COLORS.get(state, STATUS_COLORS["idle"])
        self.status_tab.state.setText(message)
        self.status_tab.state.setStyleSheet(f"font-weight:bold; color:{color};")
        self.status_dot.setStyleSheet(f"color:{color}; font-size:14px;")
        self.status_text.setText(message)
        if self.tray:
            self.tray.setIcon(make_icon(state))
            self.tray.setToolTip(f"{APP_NAME} — {message}")
            self.tray_state.setText(f"● {message}")

    # ── window plumbing ───────────────────────────────────────────────────

    def show_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def show_changes(self) -> None:
        self.show_window()
        self.tabs.setCurrentWidget(self.changes_tab)
        self.changes_tab.reload()

    def closeEvent(self, event) -> None:
        if self.tray and self.tray.isVisible():
            self.hide()
            event.ignore()
        else:
            self.quit()

    def quit(self) -> None:
        if self.watcher:
            self.watcher.stop()
        self.poll_timer.stop()
        if self.worker and self.worker.isRunning():
            self.worker.cancel()
            self.worker.wait(5000)
        self.state.close()
        QApplication.quit()

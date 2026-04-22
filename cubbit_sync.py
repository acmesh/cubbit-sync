#!/usr/bin/env python3
"""
CubbitSync – Smart file sync for Cubbit/rclone storage
Version 1.1.0

Upload  : only when local files change (inotify → debounce → cubbitsync_up)
Download: only when remote files change (rclone lsjson diff → cubbitsync_down)
Idle    : when neither side has changed
"""

import sys
import os
import json
import html as _html
import subprocess
import time
from datetime import datetime
from pathlib import Path

from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QTextEdit, QSystemTrayIcon, QMenu, QAction,
    QTabWidget, QLineEdit, QSpinBox, QCheckBox, QFileDialog,
    QGroupBox, QFormLayout, QFrame, QMessageBox
)
from PyQt5.QtCore import (
    Qt, QThread, pyqtSignal, QTimer, QRectF, QPointF
)
from PyQt5.QtGui import (
    QIcon, QPixmap, QColor, QPainter, QBrush, QPen,
    QPolygonF, QFont, QTextCursor
)

# ── Constants ────────────────────────────────────────────────────────────────

APP_NAME    = "CubbitSync"
APP_VERSION = "1.1.0"
CONFIG_FILE = Path.home() / ".config" / "cubbit-sync" / "config.json"
AUTOSTART   = Path.home() / ".config" / "autostart" / "cubbit-sync.desktop"

DEFAULT_CONFIG = {
    "local_dir":          str(Path.home() / "Cubbit"),
    "up_script":          str(Path.home() / "bin" / "cubbitsync_up"),
    "down_script":        str(Path.home() / "bin" / "cubbitsync_down"),
    "remote_path":        "cubbit:my-bucket/",
    "auto_sync_up":       True,
    "auto_sync_down":     True,
    "check_interval":     300,      # seconds between remote lsjson checks
    "debounce_seconds":   5,
    "start_minimized":    True,
    "autostart":          False,
    "max_log_lines":      500,
    "max_change_entries": 200,
}

STATUS_COLORS = {
    "idle":         "#4a90d9",
    "syncing_up":   "#27ae60",
    "syncing_down": "#3498db",
    "error":        "#e74c3c",
    "paused":       "#95a5a6",
    "checking":     "#e67e22",
}


# ── Icon factory ─────────────────────────────────────────────────────────────

def make_icon(status: str = "idle", size: int = 22) -> QIcon:
    """Draw a cloud icon tinted by status, with an up/down arrow when syncing."""
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.Antialiasing)

    c = QColor(STATUS_COLORS.get(status, STATUS_COLORS["idle"]))
    s = size / 22.0

    p.setBrush(c)
    p.setPen(Qt.NoPen)
    p.drawEllipse(QRectF(1*s,  8*s,  8*s,  8*s))
    p.drawEllipse(QRectF(5*s,  4*s, 10*s, 10*s))
    p.drawEllipse(QRectF(13*s, 8*s,  7*s,  7*s))
    p.drawRect(   QRectF(2*s,  12*s, 18*s, 4*s))

    p.setBrush(Qt.white)
    p.setPen(Qt.NoPen)
    cx = size / 2.0
    if status == "syncing_up":
        p.drawPolygon(QPolygonF([
            QPointF(cx,         14*s),
            QPointF(cx - 3*s,   18*s),
            QPointF(cx - 1.5*s, 18*s),
            QPointF(cx - 1.5*s, 21*s),
            QPointF(cx + 1.5*s, 21*s),
            QPointF(cx + 1.5*s, 18*s),
            QPointF(cx + 3*s,   18*s),
        ]))
    elif status == "syncing_down":
        p.drawPolygon(QPolygonF([
            QPointF(cx,         21*s),
            QPointF(cx - 3*s,   17*s),
            QPointF(cx - 1.5*s, 17*s),
            QPointF(cx - 1.5*s, 14*s),
            QPointF(cx + 1.5*s, 14*s),
            QPointF(cx + 1.5*s, 17*s),
            QPointF(cx + 3*s,   17*s),
        ]))

    p.end()
    return QIcon(pix)


# ── Config ───────────────────────────────────────────────────────────────────

class Config:
    def __init__(self):
        self.data = dict(DEFAULT_CONFIG)
        self._load()

    def _load(self):
        if CONFIG_FILE.exists():
            try:
                with open(CONFIG_FILE) as f:
                    self.data.update(json.load(f))
            except Exception:
                pass

    def save(self):
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w") as f:
            json.dump(self.data, f, indent=2)

    def __getitem__(self, k):     return self.data[k]
    def __setitem__(self, k, v):  self.data[k] = v
    def get(self, k, d=None):     return self.data.get(k, d)


# ── Sync worker thread ───────────────────────────────────────────────────────

class SyncThread(QThread):
    output   = pyqtSignal(str)
    finished = pyqtSignal(bool, str)   # (success, message)

    def __init__(self, script: str, direction: str):
        super().__init__()
        self.script    = script
        self.direction = direction
        self._proc     = None
        self._cancel   = False

    def run(self):
        self._cancel = False
        ts = datetime.now().strftime("%H:%M:%S")
        self.output.emit(f"[{ts}] ── Starting sync {self.direction} ──")

        if not os.path.isfile(self.script):
            self.finished.emit(False, f"Script not found: {self.script}")
            return
        try:
            self._proc = subprocess.Popen(
                [self.script],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
            for line in self._proc.stdout:
                if self._cancel:
                    break
                line = line.rstrip()
                if line:
                    self.output.emit(f"  {line}")
            self._proc.wait()

            if self._cancel:
                self.finished.emit(False, "Sync cancelled")
            elif self._proc.returncode == 0:
                self.finished.emit(True, f"Sync {self.direction} completed successfully")
            else:
                self.finished.emit(False,
                    f"Sync {self.direction} failed (exit {self._proc.returncode})")
        except Exception as e:
            self.finished.emit(False, f"Sync error: {e}")

    def cancel(self):
        self._cancel = True
        if self._proc:
            self._proc.terminate()


# ── inotifywait file watcher ─────────────────────────────────────────────────

class FileWatcher(QThread):
    changed = pyqtSignal(str)
    error   = pyqtSignal(str)

    def __init__(self, watch_dir: str):
        super().__init__()
        self.watch_dir = watch_dir
        self._running  = False
        self._proc     = None

    def run(self):
        self._running = True
        try:
            self._proc = subprocess.Popen(
                [
                    "inotifywait", "-r", "-m",
                    "-e", "close_write,create,delete,move",
                    "--format", "%e %w%f",
                    "--quiet",
                    self.watch_dir,
                ],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            for line in self._proc.stdout:
                if not self._running:
                    break
                line = line.strip()
                if line:
                    parts = line.split(" ", 1)
                    self.changed.emit(parts[1] if len(parts) > 1 else line)
        except FileNotFoundError:
            self.error.emit(
                "inotifywait not found — install the inotify-tools package.")
        except Exception as e:
            if self._running:
                self.error.emit(f"Watcher error: {e}")

    def stop(self):
        self._running = False
        if self._proc:
            self._proc.terminate()
            self._proc = None


# ── Remote change checker ─────────────────────────────────────────────────────
#
# Polls `rclone lsjson --recursive --fast-list --files-only <remote>` every
# check_interval seconds and emits remote_changed(list) when the remote
# snapshot differs from the previous one.  Never fires on the first run —
# it only establishes a baseline.
#
# Call request_refresh() after a successful upload so the checker adopts the
# new remote state as its baseline and does NOT trigger a redundant download.

class RemoteChecker(QThread):
    remote_changed = pyqtSignal(list)   # list of {path, type} dicts
    error          = pyqtSignal(str)

    def __init__(self, remote: str, interval: int):
        super().__init__()
        self._remote   = remote
        self._interval = max(interval, 30)
        self._running  = False
        self._baseline = None    # None until first snapshot is taken
        self._refresh  = False   # flag: re-baseline without triggering download

    # ── public API (may be called from main thread) ───────────────────────────

    def request_refresh(self):
        """Call after a successful upload to avoid a false-positive download."""
        self._refresh = True

    def stop(self):
        self._running = False

    # ── thread body ───────────────────────────────────────────────────────────

    def run(self):
        self._running = True

        # Establish baseline (no comparison on first snapshot)
        snap = self._fetch()
        if snap is not None:
            self._baseline = snap

        while self._running:
            # Interruptible sleep: check _running every second
            for _ in range(self._interval):
                if not self._running:
                    return
                time.sleep(1)

            if not self._running:
                return

            snap = self._fetch()
            if snap is None:
                continue   # error already emitted; keep going

            if self._refresh:
                # Adopt new snapshot as baseline without comparing
                self._baseline = snap
                self._refresh  = False
                continue

            if self._baseline is None:
                self._baseline = snap
                continue

            changes = self._diff(snap)
            self._baseline = snap

            if changes:
                self.remote_changed.emit(changes)

    def _fetch(self) -> dict | None:
        """Return {path: (size, mtime)} for all files on the remote, or None on error."""
        try:
            result = subprocess.run(
                [
                    "rclone", "lsjson",
                    "--recursive", "--fast-list", "--files-only",
                    self._remote,
                ],
                capture_output=True, text=True, timeout=180,
            )
            if result.returncode != 0:
                self.error.emit(
                    f"rclone lsjson error (exit {result.returncode}): "
                    f"{result.stderr.strip()[:120]}")
                return None
            entries = json.loads(result.stdout or "[]")
            return {e["Path"]: (e["Size"], e["ModTime"]) for e in entries}
        except subprocess.TimeoutExpired:
            self.error.emit("rclone lsjson timed out after 180 s")
            return None
        except Exception as e:
            self.error.emit(f"RemoteChecker: {e}")
            return None

    def _diff(self, new: dict) -> list:
        """Return list of change dicts against self._baseline."""
        old = self._baseline
        changes = []
        old_set = set(old.keys())
        new_set = set(new.keys())
        for p in new_set - old_set:
            changes.append({"path": p, "type": "added"})
        for p in old_set - new_set:
            changes.append({"path": p, "type": "deleted"})
        for p in old_set & new_set:
            if new[p] != old[p]:
                changes.append({"path": p, "type": "modified"})
        return changes


# ── Status bar ────────────────────────────────────────────────────────────────

class StatusBar(QFrame):
    def __init__(self):
        super().__init__()
        self.setFrameStyle(QFrame.StyledPanel | QFrame.Sunken)
        lo = QHBoxLayout(self)
        lo.setContentsMargins(8, 3, 8, 3)

        self._dot   = QLabel("●")
        self._dot.setFixedWidth(18)
        self._msg   = QLabel("Idle")
        self._right = QLabel("")
        self._right.setAlignment(Qt.AlignRight)

        lo.addWidget(self._dot)
        lo.addWidget(self._msg)
        lo.addStretch()
        lo.addWidget(self._right)

    def set_status(self, status: str, message: str, extra: str = ""):
        color = STATUS_COLORS.get(status, STATUS_COLORS["idle"])
        self._dot.setStyleSheet(f"color:{color}; font-size:14px;")
        self._msg.setText(message)
        self._right.setText(extra)


# ── Log panel ─────────────────────────────────────────────────────────────────

class LogPanel(QWidget):
    def __init__(self, max_lines: int = 500):
        super().__init__()
        self._max = max_lines
        lo = QVBoxLayout(self)
        lo.setContentsMargins(0, 0, 0, 0)
        lo.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("<b>Sync Log</b>"))
        hdr.addStretch()
        btn = QPushButton("Clear")
        btn.setFixedWidth(55)
        btn.clicked.connect(self.clear)
        hdr.addWidget(btn)
        lo.addLayout(hdr)

        self._text = QTextEdit()
        self._text.setReadOnly(True)
        self._text.setFont(QFont("Monospace", 9))
        self._text.setStyleSheet(
            "background:#1e1e1e; color:#d4d4d4; border:1px solid #444;")
        lo.addWidget(self._text)

    def append(self, line: str):
        self._text.append(line)
        doc = self._text.document()
        while doc.blockCount() > self._max:
            cur = self._text.textCursor()
            cur.movePosition(cur.Start)
            cur.select(cur.BlockUnderCursor)
            cur.removeSelectedText()
            cur.deleteChar()
        self._text.verticalScrollBar().setValue(
            self._text.verticalScrollBar().maximum())

    def clear(self):
        self._text.clear()


# ── Changes panel ─────────────────────────────────────────────────────────────
#
# Shows three categories of events, color-coded:
#   • Local changes (inotify)          → green  #2ecc71
#   • Remote changes (lsjson diff)     → blue   #3498db  (added/modified/deleted)
#   • Sync completion events           → gold   #f1c40f

_CHANGE_COLORS = {
    "local":    "#2ecc71",
    "added":    "#3498db",
    "modified": "#5dade2",
    "deleted":  "#e74c3c",
    "sync":     "#f1c40f",
}


class ChangesPanel(QWidget):
    def __init__(self, max_entries: int = 200):
        super().__init__()
        self._max = max_entries

        lo = QVBoxLayout(self)
        lo.setContentsMargins(0, 0, 0, 0)
        lo.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("<b>Recent Changes</b>"))
        hdr.addStretch()
        btn = QPushButton("Clear")
        btn.setFixedWidth(55)
        btn.clicked.connect(self.clear)
        hdr.addWidget(btn)
        lo.addLayout(hdr)

        self._text = QTextEdit()
        self._text.setReadOnly(True)
        self._text.setFont(QFont("Monospace", 9))
        self._text.setStyleSheet(
            "background:#1e1e1e; color:#d4d4d4; border:1px solid #444;")
        lo.addWidget(self._text)

    # ── public API ────────────────────────────────────────────────────────────

    def add_local_change(self, path: str, ts: str):
        self._add(ts, "local ", "change ", path, _CHANGE_COLORS["local"])

    def add_remote_change(self, path: str, change_type: str, ts: str):
        color = _CHANGE_COLORS.get(change_type, _CHANGE_COLORS["added"])
        self._add(ts, "remote", f"{change_type:<8}", path, color)

    def add_sync_event(self, msg: str, ts: str):
        self._add(ts, "sync  ", "", msg, _CHANGE_COLORS["sync"])

    def clear(self):
        self._text.clear()

    # ── internal ──────────────────────────────────────────────────────────────

    def _add(self, ts: str, source: str, kind: str, path: str, color: str):
        """Append one color-coded line using QTextCursor insertHtml."""
        safe_path = _html.escape(path)
        html = (
            f'<span style="color:#888888;font-family:monospace">[{ts}]</span>'
            f'<span style="color:{color};font-family:monospace"> {source} {kind} </span>'
            f'<span style="color:#cccccc;font-family:monospace">{safe_path}</span>'
        )
        cursor = self._text.textCursor()
        cursor.movePosition(QTextCursor.End)
        if not self._text.document().isEmpty():
            cursor.insertBlock()
        cursor.insertHtml(html)
        self._text.setTextCursor(cursor)
        self._text.ensureCursorVisible()

        # Trim to max_entries
        doc = self._text.document()
        while doc.blockCount() > self._max:
            cur = self._text.textCursor()
            cur.movePosition(QTextCursor.Start)
            cur.select(QTextCursor.BlockUnderCursor)
            cur.removeSelectedText()
            cur.deleteChar()


# ── Settings tab ──────────────────────────────────────────────────────────────

class SettingsTab(QWidget):
    changed = pyqtSignal()

    def __init__(self, config: Config):
        super().__init__()
        self._cfg = config
        self._build()

    def _build(self):
        lo = QVBoxLayout(self)

        # ── Paths ──
        grp_paths = QGroupBox("Sync Paths")
        fl = QFormLayout(grp_paths)

        self._local = QLineEdit(self._cfg["local_dir"])
        btn_local = QPushButton("…")
        btn_local.setFixedWidth(30)
        btn_local.clicked.connect(lambda: self._pick_dir(self._local))
        row = QHBoxLayout()
        row.addWidget(self._local)
        row.addWidget(btn_local)
        fl.addRow("Local directory:", row)

        self._up = QLineEdit(self._cfg["up_script"])
        btn_up = QPushButton("…")
        btn_up.setFixedWidth(30)
        btn_up.clicked.connect(lambda: self._pick_file(self._up))
        row2 = QHBoxLayout()
        row2.addWidget(self._up)
        row2.addWidget(btn_up)
        fl.addRow("Upload script:", row2)

        self._down = QLineEdit(self._cfg["down_script"])
        btn_down = QPushButton("…")
        btn_down.setFixedWidth(30)
        btn_down.clicked.connect(lambda: self._pick_file(self._down))
        row3 = QHBoxLayout()
        row3.addWidget(self._down)
        row3.addWidget(btn_down)
        fl.addRow("Download script:", row3)

        self._remote = QLineEdit(self._cfg.get("remote_path", "cubbit:my-bucket/"))
        fl.addRow("Remote path:", self._remote)

        lo.addWidget(grp_paths)

        # ── Auto-sync ──
        grp_auto = QGroupBox("Automatic Sync")
        fl2 = QFormLayout(grp_auto)

        self._auto_up = QCheckBox("Auto-upload when local files change (inotify)")
        self._auto_up.setChecked(self._cfg["auto_sync_up"])
        fl2.addRow(self._auto_up)

        self._auto_down = QCheckBox("Auto-download when remote files change (lsjson diff)")
        self._auto_down.setChecked(self._cfg["auto_sync_down"])
        fl2.addRow(self._auto_down)

        self._check_interval = QSpinBox()
        self._check_interval.setRange(30, 3600)
        self._check_interval.setValue(self._cfg.get("check_interval", 300))
        self._check_interval.setSuffix(" s")
        fl2.addRow("Remote check interval:", self._check_interval)

        self._debounce = QSpinBox()
        self._debounce.setRange(1, 60)
        self._debounce.setValue(self._cfg["debounce_seconds"])
        self._debounce.setSuffix(" s")
        fl2.addRow("Upload debounce:", self._debounce)

        lo.addWidget(grp_auto)

        # ── Startup ──
        grp_start = QGroupBox("Startup")
        fl3 = QFormLayout(grp_start)

        self._minimized = QCheckBox("Start minimised to system tray")
        self._minimized.setChecked(self._cfg["start_minimized"])
        fl3.addRow(self._minimized)

        self._autostart = QCheckBox("Launch automatically at login")
        self._autostart.setChecked(self._cfg["autostart"])
        fl3.addRow(self._autostart)

        lo.addWidget(grp_start)

        btn_save = QPushButton("Save Settings")
        btn_save.setFixedHeight(34)
        btn_save.clicked.connect(self._save)
        lo.addWidget(btn_save)
        lo.addStretch()

    def _pick_dir(self, w):
        d = QFileDialog.getExistingDirectory(self, "Select directory", w.text())
        if d:
            w.setText(d)

    def _pick_file(self, w):
        f, _ = QFileDialog.getOpenFileName(
            self, "Select script", os.path.dirname(w.text()))
        if f:
            w.setText(f)

    def _save(self):
        self._cfg["local_dir"]          = self._local.text()
        self._cfg["up_script"]          = self._up.text()
        self._cfg["down_script"]        = self._down.text()
        self._cfg["remote_path"]        = self._remote.text()
        self._cfg["auto_sync_up"]       = self._auto_up.isChecked()
        self._cfg["auto_sync_down"]     = self._auto_down.isChecked()
        self._cfg["check_interval"]     = self._check_interval.value()
        self._cfg["debounce_seconds"]   = self._debounce.value()
        self._cfg["start_minimized"]    = self._minimized.isChecked()
        self._cfg["autostart"]          = self._autostart.isChecked()
        self._cfg.save()
        self.changed.emit()
        QMessageBox.information(self, APP_NAME, "Settings saved.")


# ── Main window ───────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):
    def __init__(self, config: Config):
        super().__init__()
        self._cfg             = config
        self._sync_thread     = None
        self._watcher         = None
        self._remote_checker  = None
        self._syncing         = False
        self._paused          = False
        self._last_up         = None
        self._last_down       = None
        # Pending-sync flags: set when a sync is requested while one is running
        self._pending_up      = False
        self._pending_download = False

        # Debounce timer: fires upload after local file-change quiet period
        self._debounce = QTimer(singleShot=True)
        self._debounce.timeout.connect(self._trigger_up)

        self._build_ui()
        self._build_tray()
        self._apply_settings()

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(make_icon("idle", 32))
        self.setMinimumSize(700, 520)
        self.resize(760, 560)

        root = QWidget()
        self.setCentralWidget(root)
        vlo = QVBoxLayout(root)
        vlo.setContentsMargins(8, 8, 8, 4)
        vlo.setSpacing(6)

        # ── Action bar ──
        bar = QHBoxLayout()

        self._btn_up = QPushButton("  ↑  Sync Up")
        self._btn_up.setFixedHeight(34)
        self._btn_up.setToolTip("Upload local changes to Cubbit now")
        self._btn_up.clicked.connect(lambda: self._run_sync("up"))

        self._btn_down = QPushButton("  ↓  Sync Down")
        self._btn_down.setFixedHeight(34)
        self._btn_down.setToolTip("Download new files from Cubbit now")
        self._btn_down.clicked.connect(lambda: self._run_sync("down"))

        self._btn_pause = QPushButton("⏸  Pause Auto-Sync")
        self._btn_pause.setCheckable(True)
        self._btn_pause.setFixedHeight(34)
        self._btn_pause.clicked.connect(self._toggle_pause)

        self._btn_cancel = QPushButton("✕  Cancel")
        self._btn_cancel.setFixedHeight(34)
        self._btn_cancel.setEnabled(False)
        self._btn_cancel.clicked.connect(self._cancel_sync)

        bar.addWidget(self._btn_up)
        bar.addWidget(self._btn_down)
        bar.addStretch()
        bar.addWidget(self._btn_pause)
        bar.addWidget(self._btn_cancel)
        vlo.addLayout(bar)

        # ── Tabs: Status / Log / Settings / Changes ──
        self._tabs = QTabWidget()
        vlo.addWidget(self._tabs)

        self._tabs.addTab(self._build_status_tab(), "Status")

        self._log = LogPanel(self._cfg.get("max_log_lines", 500))
        self._tabs.addTab(self._log, "Log")

        self._settings_tab = SettingsTab(self._cfg)
        self._settings_tab.changed.connect(self._apply_settings)
        self._tabs.addTab(self._settings_tab, "Settings")

        self._changes_panel = ChangesPanel(self._cfg.get("max_change_entries", 200))
        self._tabs.addTab(self._changes_panel, "Changes")

        # ── Bottom status bar ──
        self._statusbar = StatusBar()
        vlo.addWidget(self._statusbar)

    def _build_status_tab(self) -> QWidget:
        w = QWidget()
        lo = QVBoxLayout(w)

        grp = QGroupBox("Current Status")
        fl = QFormLayout(grp)

        self._lbl_state = QLabel("Idle")
        self._lbl_state.setStyleSheet("font-weight:bold; color:#4a90d9;")
        fl.addRow("State:", self._lbl_state)

        self._lbl_dir = QLabel()
        fl.addRow("Local directory:", self._lbl_dir)

        self._lbl_last_up = QLabel("Never")
        fl.addRow("Last upload:", self._lbl_last_up)

        self._lbl_last_dn = QLabel("Never")
        fl.addRow("Last download:", self._lbl_last_dn)

        self._lbl_watcher = QLabel("Inactive")
        fl.addRow("Local watcher:", self._lbl_watcher)

        self._lbl_next_dn = QLabel("N/A")
        fl.addRow("Remote check:", self._lbl_next_dn)

        lo.addWidget(grp)
        lo.addStretch()
        return w

    # ── System tray ───────────────────────────────────────────────────────────

    def _build_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return

        self._tray = QSystemTrayIcon(make_icon("idle"), self)
        self._tray.setToolTip(APP_NAME)
        self._tray.activated.connect(
            lambda r: self._show() if r == QSystemTrayIcon.DoubleClick else None)

        menu = QMenu()
        self._tray_lbl = menu.addAction("● Idle")
        self._tray_lbl.setEnabled(False)
        menu.addSeparator()

        menu.addAction("Show window",           self._show)
        menu.addSeparator()
        menu.addAction("↑ Sync Up now",         lambda: self._run_sync("up"))
        menu.addAction("↓ Sync Down now",       lambda: self._run_sync("down"))
        menu.addSeparator()
        menu.addAction("📋 Last Changes",       self._show_changes)
        menu.addSeparator()

        self._tray_pause = menu.addAction("⏸  Pause auto-sync")
        self._tray_pause.setCheckable(True)
        self._tray_pause.triggered.connect(self._toggle_pause_from_tray)
        menu.addSeparator()
        menu.addAction("Quit", self._quit)

        self._tray.setContextMenu(menu)
        self._tray.show()

    def _show(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def _show_changes(self):
        """Open main window and switch to the Changes tab."""
        self._show()
        self._tabs.setCurrentIndex(3)

    # ── Settings application ──────────────────────────────────────────────────

    def _apply_settings(self):
        self._lbl_dir.setText(self._cfg["local_dir"])
        self._restart_watcher()
        self._restart_remote_checker()
        self._manage_autostart(self._cfg["autostart"])

    def _restart_watcher(self):
        if self._watcher and self._watcher.isRunning():
            self._watcher.stop()
            self._watcher.wait(2000)
            self._watcher = None

        if self._cfg["auto_sync_up"] and not self._paused:
            d = self._cfg["local_dir"]
            if os.path.isdir(d):
                self._watcher = FileWatcher(d)
                self._watcher.changed.connect(self._on_file_changed)
                self._watcher.error.connect(self._on_watcher_error)
                self._watcher.start()
                self._lbl_watcher.setText(f"Watching  {d}")
                self._lbl_watcher.setStyleSheet("color:#27ae60;")
            else:
                self._lbl_watcher.setText(f"Directory not found: {d}")
                self._lbl_watcher.setStyleSheet("color:#e74c3c;")
        else:
            txt = "Paused" if self._paused else "Disabled"
            self._lbl_watcher.setText(txt)
            self._lbl_watcher.setStyleSheet("color:#95a5a6;")

    def _restart_remote_checker(self):
        """Start the RemoteChecker thread that polls for remote-side changes."""
        if self._remote_checker and self._remote_checker.isRunning():
            self._remote_checker.stop()
            self._remote_checker.wait(3000)
            self._remote_checker = None

        if self._cfg["auto_sync_down"] and not self._paused:
            remote   = self._cfg.get("remote_path", "cubbit:my-bucket/")
            interval = self._cfg.get("check_interval", 300)
            self._remote_checker = RemoteChecker(remote, interval)
            self._remote_checker.remote_changed.connect(self._on_remote_changed)
            self._remote_checker.error.connect(
                lambda e: self._log.append(f"[WARN] {e}"))
            self._remote_checker.start()
            secs = interval
            self._lbl_next_dn.setText(
                f"Polling every {secs}s" if secs < 60
                else f"Polling every {secs // 60}m — downloads only on change")
        else:
            self._lbl_next_dn.setText("Paused" if self._paused else "Disabled")

    def _manage_autostart(self, enable: bool):
        AUTOSTART.parent.mkdir(parents=True, exist_ok=True)
        if enable:
            AUTOSTART.write_text(
                f"[Desktop Entry]\nType=Application\nName={APP_NAME}\n"
                f"Exec=/usr/bin/cubbit-sync\nIcon=cubbit-sync\n"
                f"X-GNOME-Autostart-enabled=true\n"
                f"Comment=Cubbit automatic file sync\n"
            )
        else:
            if AUTOSTART.exists():
                AUTOSTART.unlink()

    # ── Local file change handling ────────────────────────────────────────────

    def _on_file_changed(self, path: str):
        """Called by FileWatcher for every inotify event."""
        if self._paused:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        self._log.append(f"[{ts}] local change: {path}")
        self._changes_panel.add_local_change(path, ts)
        # Restart debounce — fires _trigger_up after the quiet period
        self._debounce.start(self._cfg["debounce_seconds"] * 1000)

    def _on_watcher_error(self, err: str):
        self._log.append(f"[WARN] {err}")
        self._lbl_watcher.setText(err)
        self._lbl_watcher.setStyleSheet("color:#e74c3c;")

    # ── Remote change handling ────────────────────────────────────────────────

    def _on_remote_changed(self, changes: list):
        """Called by RemoteChecker when the remote snapshot has changed."""
        if self._paused:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        n  = len(changes)
        self._log.append(
            f"[{ts}] Remote: {n} change(s) detected — queueing download")
        for ch in changes:
            self._log.append(f"  {ch['type']:8s}  {ch['path']}")
            self._changes_panel.add_remote_change(ch["path"], ch["type"], ts)
        self._set_status("idle",
            f"Remote changes: {n} file(s) — downloading…")
        self._trigger_download()

    # ── Sync triggers ─────────────────────────────────────────────────────────

    def _trigger_up(self):
        """Fire after debounce, or immediately on manual request."""
        if self._syncing:
            self._pending_up = True     # will run when current sync finishes
            return
        self._run_sync("up")

    def _trigger_download(self):
        """Fire when remote changes are detected, or on manual request."""
        if self._paused:
            return
        if self._syncing:
            self._pending_download = True   # will run when current sync finishes
            return
        self._run_sync("down")

    # ── Sync execution ────────────────────────────────────────────────────────

    def _run_sync(self, direction: str):
        if self._syncing:
            self._log.append(f"[INFO] Already syncing — {direction} queued.")
            return

        script = (self._cfg["up_script"] if direction == "up"
                  else self._cfg["down_script"])

        self._syncing = True
        self._btn_up.setEnabled(False)
        self._btn_down.setEnabled(False)
        self._btn_cancel.setEnabled(True)

        icon = "syncing_up" if direction == "up" else "syncing_down"
        self._set_status(icon, f"Syncing {direction}…")

        self._sync_thread = SyncThread(script, direction)
        self._sync_thread.output.connect(self._log.append)
        self._sync_thread.finished.connect(self._on_sync_done)
        self._sync_thread.start()
        self._tabs.setCurrentIndex(1)   # show Log tab

    def _on_sync_done(self, ok: bool, msg: str):
        self._syncing = False
        self._btn_up.setEnabled(True)
        self._btn_down.setEnabled(True)
        self._btn_cancel.setEnabled(False)

        ts   = datetime.now().strftime("%H:%M:%S")
        dirn = self._sync_thread.direction if self._sync_thread else "?"

        mark = "✓" if ok else "✗"
        self._log.append(f"[{ts}] {mark} {msg}")
        self._changes_panel.add_sync_event(msg, ts)

        if ok:
            self._set_status("idle", "Idle — watching for changes")
            if dirn == "up":
                self._lbl_last_up.setText(ts)
                # Refresh remote checker baseline so our newly uploaded files
                # are not mistaken for incoming remote changes on the next poll.
                if self._remote_checker:
                    self._remote_checker.request_refresh()
            else:
                self._lbl_last_dn.setText(ts)
        else:
            self._set_status("error", "Error — see Log tab")

        if hasattr(self, "_tray"):
            self._tray.showMessage(
                APP_NAME, msg,
                QSystemTrayIcon.Information if ok else QSystemTrayIcon.Warning,
                3000,
            )

        # ── Drain queue ──
        # Download takes priority: if both flags are set we handle download
        # first; the upload flag stays set and will fire on the next completion.
        if self._pending_download and not self._paused:
            self._pending_download = False
            QTimer.singleShot(500, self._trigger_download)
        elif self._pending_up and not self._paused:
            self._pending_up = False
            QTimer.singleShot(500, self._trigger_up)

    def _cancel_sync(self):
        if self._sync_thread and self._sync_thread.isRunning():
            self._sync_thread.cancel()

    # ── Pause ─────────────────────────────────────────────────────────────────

    def _toggle_pause(self):
        self._paused = self._btn_pause.isChecked()
        self._apply_pause_state()

    def _toggle_pause_from_tray(self, checked: bool):
        self._paused = checked
        self._btn_pause.setChecked(checked)
        self._apply_pause_state()

    def _apply_pause_state(self):
        if self._paused:
            self._btn_pause.setText("▶  Resume Auto-Sync")
            self._set_status("paused", "Auto-sync paused")
            # Stop local watcher
            if self._watcher and self._watcher.isRunning():
                self._watcher.stop()
                self._lbl_watcher.setText("Paused")
                self._lbl_watcher.setStyleSheet("color:#95a5a6;")
            # Stop remote checker
            if self._remote_checker and self._remote_checker.isRunning():
                self._remote_checker.stop()
            self._lbl_next_dn.setText("Paused")
        else:
            self._btn_pause.setText("⏸  Pause Auto-Sync")
            self._set_status("idle", "Idle — watching for changes")
            self._apply_settings()

        if hasattr(self, "_tray_pause"):
            self._tray_pause.setChecked(self._paused)

    # ── Status helpers ────────────────────────────────────────────────────────

    def _set_status(self, status: str, message: str):
        color = STATUS_COLORS.get(status, STATUS_COLORS["idle"])
        self._lbl_state.setText(message)
        self._lbl_state.setStyleSheet(f"font-weight:bold; color:{color};")
        self._statusbar.set_status(status, message)
        if hasattr(self, "_tray"):
            self._tray.setIcon(make_icon(status))
        if hasattr(self, "_tray_lbl"):
            self._tray_lbl.setText(f"● {message}")

    # ── Window close → minimise to tray ──────────────────────────────────────

    def closeEvent(self, event):
        if hasattr(self, "_tray") and self._tray.isVisible():
            self.hide()
            event.ignore()
        else:
            self._quit()

    def _quit(self):
        if self._watcher and self._watcher.isRunning():
            self._watcher.stop()
        if self._remote_checker and self._remote_checker.isRunning():
            self._remote_checker.stop()
            self._remote_checker.wait(2000)
        if self._sync_thread and self._sync_thread.isRunning():
            self._sync_thread.cancel()
        QApplication.quit()


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setQuitOnLastWindowClosed(False)

    cfg    = Config()
    window = MainWindow(cfg)

    if not cfg["start_minimized"]:
        window.show()

    sys.exit(app.exec_())


if __name__ == "__main__":
    main()

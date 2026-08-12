"""Configuration handling, including migration from the v1 script-based layout."""

from __future__ import annotations

import json
import os
import socket
import uuid
from pathlib import Path

CONFIG_DIR = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "cubbit-sync"
DATA_DIR = Path(
    os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")
) / "cubbit-sync"

CONFIG_FILE = CONFIG_DIR / "config.json"
FILTERS_FILE = CONFIG_DIR / "filters.txt"
STATE_DB = DATA_DIR / "state.db"
AUTOSTART_FILE = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "autostart" / "cubbit-sync.desktop"

# Directory prefix on the remote where deleted objects are parked.
TRASH_PREFIX = ".cubbit-trash"

CONFLICT_NEWER_WINS = "newer_wins"
CONFLICT_KEEP_BOTH = "keep_both"
CONFLICT_REMOTE_WINS = "remote_wins"
CONFLICT_LOCAL_WINS = "local_wins"

DELETE_TRASH = "trash"
DELETE_HARD = "hard"
DELETE_NEVER = "never"

DEFAULTS = {
    # ── What to sync ──────────────────────────────────────────────────────
    # Placeholders: both are set from the Settings tab on first run, and the
    # remote must name a remote that exists in rclone.conf.
    "local_dir": str(Path.home() / "Cubbit"),
    "remote_path": "cubbit:my-bucket",

    # ── Policy ────────────────────────────────────────────────────────────
    "delete_policy": DELETE_TRASH,          # trash | hard | never
    "trash_retention_days": 30,
    "conflict_policy": CONFLICT_NEWER_WINS,  # see CONFLICT_* above
    "remove_empty_dirs": True,

    # ── Automation ────────────────────────────────────────────────────────
    "auto_sync": True,
    "watch_local": True,
    "poll_remote": True,
    "check_interval": 300,                  # seconds between remote polls
    "debounce_seconds": 10,                 # quiet period after a local change

    # ── Safety ────────────────────────────────────────────────────────────
    "require_approval_first_run": True,
    "max_delete_files": 500,                # absolute cap per cycle
    "max_delete_percent": 25,               # or this share of the baseline
    "abort_if_local_missing": True,

    # ── Comparison ────────────────────────────────────────────────────────
    # S3 stores mtime as object metadata with sub-second precision, but
    # filesystems and clock skew across machines make exact equality unsafe.
    "modify_window": 2.0,                   # seconds
    "detect_renames": True,
    "use_hashes": True,                     # compare/track MD5 when available
    # S3 keeps rclone's real mtime in object metadata, which a LIST does not
    # return — reading it costs one HEAD per object (>10 min for 30k objects
    # on Cubbit). The server's LastModified comes free with the listing and
    # changes on every upload, which is all change detection needs. Turning
    # this off is accurate but very slow on large buckets.
    "use_server_modtime": True,
    # v1's scripts ran with --copy-links, so symlinked content is already on
    # the remote as regular objects. Keep following them by default: switching
    # this off would make that content look locally deleted.
    "follow_symlinks": True,

    # ── rclone tuning ─────────────────────────────────────────────────────
    "rclone_binary": "rclone",
    "rclone_config": "",                    # empty → rclone's own default
    "transfers": 16,
    "checkers": 8,
    "bwlimit": "",                          # e.g. "50M"; empty = unlimited
    "extra_flags": "",                      # free-form, whitespace separated

    # ── UI ────────────────────────────────────────────────────────────────
    "start_minimized": True,
    "autostart": False,
    "notifications": True,
    "max_log_lines": 2000,
    "max_change_entries": 1000,
}

# v1 keys that no longer drive anything. They are preserved in the file so a
# downgrade does not lose them, but the app ignores them.
LEGACY_KEYS = ("up_script", "down_script", "auto_sync_up", "auto_sync_down")


class Config:
    """Dict-like wrapper over config.json with defaults and v1 migration."""

    def __init__(self, path: Path = CONFIG_FILE):
        self.path = path
        self.data = dict(DEFAULTS)
        self.migrated_from_v1 = False
        self._load()

    # ── persistence ───────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text())
        except Exception:
            return
        if not isinstance(raw, dict):
            return

        # A v1 config has the script keys and no delete_policy.
        if "up_script" in raw and "delete_policy" not in raw:
            self.migrated_from_v1 = True
            raw = self._migrate_v1(raw)

        for key, value in raw.items():
            if key in DEFAULTS:
                # Keep the declared type; a hand-edited file should not crash us.
                want = type(DEFAULTS[key])
                if want is float and isinstance(value, int):
                    value = float(value)
                if isinstance(value, want):
                    self.data[key] = value
            elif key in LEGACY_KEYS:
                self.data[key] = value

    @staticmethod
    def _migrate_v1(raw: dict) -> dict:
        """Carry over the settings a v1 config actually had."""
        out = dict(raw)
        remote = str(raw.get("remote_path", "")).strip()
        if remote:
            out["remote_path"] = remote.rstrip("/")
        # v1 had separate up/down toggles; v2 has a single bidirectional switch.
        out["auto_sync"] = bool(raw.get("auto_sync_up", True)) or bool(
            raw.get("auto_sync_down", True)
        )
        out["watch_local"] = bool(raw.get("auto_sync_up", True))
        out["poll_remote"] = bool(raw.get("auto_sync_down", True))
        return out

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True) + "\n")
        tmp.replace(self.path)

    # ── mapping protocol ──────────────────────────────────────────────────

    def __getitem__(self, key):
        return self.data[key]

    def __setitem__(self, key, value):
        self.data[key] = value

    def __contains__(self, key):
        return key in self.data

    def get(self, key, default=None):
        return self.data.get(key, default)

    def update(self, other: dict) -> None:
        self.data.update(other)

    # ── derived values ────────────────────────────────────────────────────

    @property
    def local_dir(self) -> Path:
        return Path(os.path.expanduser(self.data["local_dir"]))

    @property
    def remote(self) -> str:
        """Remote path without a trailing slash, e.g. ``cubbit:my-bucket``."""
        return str(self.data["remote_path"]).rstrip("/")

    @property
    def trash_root(self) -> str:
        return f"{self.remote}/{TRASH_PREFIX}"

    def extra_flag_list(self) -> list[str]:
        return str(self.data.get("extra_flags", "")).split()


def machine_id() -> str:
    """Stable, human-recognisable identifier used in conflict filenames."""
    id_file = DATA_DIR / "machine-id"
    if id_file.exists():
        try:
            value = id_file.read_text().strip()
            if value:
                return value
        except Exception:
            pass

    host = socket.gethostname().split(".")[0] or "machine"
    host = "".join(c for c in host if c.isalnum() or c in "-_") or "machine"
    value = f"{host}-{uuid.uuid4().hex[:4]}"
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        id_file.write_text(value + "\n")
    except Exception:
        pass
    return value

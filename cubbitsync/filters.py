"""Gitignore-style ignore patterns shared by the scanner, the watcher and rclone.

Pattern syntax (a practical subset of .gitignore):

    node_modules/     a directory and everything under it
    *.tmp             any file with that extension, at any depth
    build/*.o         path-relative pattern (contains a slash)
    /secret.txt       anchored at the sync root
    !keep/important   negation — re-includes something an earlier line excluded
    # comment         ignored, as are blank lines

`*` never crosses a directory separator; `**` does.
"""

from __future__ import annotations

import re
from pathlib import Path

from .config import TRASH_PREFIX

DEFAULT_PATTERNS = [
    "# CubbitSync ignore patterns — one per line, gitignore-style syntax.",
    "# Lines starting with ! re-include a path an earlier pattern excluded.",
    "",
    "# Never sync the remote trash back down",
    f"{TRASH_PREFIX}/",
    "",
    "# Version control and dependency trees",
    ".git/",
    ".hg/",
    ".svn/",
    "node_modules/",
    "bower_components/",
    "vendor/bundle/",
    "",
    "# Language and build caches",
    "__pycache__/",
    "*.pyc",
    "*.pyo",
    ".venv/",
    "venv/",
    ".tox/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".ruff_cache/",
    "target/debug/",
    "target/release/",
    "build/",
    "dist/",
    "*.o",
    "*.class",
    "",
    "# Editor scratch files",
    "*.swp",
    "*.swo",
    "*~",
    ".#*",
    "",
    "# Partial downloads and temp files",
    "*.tmp",
    "*.temp",
    "*.part",
    "*.partial",
    "*.crdownload",
    "*.download",
    "",
    "# OS and desktop cruft",
    ".DS_Store",
    "._*",
    "Thumbs.db",
    "desktop.ini",
    ".Trash-*/",
    ".directory",
    ".gvfs/",
    "lost+found/",
    "",
    "# Application caches",
    ".cache/",
    "*.sqlite-journal",
    "*.sqlite-wal",
]


def _glob_to_regex(glob: str) -> str:
    """Translate one glob to a regex fragment. `*` stops at `/`, `**` does not."""
    out = []
    i = 0
    n = len(glob)
    while i < n:
        ch = glob[i]
        if ch == "*":
            if i + 1 < n and glob[i + 1] == "*":
                while i < n and glob[i] == "*":
                    i += 1
                if i < n and glob[i] == "/":
                    out.append("(?:.*/)?")   # `**/` also matches zero directories
                    i += 1
                else:
                    out.append(".*")
                continue
            out.append("[^/]*")
            i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            close = glob.find("]", i + 1)
            if close == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                body = glob[i + 1:close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = close + 1
        else:
            out.append(re.escape(ch))
            i += 1
    return "".join(out)


class Rule:
    """One ignore line, compiled into a self-match and a below-match regex."""

    __slots__ = ("raw", "negated", "dir_only", "body", "re_self", "re_under")

    def __init__(self, raw: str):
        self.raw = raw
        pattern = raw

        self.negated = pattern.startswith("!")
        if self.negated:
            pattern = pattern[1:]

        self.dir_only = pattern.endswith("/")
        pattern = pattern.rstrip("/")

        anchored = pattern.startswith("/")
        pattern = pattern.lstrip("/")
        # An interior slash makes the pattern path-relative even without a
        # leading slash — the same rule git applies.
        if not anchored and "/" in pattern:
            anchored = True

        glob = _glob_to_regex(pattern)
        self.body = glob if anchored else f"(?:.*/)?{glob}"
        self.re_self = re.compile(f"^{self.body}$")
        self.re_under = re.compile(f"^{self.body}/")

    def matches(self, relpath: str, is_dir: bool) -> bool:
        if self.re_under.match(relpath):
            return True
        if self.dir_only and not is_dir:
            return False
        return bool(self.re_self.match(relpath))


class Filters:
    """Compiled ignore rules with a fast path when no negations are present."""

    def __init__(self, lines: list[str] | None = None):
        self.lines = list(lines) if lines is not None else list(DEFAULT_PATTERNS)
        self.rules: list[Rule] = []
        self.errors: list[str] = []
        self.has_negation = False
        self._compile()

    # ── construction ──────────────────────────────────────────────────────

    def _compile(self) -> None:
        self.rules = []
        self.errors = []
        for lineno, line in enumerate(self.lines, 1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            try:
                self.rules.append(Rule(text))
            except re.error as exc:
                self.errors.append(f"line {lineno}: {text!r} — {exc}")

        self.has_negation = any(r.negated for r in self.rules)

        if self.has_negation:
            # Ordered evaluation is required; no combined regex.
            self._file_re = self._dir_re = None
            return

        # Fast path: one regex for "is this file ignored", one for directories.
        file_parts, dir_parts = [], []
        for rule in self.rules:
            dir_parts.append(f"(?:{rule.body})(?:/.*)?")
            if rule.dir_only:
                file_parts.append(f"(?:{rule.body})/.*")
            else:
                file_parts.append(f"(?:{rule.body})(?:/.*)?")
        self._file_re = re.compile("^(?:" + "|".join(file_parts) + ")$") if file_parts else None
        self._dir_re = re.compile("^(?:" + "|".join(dir_parts) + ")$") if dir_parts else None

    def set_lines(self, lines: list[str]) -> None:
        """Replace the pattern set in place, so holders keep their reference."""
        self.lines = list(lines)
        self._compile()

    @classmethod
    def load(cls, path: Path) -> "Filters":
        if path.exists():
            try:
                return cls(path.read_text().splitlines())
            except Exception:
                pass
        return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(self.text())
        tmp.replace(path)

    def text(self) -> str:
        return "\n".join(self.lines).rstrip("\n") + "\n"

    # ── matching ──────────────────────────────────────────────────────────

    def is_ignored(self, relpath: str, is_dir: bool = False) -> bool:
        """True when `relpath` (POSIX-style, relative to the sync root) is excluded."""
        if not self.rules:
            return False

        if not self.has_negation:
            pattern = self._dir_re if is_dir else self._file_re
            return bool(pattern is not None and pattern.match(relpath))

        ignored = False
        for rule in self.rules:
            if rule.matches(relpath, is_dir):
                ignored = not rule.negated
        return ignored

    def ignores_dir(self, relpath: str) -> bool:
        """True when the scanner may prune this directory instead of descending."""
        if self.has_negation:
            # A later `!` rule could re-include something deeper, so never prune.
            return False
        return self.is_ignored(relpath, is_dir=True)

    # ── export for external tools ─────────────────────────────────────────

    def rclone_args(self) -> list[str]:
        """Translate to `--filter` arguments for rclone's own matcher."""
        args: list[str] = []
        for rule in self.rules:
            body = rule.raw[1:] if rule.negated else rule.raw
            sign = "+" if rule.negated else "-"
            if body.endswith("/"):
                body += "**"
            args += ["--filter", f"{sign} {body}"]
        return args

    def inotify_exclude(self, root: Path) -> str | None:
        """A POSIX ERE for `inotifywait --exclude`, or None if nothing to exclude."""
        prefix = re.escape(str(root).rstrip("/")) + "/"
        parts = [
            f"(?:{prefix}{rule.body})"
            for rule in self.rules
            if not rule.negated
        ]
        return "|".join(parts) if parts else None

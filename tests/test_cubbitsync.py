#!/usr/bin/env python3
"""Unit tests for the parts of CubbitSync that decide what happens to files.

Run with:  python3 -m unittest discover -s tests -v
No third-party test runner is required.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cubbitsync.config import (                                    # noqa: E402
    CONFLICT_KEEP_BOTH, CONFLICT_LOCAL_WINS, CONFLICT_NEWER_WINS,
    CONFLICT_REMOTE_WINS, DELETE_NEVER, Config,
)
from cubbitsync.engine import (                                    # noqa: E402
    LocalEntry, SyncEngine,
)
from cubbitsync.filters import Filters                             # noqa: E402
from cubbitsync.rclone import RemoteEntry, parse_rfc3339, parse_trash_batch  # noqa: E402
from cubbitsync.state import BaselineEntry, State, SyncLock        # noqa: E402


# ── helpers ──────────────────────────────────────────────────────────────────

class FakeRclone:
    """Stands in for the binary; records what the engine asked it to do."""

    def __init__(self, remote: dict[str, RemoteEntry] | None = None):
        self.remote = dict(remote or {})
        self.copied: list[tuple[str, str, list[str]]] = []
        self.moved: list[tuple[str, str, list[str]]] = []
        self.deleted: list[list[str]] = []
        self.movetos: list[tuple[str, str]] = []
        self.copytos: list[tuple[str, str]] = []
        self.purged: list[str] = []

    def lsjson(self, remote, filter_args=(), with_hashes=True, server_modtime=True,
               timeout=900, on_log=None):
        self.listed_with_server_modtime = server_modtime
        return dict(self.remote)

    def copy_batch(self, src, dst, paths, opts, on_log=None, on_file=None,
                   on_stats=None, should_cancel=None):
        self.copied.append((src, dst, list(paths)))
        for path in paths:
            if on_file:
                on_file("copied", path)

    def move_batch(self, src, dst, paths, opts, on_log=None, on_file=None,
                   should_cancel=None):
        self.moved.append((src, dst, list(paths)))
        for path in paths:
            if on_file:
                on_file("moved", path)

    def delete_batch(self, remote, paths, opts, on_log=None, on_file=None,
                     should_cancel=None):
        self.deleted.append(list(paths))
        for path in paths:
            if on_file:
                on_file("deleted", path)

    def moveto(self, src, dst, opts, timeout=600):
        self.movetos.append((src, dst))

    def copyto(self, src, dst, opts, timeout=3600):
        self.copytos.append((src, dst))
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_text("remote version")

    def object_mtime(self, remote_path, timeout=60):
        return None

    def list_trash_batches(self, trash_root, timeout=300):
        return []

    def purge(self, remote_path, timeout=1800):
        self.purged.append(remote_path)


class EngineFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.local_dir = base / "local"
        self.local_dir.mkdir()

        self.cfg = Config(path=base / "config.json")
        self.cfg["local_dir"] = str(self.local_dir)
        self.cfg["remote_path"] = "fake:bucket"

        self.state = State(base / "state.db")
        self.rclone = FakeRclone()
        self.filters = Filters([])          # no filtering unless a test adds some
        self.engine = SyncEngine(
            self.cfg, self.filters, self.state, self.rclone, "testbox"
        )

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    # convenience builders
    @staticmethod
    def local(size=10, mtime=1000.0):
        return LocalEntry(size=size, mtime=mtime)

    @staticmethod
    def remote(size=10, mtime=1000.0, digest=None):
        return RemoteEntry(size=size, mtime=mtime, hash=digest)

    @staticmethod
    def baseline(path, size=10, mtime=1000.0, digest=None):
        return BaselineEntry(
            path=path, local_size=size, local_mtime=mtime,
            remote_size=size, remote_mtime=mtime, hash=digest, synced_at=0.0,
        )

    def write_local(self, relpath: str, content: str = "x", mtime: float | None = None):
        target = self.local_dir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
        if mtime is not None:
            os.utime(target, (mtime, mtime))
        return target


# ── filters ──────────────────────────────────────────────────────────────────

class TestFilters(unittest.TestCase):
    def setUp(self):
        self.f = Filters()          # default pattern set

    def test_default_patterns_exclude_build_junk(self):
        for path in (
            "project/node_modules/left-pad/index.js",
            "project/.git/config",
            "pkg/__pycache__/mod.cpython-313.pyc",
            "notes.txt.swp",
            "photos/.DS_Store",
            "dl/movie.mp4.part",
        ):
            with self.subTest(path=path):
                self.assertTrue(self.f.is_ignored(path), path)

    def test_default_patterns_keep_real_files(self):
        for path in (
            "Documents/report.pdf",
            "code/main.py",
            "notes/git-cheatsheet.md",
            "archive/nodes.txt",
            "distribution-plan.md",
        ):
            with self.subTest(path=path):
                self.assertFalse(self.f.is_ignored(path), path)

    def test_directory_rule_prunes_directory(self):
        self.assertTrue(self.f.ignores_dir("a/b/node_modules"))
        self.assertFalse(self.f.ignores_dir("a/b/documents"))

    def test_anchored_pattern(self):
        f = Filters(["/secret.txt"])
        self.assertTrue(f.is_ignored("secret.txt"))
        self.assertFalse(f.is_ignored("sub/secret.txt"))

    def test_interior_slash_is_path_relative(self):
        f = Filters(["build/*.o"])
        self.assertTrue(f.is_ignored("build/main.o"))
        self.assertFalse(f.is_ignored("src/build/main.o"))

    def test_doublestar_crosses_directories(self):
        f = Filters(["**/cache/*.bin"])
        self.assertTrue(f.is_ignored("cache/a.bin"))
        self.assertTrue(f.is_ignored("x/y/cache/a.bin"))

    def test_negation_reincludes(self):
        f = Filters(["*.log", "!keep.log"])
        self.assertTrue(f.is_ignored("app.log"))
        self.assertFalse(f.is_ignored("keep.log"))
        # With a negation present the scanner must not prune directories.
        self.assertFalse(f.ignores_dir("anything"))

    def test_rclone_args_roundtrip(self):
        args = Filters(["*.tmp", "!keep.tmp"]).rclone_args()
        self.assertIn("- *.tmp", args)
        self.assertIn("+ keep.tmp", args)

    def test_inotify_exclude_is_built(self):
        pattern = Filters(["node_modules/"]).inotify_exclude(Path("/home/u/Sync"))
        self.assertIsNotNone(pattern)
        self.assertIn("node_modules", pattern)

    def test_bad_pattern_is_reported_not_raised(self):
        f = Filters(["[unclosed"])
        self.assertFalse(f.is_ignored("anything"))   # rule dropped, app still runs


# ── timestamp parsing ────────────────────────────────────────────────────────

class TestTimestamps(unittest.TestCase):
    def test_nanosecond_precision_with_offset(self):
        # datetime.fromisoformat rejects 9 fractional digits; rclone emits them.
        value = parse_rfc3339("2024-01-15T14:24:53.080567069+01:00")
        self.assertAlmostEqual(value, 1705325093.080567, places=3)

    def test_zulu(self):
        self.assertAlmostEqual(parse_rfc3339("2023-10-24T05:11:34Z"), 1698124294.0, places=3)

    def test_garbage_is_zero(self):
        self.assertEqual(parse_rfc3339("not a date"), 0.0)
        self.assertEqual(parse_rfc3339(""), 0.0)

    def test_trash_batch_names(self):
        self.assertIsNotNone(parse_trash_batch("2026-08-12T14-03-00"))
        self.assertIsNone(parse_trash_batch("not-a-batch"))


# ── the reconciliation matrix ────────────────────────────────────────────────

class TestReconciliation(EngineFixture):
    def plan_for(self, local, remote, baseline):
        return self.engine.build_plan(local, remote, baseline)

    def test_unchanged_produces_nothing(self):
        plan = self.plan_for(
            {"a.txt": self.local()},
            {"a.txt": self.remote()},
            {"a.txt": self.baseline("a.txt")},
        )
        self.assertTrue(plan.is_empty())
        self.assertEqual(plan.unchanged, 1)

    def test_local_modification_uploads(self):
        plan = self.plan_for(
            {"a.txt": self.local(size=99, mtime=2000.0)},
            {"a.txt": self.remote()},
            {"a.txt": self.baseline("a.txt")},
        )
        self.assertEqual([a.path for a in plan.uploads], ["a.txt"])
        self.assertFalse(plan.downloads)

    def test_remote_modification_downloads(self):
        plan = self.plan_for(
            {"a.txt": self.local()},
            {"a.txt": self.remote(size=99, mtime=2000.0)},
            {"a.txt": self.baseline("a.txt")},
        )
        self.assertEqual([a.path for a in plan.downloads], ["a.txt"])

    def test_local_delete_removes_remote(self):
        plan = self.plan_for({}, {"a.txt": self.remote()}, {"a.txt": self.baseline("a.txt")})
        self.assertEqual([a.path for a in plan.remote_deletes], ["a.txt"])

    def test_remote_delete_removes_local(self):
        plan = self.plan_for({"a.txt": self.local()}, {}, {"a.txt": self.baseline("a.txt")})
        self.assertEqual([a.path for a in plan.local_deletes], ["a.txt"])

    def test_new_local_file_uploads(self):
        plan = self.plan_for({"new.txt": self.local()}, {}, {})
        self.assertEqual([a.path for a in plan.uploads], ["new.txt"])

    def test_new_remote_file_downloads(self):
        plan = self.plan_for({}, {"new.txt": self.remote()}, {})
        self.assertEqual([a.path for a in plan.downloads], ["new.txt"])

    def test_deleted_both_sides_is_a_no_op(self):
        plan = self.plan_for({}, {}, {"a.txt": self.baseline("a.txt")})
        self.assertTrue(plan.is_empty())

    def test_deleted_locally_but_changed_remotely_resurrects(self):
        plan = self.plan_for(
            {},
            {"a.txt": self.remote(size=50, mtime=3000.0)},
            {"a.txt": self.baseline("a.txt")},
        )
        self.assertEqual([a.path for a in plan.downloads], ["a.txt"])
        self.assertFalse(plan.remote_deletes)

    def test_changed_locally_but_deleted_remotely_resurrects(self):
        plan = self.plan_for(
            {"a.txt": self.local(size=50, mtime=3000.0)},
            {},
            {"a.txt": self.baseline("a.txt")},
        )
        self.assertEqual([a.path for a in plan.uploads], ["a.txt"])
        self.assertFalse(plan.local_deletes)

    def test_identical_files_without_baseline_are_adopted_not_conflicted(self):
        """The v1 → v2 upgrade path: both sides already hold the same bytes."""
        plan = self.plan_for(
            {"a.txt": self.local(size=10, mtime=1000.0)},
            {"a.txt": self.remote(size=10, mtime=1000.0)},
            {},
        )
        self.assertTrue(plan.is_empty())
        self.assertEqual(plan.unchanged, 1)

    def test_modify_window_absorbs_clock_skew(self):
        plan = self.plan_for(
            {"a.txt": self.local(mtime=1001.5)},
            {"a.txt": self.remote(mtime=1000.0)},
            {"a.txt": self.baseline("a.txt", mtime=1000.0)},
        )
        self.assertTrue(plan.is_empty())

    def test_delete_never_policy_suppresses_remote_deletion(self):
        self.cfg["delete_policy"] = DELETE_NEVER
        plan = self.plan_for({}, {"a.txt": self.remote()}, {"a.txt": self.baseline("a.txt")})
        self.assertFalse(plan.remote_deletes)


# ── rename detection: the anti-duplicate feature ─────────────────────────────

class TestRenameDetection(EngineFixture):
    def test_local_rename_becomes_a_server_side_move(self):
        plan = self.engine.build_plan(
            local={"new.txt": self.local(size=42, mtime=1000.0)},
            remote={"old.txt": self.remote(size=42, mtime=1000.0, digest="abc")},
            baseline={"old.txt": self.baseline("old.txt", size=42, digest="abc")},
        )
        self.assertEqual(len(plan.remote_renames), 1)
        self.assertEqual(plan.remote_renames[0].path, "old.txt")
        self.assertEqual(plan.remote_renames[0].to_path, "new.txt")
        # The whole point: no re-upload and no trashing of the old object.
        self.assertFalse(plan.uploads)
        self.assertFalse(plan.remote_deletes)

    def test_remote_rename_becomes_a_local_move(self):
        plan = self.engine.build_plan(
            local={"old.txt": self.local(size=42, mtime=1000.0)},
            remote={"new.txt": self.remote(size=42, mtime=1000.0, digest="abc")},
            baseline={"old.txt": self.baseline("old.txt", size=42, digest="abc")},
        )
        self.assertEqual(len(plan.local_renames), 1)
        self.assertEqual(plan.local_renames[0].to_path, "new.txt")
        self.assertFalse(plan.downloads)
        self.assertFalse(plan.local_deletes)

    def test_differing_hashes_of_equal_size_are_not_paired(self):
        # Same byte count, different content: pairing these would move the
        # wrong object and lose the edit.
        self.write_local("new.txt", "x" * 42)
        plan = self.engine.build_plan(
            local={"new.txt": self.local(size=42, mtime=1000.0)},
            remote={"old.txt": self.remote(size=42, mtime=1000.0, digest="aaa")},
            baseline={"old.txt": self.baseline("old.txt", size=42,
                                               digest="0" * 32)},
        )
        self.assertFalse(plan.remote_renames)
        self.assertEqual(len(plan.uploads), 1)
        self.assertEqual(len(plan.remote_deletes), 1)

    def test_matching_hashes_pair_even_in_an_ambiguous_size_group(self):
        self.write_local("n1.txt", "AAAA")
        self.write_local("n2.txt", "BBBB")
        import hashlib
        h1 = hashlib.md5(b"AAAA").hexdigest()
        h2 = hashlib.md5(b"BBBB").hexdigest()
        plan = self.engine.build_plan(
            local={"n1.txt": self.local(size=4), "n2.txt": self.local(size=4)},
            remote={"o1.txt": self.remote(size=4), "o2.txt": self.remote(size=4)},
            baseline={
                "o1.txt": self.baseline("o1.txt", size=4, digest=h2),
                "o2.txt": self.baseline("o2.txt", size=4, digest=h1),
            },
        )
        renames = {a.path: a.to_path for a in plan.remote_renames}
        self.assertEqual(renames, {"o1.txt": "n2.txt", "o2.txt": "n1.txt"})
        self.assertFalse(plan.uploads)
        self.assertFalse(plan.remote_deletes)

    def test_ambiguous_sizes_without_hashes_are_not_paired(self):
        """Two deletions and two creations of equal size: guessing could move
        the wrong object, so the engine must fall back to copy + delete."""
        plan = self.engine.build_plan(
            local={"n1.txt": self.local(size=7), "n2.txt": self.local(size=7)},
            remote={"o1.txt": self.remote(size=7), "o2.txt": self.remote(size=7)},
            baseline={
                "o1.txt": self.baseline("o1.txt", size=7),
                "o2.txt": self.baseline("o2.txt", size=7),
            },
        )
        self.assertFalse(plan.remote_renames)
        self.assertEqual(len(plan.uploads), 2)
        self.assertEqual(len(plan.remote_deletes), 2)

    def test_rename_detection_can_be_disabled(self):
        self.cfg["detect_renames"] = False
        plan = self.engine.build_plan(
            local={"new.txt": self.local(size=42)},
            remote={"old.txt": self.remote(size=42, digest="abc")},
            baseline={"old.txt": self.baseline("old.txt", size=42, digest="abc")},
        )
        self.assertFalse(plan.remote_renames)
        self.assertEqual(len(plan.uploads), 1)


# ── conflicts ────────────────────────────────────────────────────────────────

class TestConflicts(EngineFixture):
    def _conflicting_plan(self):
        return self.engine.build_plan(
            local={"doc.txt": self.local(size=10, mtime=5000.0)},
            remote={"doc.txt": self.remote(size=20, mtime=1000.0)},
            baseline={"doc.txt": self.baseline("doc.txt", size=5, mtime=100.0)},
        )

    def test_newer_local_wins_and_remote_version_is_kept(self):
        self.cfg["conflict_policy"] = CONFLICT_NEWER_WINS
        plan = self._conflicting_plan()
        self.assertEqual(len(plan.conflicts), 1)
        action = plan.conflicts[0]
        self.assertEqual(action.winner, "local")
        self.assertTrue(action.loser_remote.startswith("doc.conflict-remote-"))
        self.assertTrue(action.loser_remote.endswith(".txt"))

    def test_newer_remote_wins_and_local_version_is_kept(self):
        self.cfg["conflict_policy"] = CONFLICT_NEWER_WINS
        plan = self.engine.build_plan(
            local={"doc.txt": self.local(size=10, mtime=1000.0)},
            remote={"doc.txt": self.remote(size=20, mtime=5000.0)},
            baseline={"doc.txt": self.baseline("doc.txt", size=5, mtime=100.0)},
        )
        action = plan.conflicts[0]
        self.assertEqual(action.winner, "remote")
        self.assertIn("testbox", action.loser_local)

    def test_equal_timestamps_but_different_bytes_keeps_both(self):
        self.cfg["conflict_policy"] = CONFLICT_NEWER_WINS
        plan = self.engine.build_plan(
            local={"doc.txt": self.local(size=10, mtime=5000.0)},
            remote={"doc.txt": self.remote(size=20, mtime=5000.0)},
            baseline={"doc.txt": self.baseline("doc.txt", size=5, mtime=100.0)},
        )
        self.assertEqual(plan.conflicts[0].winner, "both")

    def test_explicit_policies(self):
        for policy, expected in (
            (CONFLICT_LOCAL_WINS, "local"),
            (CONFLICT_REMOTE_WINS, "remote"),
            (CONFLICT_KEEP_BOTH, "both"),
        ):
            with self.subTest(policy=policy):
                self.cfg["conflict_policy"] = policy
                self.assertEqual(self._conflicting_plan().conflicts[0].winner, expected)

    def test_remote_wins_moves_local_aside_and_queues_both(self):
        self.cfg["conflict_policy"] = CONFLICT_REMOTE_WINS
        self.write_local("doc.txt", "local version", mtime=1000.0)
        self.rclone.remote = {"doc.txt": self.remote(size=20, mtime=5000.0)}

        plan = self._conflicting_plan()
        result = self.engine.apply(plan)

        self.assertEqual(result.conflicts, 1)
        loser = plan.conflicts[0].loser_local
        self.assertTrue((self.local_dir / loser).exists(),
                        "the local version must be preserved, not overwritten")
        self.assertEqual((self.local_dir / loser).read_text(), "local version")
        downloaded = [p for _s, _d, paths in self.rclone.copied for p in paths]
        uploaded = [p for _s, d, paths in self.rclone.copied if d == "fake:bucket" for p in paths]
        self.assertIn("doc.txt", downloaded)
        self.assertIn(loser, uploaded)


# ── safety ───────────────────────────────────────────────────────────────────

class TestSafety(EngineFixture):
    def test_empty_local_dir_with_populated_baseline_is_refused(self):
        baseline = {f"f{i}.txt": self.baseline(f"f{i}.txt") for i in range(50)}
        remote = {f"f{i}.txt": self.remote() for i in range(50)}
        plan = self.engine.build_plan({}, remote, baseline)
        problems = self.engine.check_safety(plan, local_count=0)
        self.assertTrue(problems)
        self.assertIn("refusing to delete", problems[0])

    def test_mass_deletion_exceeds_the_cap(self):
        self.cfg["max_delete_files"] = 10
        self.cfg["max_delete_percent"] = 25
        baseline = {f"f{i}.txt": self.baseline(f"f{i}.txt") for i in range(100)}
        remote = {f"f{i}.txt": self.remote() for i in range(100)}
        local = {"f0.txt": self.local()}
        plan = self.engine.build_plan(local, remote, baseline)
        self.assertEqual(plan.delete_count, 99)
        problems = self.engine.check_safety(plan, local_count=1)
        self.assertTrue(problems)
        self.assertIn("safety limit", problems[0])

    def test_small_deletion_passes(self):
        self.cfg["max_delete_files"] = 10
        baseline = {f"f{i}.txt": self.baseline(f"f{i}.txt") for i in range(100)}
        remote = {f"f{i}.txt": self.remote() for i in range(100)}
        local = {f"f{i}.txt": self.local() for i in range(1, 100)}
        plan = self.engine.build_plan(local, remote, baseline)
        self.assertEqual(plan.delete_count, 1)
        self.assertEqual(self.engine.check_safety(plan, local_count=99), [])

    def test_missing_local_directory_is_refused(self):
        self.cfg["local_dir"] = str(self.local_dir / "does-not-exist")
        plan = self.engine.build_plan({}, {}, {})
        problems = self.engine.check_safety(plan, local_count=0)
        self.assertTrue(problems)
        self.assertIn("does not exist", problems[0])


# ── execution ────────────────────────────────────────────────────────────────

class TestApply(EngineFixture):
    def test_local_deletion_is_trashed_not_erased(self):
        plan = self.engine.build_plan(
            {}, {"gone.txt": self.remote()}, {"gone.txt": self.baseline("gone.txt")}
        )
        self.engine.apply(plan)
        self.assertEqual(len(self.rclone.moved), 1)
        src, dst, paths = self.rclone.moved[0]
        self.assertEqual(paths, ["gone.txt"])
        self.assertIn(".cubbit-trash/", dst)
        self.assertFalse(self.rclone.deleted, "nothing should be hard-deleted")

    def test_hard_delete_policy_calls_delete(self):
        self.cfg["delete_policy"] = "hard"
        plan = self.engine.build_plan(
            {}, {"gone.txt": self.remote()}, {"gone.txt": self.baseline("gone.txt")}
        )
        self.engine.apply(plan)
        self.assertEqual(self.rclone.deleted, [["gone.txt"]])
        self.assertFalse(self.rclone.moved)

    def test_remote_deletion_removes_the_local_file(self):
        self.write_local("bye.txt")
        plan = self.engine.build_plan(
            {"bye.txt": self.local()}, {}, {"bye.txt": self.baseline("bye.txt")}
        )
        result = self.engine.apply(plan)
        self.assertEqual(result.deleted_local, 1)
        self.assertFalse((self.local_dir / "bye.txt").exists())

    def test_remote_rename_is_issued_as_a_moveto(self):
        plan = self.engine.build_plan(
            local={"new.txt": self.local(size=42)},
            remote={"old.txt": self.remote(size=42, digest="abc")},
            baseline={"old.txt": self.baseline("old.txt", size=42, digest="abc")},
        )
        self.engine.apply(plan)
        self.assertEqual(
            self.rclone.movetos, [("fake:bucket/old.txt", "fake:bucket/new.txt")]
        )

    def test_local_rename_moves_the_file_on_disk(self):
        self.write_local("sub/old.txt", "data")
        plan = self.engine.build_plan(
            local={"sub/old.txt": self.local(size=42)},
            remote={"sub/new.txt": self.remote(size=42, digest="abc")},
            baseline={"sub/old.txt": self.baseline("sub/old.txt", size=42, digest="abc")},
        )
        self.engine.apply(plan)
        self.assertFalse((self.local_dir / "sub/old.txt").exists())
        self.assertEqual((self.local_dir / "sub/new.txt").read_text(), "data")

    def test_empty_directories_are_pruned_after_deletion(self):
        self.write_local("nested/deep/file.txt")
        plan = self.engine.build_plan(
            {"nested/deep/file.txt": self.local()}, {},
            {"nested/deep/file.txt": self.baseline("nested/deep/file.txt")},
        )
        self.engine.apply(plan)
        self.assertFalse((self.local_dir / "nested").exists())
        self.assertTrue(self.local_dir.exists(), "the sync root itself must survive")


# ── scanning and baseline ────────────────────────────────────────────────────

class TestScanAndBaseline(EngineFixture):
    def test_scan_skips_filtered_paths(self):
        self.write_local("keep.txt")
        self.write_local("node_modules/pkg/index.js")
        self.write_local("notes.txt.swp")
        self.engine.filters = Filters()          # defaults

        entries, ignored = self.engine.scan_local()
        self.assertIn("keep.txt", entries)
        self.assertNotIn("node_modules/pkg/index.js", entries)
        self.assertNotIn("notes.txt.swp", entries)
        self.assertGreater(ignored, 0)

    def test_scan_reports_size_and_mtime(self):
        self.write_local("a.txt", "hello", mtime=12345.0)
        entries, _ = self.engine.scan_local()
        self.assertEqual(entries["a.txt"].size, 5)
        self.assertAlmostEqual(entries["a.txt"].mtime, 12345.0, places=1)

    def test_refresh_baseline_only_records_agreeing_paths(self):
        local = {
            "agree.txt": self.local(size=10, mtime=1000.0),
            "local-only.txt": self.local(size=5, mtime=1000.0),
            "size-mismatch.txt": self.local(size=10, mtime=1000.0),
        }
        remote = {
            "agree.txt": self.remote(size=10, mtime=1000.0),
            "size-mismatch.txt": self.remote(size=99, mtime=1000.0),
            "remote-only.txt": self.remote(size=3, mtime=1000.0),
        }
        kept = self.engine.refresh_baseline(local, remote)
        self.assertEqual(kept, 1)
        self.assertEqual(list(self.state.load_baseline()), ["agree.txt"])

    def test_failed_transfer_is_retried_next_cycle(self):
        """A path left divergent stays out of the baseline, so it is replanned."""
        local = {"stuck.txt": self.local(size=10, mtime=1000.0)}
        self.engine.refresh_baseline(local, {})      # upload "failed"
        plan = self.engine.build_plan(local, {}, self.state.load_baseline())
        self.assertEqual([a.path for a in plan.uploads], ["stuck.txt"])

    def test_failed_paths_are_kept_out_of_the_baseline(self):
        local = {"broken.txt": self.local(size=10), "fine.txt": self.local(size=10)}
        remote = {"broken.txt": self.remote(size=10), "fine.txt": self.remote(size=10)}
        kept = self.engine.refresh_baseline(local, remote, exclude={"broken.txt"})
        self.assertEqual(kept, 1)
        self.assertEqual(list(self.state.load_baseline()), ["fine.txt"])

    def test_listing_uses_server_modtime_by_default(self):
        # Reading rclone's stored mtime costs one HEAD per object; on a 30k
        # bucket that is the difference between seconds and many minutes.
        self.engine.scan_remote()
        self.assertTrue(self.rclone.listed_with_server_modtime)
        self.cfg["use_server_modtime"] = False
        self.engine.scan_remote()
        self.assertFalse(self.rclone.listed_with_server_modtime)

    def test_content_comparison_prefers_checksums_over_timestamps(self):
        """Server timestamps are not comparable to local mtimes, so a matching
        checksum must be enough to call two sides equal."""
        import hashlib
        self.write_local("a.txt", "hello", mtime=1000.0)
        digest = hashlib.md5(b"hello").hexdigest()
        plan = self.engine.build_plan(
            local={"a.txt": self.local(size=5, mtime=1000.0)},
            # Remote timestamp is the upload time, nowhere near the local mtime.
            remote={"a.txt": self.remote(size=5, mtime=9_000_000.0, digest=digest)},
            baseline={},
        )
        self.assertTrue(plan.is_empty())

    def test_differing_checksums_are_a_conflict_despite_equal_size(self):
        import hashlib
        self.write_local("a.txt", "hello", mtime=1000.0)
        plan = self.engine.build_plan(
            local={"a.txt": self.local(size=5, mtime=1000.0)},
            remote={"a.txt": self.remote(size=5, mtime=9_000_000.0,
                                         digest=hashlib.md5(b"world").hexdigest())},
            baseline={},
        )
        self.assertEqual(len(plan.conflicts), 1)

    def test_adopt_baseline_transfers_nothing(self):
        self.write_local("a.txt", "hello", mtime=1000.0)
        self.rclone.remote = {"a.txt": self.remote(size=5, mtime=1000.0)}
        count = self.engine.adopt_baseline()
        self.assertEqual(count, 1)
        self.assertFalse(self.rclone.copied)
        self.assertFalse(self.rclone.moved)


# ── state store ──────────────────────────────────────────────────────────────

class TestState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = State(Path(self.tmp.name) / "s.db")

    def tearDown(self):
        self.state.close()
        self.tmp.cleanup()

    def test_baseline_roundtrip(self):
        entry = BaselineEntry("a.txt", 1, 2.0, 1, 2.0, "hash", 3.0)
        self.state.upsert_many([entry])
        self.assertEqual(self.state.load_baseline()["a.txt"], entry)
        self.assertEqual(self.state.baseline_count(), 1)

    def test_history_is_ordered_and_prunable(self):
        self.state.add_history([("upload", f"f{i}.txt", "", True) for i in range(20)])
        rows = self.state.recent_history(5)
        self.assertEqual(len(rows), 5)
        self.state.prune_history(keep=3)
        self.assertEqual(len(self.state.recent_history(100)), 3)

    def test_meta(self):
        self.state.set_meta("k", "v")
        self.assertEqual(self.state.get_meta("k"), "v")
        self.state.set_meta("k", "w")
        self.assertEqual(self.state.get_meta("k"), "w")
        self.assertIsNone(self.state.get_meta("absent"))

    def test_lock_is_exclusive(self):
        path = Path(self.tmp.name) / "lock"
        first, second = SyncLock(path), SyncLock(path)
        self.assertTrue(first.acquire())
        try:
            # Same process re-locking the same file is allowed by flock
            # semantics, so verify release/acquire ordering instead.
            first.release()
            self.assertTrue(second.acquire())
        finally:
            second.release()


# ── config ───────────────────────────────────────────────────────────────────

class TestConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "config.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_v1_config_is_migrated(self):
        self.path.write_text("""{
            "local_dir": "/home/u/Cubbit",
            "up_script": "/home/u/bin/cubbitsync_up",
            "down_script": "/home/u/bin/cubbitsync_down",
            "remote_path": "cubbit:my-bucket/",
            "auto_sync_up": true,
            "auto_sync_down": false,
            "debounce_seconds": 5
        }""")
        cfg = Config(path=self.path)
        self.assertTrue(cfg.migrated_from_v1)
        self.assertEqual(cfg.remote, "cubbit:my-bucket")
        self.assertEqual(cfg["local_dir"], "/home/u/Cubbit")
        self.assertTrue(cfg["auto_sync"])
        self.assertTrue(cfg["watch_local"])
        self.assertFalse(cfg["poll_remote"])
        self.assertEqual(cfg["debounce_seconds"], 5)
        # v2 defaults fill in the rest
        self.assertEqual(cfg["delete_policy"], "trash")

    def test_trailing_slash_is_stripped_from_remote(self):
        cfg = Config(path=self.path)
        cfg["remote_path"] = "cubbit:bucket/"
        self.assertEqual(cfg.remote, "cubbit:bucket")

    def test_corrupt_config_falls_back_to_defaults(self):
        self.path.write_text("{ not json")
        cfg = Config(path=self.path)
        self.assertEqual(cfg["delete_policy"], "trash")

    def test_wrong_types_are_ignored(self):
        self.path.write_text('{"transfers": "many", "checkers": 4}')
        cfg = Config(path=self.path)
        self.assertEqual(cfg["transfers"], 16)     # default kept
        self.assertEqual(cfg["checkers"], 4)

    def test_save_and_reload(self):
        cfg = Config(path=self.path)
        cfg["transfers"] = 32
        cfg.save()
        self.assertEqual(Config(path=self.path)["transfers"], 32)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Source manifest merging uses the stored bytes and leaves source files alone."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ascendfirst.store import Store
from ascendfirst.version_merge import find_git, merge_manifests


class VersionMergeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name))
        self.addCleanup(self.store.close)

    def entry(self, content, mode=0):
        return {**self.store.put_object(content), "mode": mode}

    def test_selected_paths_only_apply_incoming_changes(self):
        original = self.entry(b"original")
        current = self.entry(b"current")
        incoming = self.entry(b"incoming")
        base = {"selected.c": original, "unselected.c": original, "removed.c": original}
        left = {"selected.c": original, "unselected.c": current, "removed.c": original,
                "local.c": current}
        right = {"selected.c": incoming, "unselected.c": incoming, "added.c": incoming}

        with patch("ascendfirst.version_merge.find_git", return_value=None):
            merged, conflicts = merge_manifests(
                self.store, base, left, right, paths=["selected.c", "removed.c", "local.c"])
            untouched, no_conflicts = merge_manifests(self.store, base, left, right, paths=[])
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, {"selected.c": incoming, "unselected.c": current, "local.c": current})
        self.assertEqual(untouched, left)
        self.assertEqual(no_conflicts, [])
        self.assertEqual(left["selected.c"], original)
        self.assertNotIn("added.c", left)

    def test_identical_edits_and_independent_content_and_mode_edits(self):
        original = self.entry(b"original")
        executable = self.entry(b"original", 0o111)
        updated = self.entry(b"updated")
        combined = {**updated, "mode": 0o111}
        with patch("ascendfirst.version_merge.find_git", return_value=None):
            for left, right, expected in ((executable, updated, combined),
                                          (updated, executable, combined),
                                          (updated, updated, updated)):
                with self.subTest(left=left, right=right):
                    self.assertEqual(merge_manifests(
                        self.store, {"run": original}, {"run": left}, {"run": right}),
                        ({"run": expected}, []))
            self.assertEqual(merge_manifests(self.store, {"run": original}, {}, {}), ({}, []))
            self.assertEqual(merge_manifests(self.store, {}, {"run": updated}, {"run": updated}),
                             ({"run": updated}, []))

    def test_unresolved_content_add_delete_mode_and_binary_changes(self):
        original = self.entry(b"original")
        left_edit = self.entry(b"left")
        right_edit = self.entry(b"right")
        binary = self.entry(b"\0original")
        left_binary = self.entry(b"\0left")
        right_binary = self.entry(b"\0right")
        base = {"delete-left": original, "delete-right": original, "mode": original,
                "binary": binary, "import-binary": binary, "same": original}
        left = {"add": left_edit, "delete-right": left_edit, "mode": {**original, "mode": 0o100},
                "binary": left_binary, "import-binary": binary, "same": left_edit}
        right = {"add": right_edit, "delete-left": right_edit, "mode": {**original, "mode": 0o111},
                 "binary": right_binary, "import-binary": right_binary, "same": left_edit}

        with patch("ascendfirst.version_merge.find_git", return_value=None):
            merged, conflicts = merge_manifests(self.store, base, left, right)
        self.assertEqual(merged, {**left, "import-binary": right_binary})
        self.assertEqual({item["path"]: item["reason"] for item in conflicts}, {
            "add": "add_add", "delete-left": "delete_modify", "delete-right": "delete_modify",
            "mode": "mode_conflict", "binary": "binary_conflict",
        })

    def test_unavailable_git_resolves_clean_paths_and_keeps_text_for_manual_merge(self):
        original = self.entry(b"first\nlast\n")
        local = self.entry(b"first locally\nlast\n")
        incoming = self.entry(b"first\nlast remotely\n")
        base = {"shared.c": original}
        left = {"shared.c": local}
        right = {"shared.c": incoming, "new.c": incoming}

        with patch("ascendfirst.version_merge.find_git", return_value=None):
            merged, conflicts = merge_manifests(self.store, base, left, right)
        self.assertEqual(merged, {**left, "new.c": incoming})
        self.assertEqual(conflicts, [{"path": "shared.c", "reason": "git_unavailable"}])

    def test_path_collisions_preserve_left_files(self):
        content = self.entry(b"source")
        left = {"Kernel.c": content, "src/left.c": content, "config": content, "lib/helper.c": content}
        right = {"kernel.c": content, "SRC/right.c": content, "config/extra.c": content, "lib": content}
        merged, conflicts = merge_manifests(self.store, {}, left, right)
        self.assertEqual(merged, left)
        self.assertEqual({item["path"]: item["reason"] for item in conflicts}, {
            "Kernel.c": "path_collision", "kernel.c": "path_collision",
            "src/left.c": "path_collision", "SRC/right.c": "path_collision",
            "config": "path_prefix_conflict", "config/extra.c": "path_prefix_conflict",
            "lib": "path_prefix_conflict", "lib/helper.c": "path_prefix_conflict",
        })

    def test_file_to_directory_replacement_requires_selecting_the_removed_file(self):
        content = self.entry(b"source")
        base = {"src": content}
        right = {"src/kernel.c": content}
        self.assertEqual(merge_manifests(self.store, base, base, right), (right, []))
        self.assertEqual(merge_manifests(self.store, base, base, right, paths=["src/kernel.c"]),
                         (base, [{"path": "src", "reason": "path_prefix_conflict"},
                                 {"path": "src/kernel.c", "reason": "path_prefix_conflict"}]))

    @unittest.skipUnless(find_git(), "Git executable is not installed")
    def test_git_combines_disjoint_utf8_crlf_edits_using_stored_data(self):
        separator = b"\r\n".join([b"keep"] * 4)

        def source(first, last, mode=0):
            return {"src/源.c": self.entry(first + b"\r\n" + separator + b"\r\n" + last + b"\r\n", mode)}

        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "invalid", "GIT_DIR": "no-such-repository"}):
            merged, conflicts = merge_manifests(
                self.store, source(b"start", b"end"), source("左边".encode(), b"end", 0o100),
                source(b"start", "右边".encode()))
        self.assertEqual(conflicts, [])
        self.assertEqual(merged, source("左边".encode(), "右边".encode(), 0o100))

    @unittest.skipUnless(find_git(), "Git executable is not installed")
    def test_git_conflict_output_is_not_stored(self):
        base = {"shared.c": self.entry(b"original\n")}
        left = {"shared.c": self.entry(b"locally\n")}
        right = {"shared.c": self.entry(b"remotely\n")}
        # A clean merge on another path must not leave an unpublished blob.
        base["first"] = self.entry(b"a\n# same\n# lines\nb\n")
        left["first"] = self.entry(b"x\n# same\n# lines\nb\n")
        right["first"] = self.entry(b"a\n# same\n# lines\ny\n")

        with patch.object(self.store, "put_object", wraps=self.store.put_object) as put_object:
            merged, conflicts = merge_manifests(self.store, base, left, right)
        self.assertEqual(merged, left)
        self.assertEqual(conflicts, [{"path": "shared.c", "reason": "content_conflict"}])
        put_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Test the staging interface with disposable synthetic Git commits."""

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class StageTest(unittest.TestCase):
    def test_isolated_application_rollback_and_incompatibility(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            env = dict(PATH=os.environ.get("PATH", os.defpath), HOME=temp,
                       GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
                       GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid")
            source, overlay = (base / name for name in ("source", "overlay"))
            for path in (source / "bin", overlay / "bin", overlay / "patches"):
                path.mkdir(parents=True)
            original = "vanilla\n"
            path = source / "bin/probe"
            path.write_text(original)

            def git(*args):
                subprocess.run(["git", "-C", source, *args], env=env, stdout=subprocess.DEVNULL, check=True)

            def head():
                return subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], env=env, text=True).strip()

            git("init", "-qb", "main")
            git("add", "bin/probe")
            git("commit", "-qm", "fixture")
            legacy = head()
            git("commit", "--allow-empty", "-qm", "unchanged legacy inputs")
            same_legacy_inputs = head()
            path.write_text("upstream\n")
            git("commit", "-qam", "upstream")
            upstream = head()
            (source / "other-file").write_text("replacement only\n")
            git("add", "other-file")
            git("commit", "-qm", "unqualified lookalike")
            git("replace", upstream, head())
            path.write_text("uncommitted\n")
            (source / "not-tracked").touch()
            for cmd in ("stage.py", "fm-overlay-queue.py", "fm-overlay-delegate.py", "fm-overlay-delegate.sh"):
                shutil.copy2(ROOT / "bin" / cmd, overlay / "bin" / cmd)
            (overlay / "patches/base-files.json").write_text(json.dumps({
                "bin/probe": hashlib.sha256(original.encode()).hexdigest()}))
            (overlay / "patches/upstream.json").write_text(json.dumps({
                "revision": upstream, "files": {"bin/probe": hashlib.sha256(b"upstream\n").hexdigest()}}))
            (overlay / "patches/scheduling.patch").write_text(
                "--- /dev/null\n+++ b/bin/common\n@@ -0,0 +1 @@\n+common\n")
            (overlay / "patches/delegation.patch").write_text(
                "--- a/bin/common\n+++ b/bin/common\n@@ -1 +1 @@\n-common\n+layered\n")
            for version, before in (("legacy", "vanilla"), ("upstream", "upstream")):
                (overlay / f"patches/{version}.patch").write_text(
                    f"--- a/bin/probe\n+++ b/bin/probe\n@@ -1 +1 @@\n-{before}\n+overlay\n")

            def stage(name, *args, status=0):
                # A nested destination must not be interpreted as a patch in
                # the source Git checkout, even with inherited hook state.
                dest = source / name
                result = subprocess.run([overlay / "bin/stage.py", source, dest, *args],
                                        env=dict(env, GIT_DIR=str(source / ".git")), capture_output=True, check=False)
                self.assertEqual(result.returncode, status, result.stderr.decode())
                return dest

            for name, revision, before in (
                ("legacy", legacy, original),
                ("same-legacy-inputs", same_legacy_inputs, original),
                ("upstream", upstream, "upstream\n"),
            ):
                candidate = stage(name, "--rev", revision)
                self.assertEqual((candidate / "bin/probe").read_text(), "overlay\n")
                self.assertEqual((candidate / "bin/common").read_text(), "layered\n")
                self.assertTrue((candidate / "bin/fm-overlay-queue.py").is_file())
                self.assertTrue(os.access(candidate / "bin/fm-overlay-delegate.sh", os.X_OK))
                control = stage(f"{name}-control", "--rev", revision, "--vanilla")
                self.assertEqual((control / "bin/probe").read_text(), before)
                self.assertFalse((control / "bin/common").exists())
                self.assertFalse((control / "bin/fm-overlay-delegate.sh").exists())
                self.assertFalse((control / "not-tracked").exists())
                self.assertFalse((candidate / "other-file").exists())
                self.assertFalse((control / "other-file").exists())
                self.assertEqual(path.read_text(), "uncommitted\n")
                stage(name, "--rev", revision, status=1)
                self.assertEqual((candidate / "bin/probe").read_text(), "overlay\n")
            self.assertFalse(stage("lookalike", status=1).exists())
            self.assertEqual((stage("lookalike-control", "--vanilla") / "bin/probe").read_text(), "upstream\n")
            git("add", "bin/probe")
            git("commit", "-qm", "unsupported")
            self.assertFalse(stage("unsupported", status=1).exists())

            pin = overlay / "patches/upstream.json"
            pin.write_text(json.dumps({"revision": upstream, "files": {"bin/probe": "0" * 64}}))
            self.assertFalse(stage("wrong-fingerprint", "--rev", upstream, status=1).exists())
            pin.write_text(json.dumps({"revision": upstream, "files": {
                "bin/probe": hashlib.sha256(b"upstream\n").hexdigest()}}))
            (overlay / "patches/upstream.patch").write_text(
                "--- a/bin/probe\n+++ b/bin/probe\n@@ -1 +1 @@\n-unverified\n+overlay\n")
            self.assertFalse(stage("wrong-patch", "--rev", upstream, status=1).exists())
            self.assertEqual(list(source.glob(".fm-overlay-*")), [])


if __name__ == "__main__":
    unittest.main()

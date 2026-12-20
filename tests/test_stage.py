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

            git("init", "-qb", "main")
            git("add", "bin/probe")
            git("commit", "-qm", "fixture")
            path.write_text("uncommitted\n")
            (source / "not-tracked").touch()
            for cmd in ("stage.py", "fm-overlay-queue.py"):
                shutil.copy2(ROOT / "bin" / cmd, overlay / "bin" / cmd)
            (overlay / "patches/base-files.json").write_text(json.dumps({
                "bin/probe": hashlib.sha256(original.encode()).hexdigest()}))
            (overlay / "patches/scheduling.patch").write_text(
                "--- a/bin/probe\n+++ b/bin/probe\n@@ -1 +1 @@\n-vanilla\n+overlay\n")

            def stage(name, *args, status=0):
                # A nested destination must not be interpreted as a patch in
                # the source Git checkout, even with inherited hook state.
                dest = source / name
                result = subprocess.run([overlay / "bin/stage.py", source, dest, *args],
                                        env=dict(env, GIT_DIR=str(source / ".git")), capture_output=True, check=False)
                self.assertEqual(result.returncode, status, result.stderr.decode())
                return dest

            candidate = stage("candidate")
            self.assertEqual((candidate / "bin/probe").read_text(), "overlay\n")
            self.assertTrue((candidate / "bin/fm-overlay-queue.py").is_file())
            control = stage("control", "--vanilla")
            self.assertEqual((control / "bin/probe").read_text(), original)
            self.assertFalse((control / "not-tracked").exists())
            self.assertEqual(path.read_text(), "uncommitted\n")
            stage("candidate", status=1)
            self.assertEqual((candidate / "bin/probe").read_text(), "overlay\n")
            git("add", "bin/probe")
            git("commit", "-qm", "unsupported")
            self.assertFalse(stage("unsupported", status=1).exists())


if __name__ == "__main__":
    unittest.main()

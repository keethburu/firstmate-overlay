#!/usr/bin/env python3
"""Export a compatible Firstmate revision into a new directory, without installing it."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GIT_ENV = {
    "PATH": os.environ.get("PATH", os.defpath),
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_NO_REPLACE_OBJECTS": "1",
}


def git(source, *args):
    return subprocess.check_output(["git", "-C", source, *args], env=GIT_ENV, stderr=subprocess.DEVNULL)


def stage(source, rev, dest, vanilla):
    if not source.is_absolute() or not dest.is_absolute() or dest.exists() or dest.is_symlink():
        raise ValueError("use an absolute source and a new absolute destination")
    commit = git(source, "rev-parse", "--verify", "--end-of-options", rev + "^{commit}").decode().strip()
    if not vanilla:
        patches = ROOT / "patches"
        upstream = json.loads((patches / "upstream.json").read_bytes())
        if commit == upstream["revision"]:
            pins = upstream["files"]
            variant = "upstream"
        else:
            # Keep accepting bases that match the original full fingerprint set.
            pins = json.loads((patches / "base-files.json").read_bytes())
            variant = "legacy"
        for path, digest in pins.items():
            try:
                compatible = hashlib.sha256(git(source, "show", f"{commit}:{path}")).hexdigest() == digest
            except subprocess.CalledProcessError:
                compatible = False
            if not compatible:
                raise ValueError(f"unsupported base: {path} changed; requalify the overlay before applying")
    # The export contains committed files only. It never uses the live source's
    # state, configuration, local projects, uncommitted changes or Git metadata.
    with tempfile.TemporaryDirectory(prefix=".fm-overlay-", dir=dest.parent) as temp:
        export = Path(temp) / "export"
        export.mkdir(mode=0o700)
        with tempfile.TemporaryFile() as archive:
            subprocess.run(["git", "-C", source, "archive", commit], env=GIT_ENV, stdout=archive, check=True)
            archive.seek(0)
            subprocess.run(["tar", "-xf", "-", "-C", export], stdin=archive, check=True)
        if not vanilla:
            # Clear inherited repository redirection: git apply must act only
            # on this export, even when called from a Git hook. A failed layer
            # discards the temporary export without publishing a destination.
            env = dict(GIT_ENV, GIT_CEILING_DIRECTORIES=str(export.parent))
            for name in ("scheduling.patch", f"{variant}.patch", "delegation.patch"):
                for opts in (["--check"], []):
                    subprocess.run(["git", "apply", *opts, patches / name], env=env, cwd=export, check=True)
            for name in ("fm-overlay-queue.py", "fm-overlay-delegate.py", "fm-overlay-delegate.sh"):
                shutil.copy2(ROOT / "bin" / name, export / "bin" / name)
        # Reserve the exact destination; never overwrite another directory.
        dest.mkdir(mode=0o700)
        try:
            export.rename(dest)
        except OSError:
            dest.rmdir()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Firstmate Git checkout (read-only)")
    parser.add_argument("destination", type=Path, help="new directory for the standalone export")
    parser.add_argument("--rev", default="HEAD", help="export this Firstmate revision")
    parser.add_argument("--vanilla", action="store_true", help="export without the overlay for isolated rollback")
    args = parser.parse_args()
    try:
        stage(args.source, args.rev, args.destination, args.vanilla)
    except (ValueError, OSError, subprocess.CalledProcessError) as err:
        parser.exit(1, f"stage refused: {err}\n")


if __name__ == "__main__":
    main()

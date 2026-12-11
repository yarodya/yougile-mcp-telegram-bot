"""Publish a validated immutable rules snapshot on the deployment host."""

import argparse
import fcntl
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .rules import load_rules


def git(source, *args):
    return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()


def publish(source: Path, destination: Path, ref="master", *, fetch=True):
    source = source.resolve(strict=True)
    destination.mkdir(parents=True, exist_ok=True)
    destination = destination.resolve()
    if destination.is_relative_to(source):
        raise ValueError("Publish outside the source clone")
    with (destination / ".sync.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if fetch:
            git(source, "fetch", "origin", ref)
            ref = "FETCH_HEAD"
        revision = git(source, "rev-parse", "--verify", f"{ref}^{{commit}}")
        snapshots = destination / "snapshots"
        snapshots.mkdir(exist_ok=True)
        target = snapshots / revision
        with tempfile.TemporaryDirectory(prefix="snapshot-", dir=destination) as tmp:
            staging = Path(tmp)
            archive = staging / "source.tar"
            subprocess.run(
                ["git", "-C", str(source), "archive", "--format=tar", "--output", str(archive), revision],
                check=True,
            )
            root = staging / "tree"
            root.mkdir()
            with tarfile.open(archive) as bundle:
                # Only documentation: never publish source code or credentials.
                members = [
                    m
                    for m in bundle.getmembers()
                    if m.isfile()
                    and (m.name.startswith("docs/") or m.name.startswith(".claude/skills/task-writing/"))
                    and m.name.endswith(".md")
                ]
                bundle.extractall(root, members=members, filter="data")
            _, digest = load_rules(root, ".claude/skills/task-writing/SKILL.md")
            (root / "REVISION").write_text(revision + "\n" + digest + "\n")
            if not target.exists():
                shutil.move(str(root), target)
        link = destination / ".current-next"
        link.unlink(missing_ok=True)
        link.symlink_to(target.relative_to(destination), target_is_directory=True)
        os.replace(link, destination / "current")
        return revision


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--ref", default="master")
    args = parser.parse_args()
    print(publish(args.source, args.destination, args.ref))


if __name__ == "__main__":
    main()

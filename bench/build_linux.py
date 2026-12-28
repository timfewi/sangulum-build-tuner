"""Build both Linux executables offline from a tuner checkout and the pinned engine commit."""

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from baseline import environment, executable
from engine import ENGINE_ARCHIVE_SHA256, ENGINE_REVISION
from workload import ROOT, digest


def build(source, target, scratch):
    state = scratch / target.name
    for folder in ("home", "tmp"):
        (state / folder).mkdir(parents=True)
    env = environment(state, state / "cache")
    env["BLOOD_DB"] = str(state / "db")
    subprocess.run([executable("blood"), "--frozen", "build", "--release", "-o", target],
                   cwd=source, env=env, check=True)
    print(f"{digest(target)}  {target}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--engine-revision", action="version", version=ENGINE_REVISION,
                        help="print the supported engine commit and exit")
    parser.add_argument("engine_checkout", type=Path)
    parser.add_argument("destination", type=Path, help="new directory outside both repositories")
    args = parser.parse_args()
    engine = args.engine_checkout.resolve(strict=True)
    destination = args.destination.resolve()
    if destination.is_relative_to(ROOT) or destination.is_relative_to(engine):
        parser.error("Choose a destination outside both repositories")
    if not os.getenv("BLOOD_CC") or not os.getenv("BLOOD_STD_STORE"):
        parser.error("Set BLOOD_CC and BLOOD_STD_STORE as described in the README")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temp:
        scratch = Path(temp)
        archive = scratch / "engine.tar"
        source = scratch / "source"
        source.mkdir()
        subprocess.run(["git", "--no-replace-objects", "-c", "tar.umask=0002", "-C", engine,
                        "archive", "--format=tar", "-o", archive, ENGINE_REVISION], check=True)
        with archive.open("rb") as stream:
            revision = subprocess.check_output(["git", "get-tar-commit-id"], stdin=stream, text=True).strip()
        if revision != ENGINE_REVISION:
            raise SystemExit("Engine archive does not match the supported revision")
        archive_sha256 = digest(archive)
        if archive_sha256 != ENGINE_ARCHIVE_SHA256:
            raise SystemExit(f"Unexpected engine archive SHA-256: {archive_sha256}")
        subprocess.run(["tar", "-xf", archive, "-C", source], check=True)
        print(f"Engine source: {revision}", flush=True)
        print(f"Engine archive SHA-256: {archive_sha256}", flush=True)
        destination.mkdir()
        build(source, destination / "engine", scratch)
        build(ROOT, destination / "tuner", scratch)


if __name__ == "__main__":
    main()

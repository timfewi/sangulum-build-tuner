"""Verify M2 replay of the actual tuner build and probe in a fresh private engine home."""

import os
import signal
import sys
from pathlib import Path

from baseline import executable
from engine import ROOTS, object_roots, require
from tune import WORKLOAD, binary_of, run_experiment, source_of, trial_commands
from workload import MAIN, ROOT, digest


def unchanged_state(obj):
    """Include directory changes and in-place rewrites, ignoring read access times."""
    state = {}
    for root in object_roots(obj):
        for path in (root, *root.rglob("*")):
            stat = path.lstat()
            state[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return state


def check_environment(engine, branch):
    engine.call("exec", branch["name"], argv=[executable("printenv"), *ROOTS])
    stdout, stderr = engine.streams()
    require(not stderr and stdout.splitlines() == [branch["env"][key] for key in ROOTS],
            "Child process did not receive its private roots")


def compact_build():
    """Keep process-specific RSS out of the byte-for-byte replay oracle."""
    argv = trial_commands(2)["build"]
    argv[argv.index("--json")] = "--format=compact"
    return argv


def syntax_failure(engine):
    stdout, diagnostics = engine.streams()
    require(not stdout and "syntax_error" in diagnostics and MAIN in diagnostics,
            "Expected the deliberately broken Blood source to fail")
    return diagnostics


def check_dropped(branch):
    require(not any(os.path.lexists(path) for path in object_roots(branch)),
            "A dropped branch path still exists or was recreated")


def check_replay(experiment):
    engine, base = experiment.engine, experiment.base
    before = unchanged_state(base)
    branch = engine.call("fork", "broken", parent=base)
    check_environment(engine, branch)
    source = source_of(branch, experiment.original) / MAIN
    require(source.stat().st_nlink == 1, "Shared source file")
    original = source.read_bytes()
    source.write_bytes(original + b"\ninvalid input\n")
    broken = experiment.original | {MAIN: digest(source)}
    marker = Path(branch["env"]["BLOOD_PKG_CACHE"]) / "replay-marker"
    with marker.open("x") as out:
        out.write("before")
    failed = engine.call("exec", "broken", argv=compact_build(), expected_exit=1)
    diagnostics = syntax_failure(engine)
    run_id = failed["run"]["run_id"]
    marker.write_text("after")
    engine.call("inspect", "broken")
    engine.call("drop", "broken")
    check_dropped(branch)

    replay = engine.call("replay", "repair", parent=base, run_id=run_id, expected_exit=1)
    require(syntax_failure(engine) == diagnostics, "Replay changed the compiler failure")
    check_dropped(branch)
    check_environment(engine, replay)
    restored = Path(replay["env"]["BLOOD_PKG_CACHE"]) / marker.name
    require(not restored.is_symlink() and restored.read_text() == "before", "Missing pre-run package cache")
    source = source_of(replay, broken) / MAIN
    require(source.stat().st_nlink == 1 and restored.stat().st_nlink == 1, "Shared replay input")
    restored.write_text("private")
    source.write_bytes(original)
    sample = {"branch": "repair", "jobs": 2}
    experiment.measure(sample, replay)
    binary = binary_of(replay)
    binary.rename(binary.with_name("verified-program"))
    build = engine.call("exec", "repair", argv=compact_build())
    build_output = engine.streams()
    require(digest(binary_of(replay)) == sample["binary_sha256"], "Compact build changed the executable")
    live = unchanged_state(replay)

    build_id = build["run"]["run_id"]
    rebuilt = engine.call("replay", "rebuild", parent=base, run_id=build_id)
    require(engine.streams() == build_output, "Replayed build changed its output")
    source_of(rebuilt, experiment.edited)
    require(not binary_of(rebuilt).samefile(binary_of(replay))
            and digest(binary_of(rebuilt)) == sample["binary_sha256"], "Wrong replay output")
    engine.call("exec", "rebuild", argv=trial_commands(2)["probe"])
    WORKLOAD.verify_output(*engine.streams(), edited=True)
    engine.call("drop", "rebuild")
    require(unchanged_state(replay) == live, "Replayed build wrote to its source branch")
    engine.call("drop", "repair")
    check_dropped(replay)

    probed = engine.call("replay", "probe", parent=base, run_id=sample["probe_id"])
    WORKLOAD.verify_output(*engine.streams(), edited=True)
    engine.call("drop", "probe")
    check_dropped(branch)
    check_dropped(replay)
    require(unchanged_state(base) == before and WORKLOAD.hashes(ROOT) == experiment.original,
            "The prepared base or checkout changed")
    return {
        "status": "passed", "failed_run": run_id, "failure_replay": replay["run"]["run_id"],
        "repair": sample, "compact_build": build_id, "build_replay": rebuilt["run"]["run_id"],
        "probe_replay": probed["run"]["run_id"],
    }


def verdict(report):
    return f"Passed: reproduced {report['failed_run']} after drop, repaired and replayed the build and probe"


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Replay check interrupted"))
    report = run_experiment("just check-replay", __doc__, check_replay, ("bench/check_replay.py",), verdict=verdict)
    if report is None:
        sys.exit(1)

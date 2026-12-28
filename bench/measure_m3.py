"""Measure the optional blood-v1 recipe on the committed tiny fixture."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from baseline import allocated, command, engine_path, executable
from engine import ENGINE_REVISION, Engine, check_result, envelope, integer, require
from metrics import save
from workload import ROOT, TEST, WORKLOADS, digest


FIXTURE = WORKLOADS["fixture"]
BUILD = ["blood", "--frozen", "build", "--release", "-o", "../program"]
HASH = re.compile("[0-9a-f]{64}")
METRICS = ("command_ns", "import_ns", "hash_ns", "copy_ns", "storage_ns", "wait_ns",
           "artifact_bytes", "cache_bytes", "evicted_bytes", "duplicate_count", "potential_saved_ns")
FIXED_INPUTS = ("inputs_sha256", "dependencies_sha256", "toolchain_sha256")
IDENTITY = (*FIXED_INPUTS, "environment_sha256", "key", "artifact_sha256")


def remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("Elapsed budget exhausted")
    return seconds


def inputs(deadline):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, timeout=remaining(deadline))

    revision = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    files = {name: hashlib.sha256(git("show", f"{revision}:{FIXTURE.directory}/{name}")).hexdigest()
             for name in FIXTURE.files}
    return {"revision": revision, "files_sha256": files, "driver_sha256": digest(Path(__file__))}


def pinned_tools():
    path = os.getenv("SANGULUM_BLOOD_V1_PATH")
    tools = [executable(name) for name in ("blood", "clang", "env", "sh")]
    require(path == os.pathsep.join(str(Path(tool).parent) for tool in tools)
            and os.getenv("BLOOD_CC") == tools[1], "Run in the pinned engine devenv shell")
    store = Path(tools[0]).resolve().parent / "std-store"
    require(store.is_dir(), "Missing bundled Blood standard library")
    os.environ["BLOOD_STD_STORE"] = str(store)
    return path


def invoke(engine, label, *args):
    """Keep independent raw replies; concurrent preparations never share client bookkeeping."""
    require(digest(Path(engine.path)) == engine.sha256, "Engine executable changed")
    raw = command([engine.path, *args, "--json"], engine.directory, engine.env, remaining(engine.deadline))
    save(engine.directory / f"{label}.json", raw)
    if raw["timed_out"]:
        raise TimeoutError(f"{label} exceeded the elapsed budget")
    reply = envelope(raw["stdout"], args[0], raw["exit"])
    require(reply["ok"], f"{label} failed")
    remaining(engine.deadline)
    return reply


def validate_work(base, policy, jobs):
    work = base["work"]
    require(work["policy"] == policy and work["recipe"] == "blood-v1"
            and work["package_dir"] == FIXTURE.directory and work["argv"] == BUILD
            and work["profile"] == "release" and work["jobs"] == str(jobs)
            and work["tests_run"] is False, "Unexpected recipe or test claim")
    require(base["source_mode"] == "git_archive" and HASH.fullmatch(base["archive_sha256"])
            and all(HASH.fullmatch(work[k]) for k in IDENTITY),
            "Missing build identity")
    require(all(integer(work[k]) for k in METRICS) and work["artifact_bytes"] > 0,
            "Invalid recipe measurements")
    status = work["status"]
    require(status in ("observed", "built", "joined", "hit", "verified"),
            f"Unsupported build outcome: {status} ({work['reason']})")
    ran = status not in ("hit", "joined")
    require(work["executed"] is ran and (work["command_ns"] > 0) == ran
            and integer(work["exit_code"]) and work["exit_code"] == 0, "Wrong execution charge or exit")
    if ran:
        check_result(base, 0, 0, None)
        require(isinstance(work["job_id"], str) and work["job_id"]
                and work["command_ns"] == base["run"]["duration_ns"],
                "Missing or inconsistent command evidence")
    else:
        require(base["run"] is None and base["runs"] == [] and base["run_ids"] == [],
                "Reuse reported a command")
    return BUILD if ran else None


def validate_group(mode, builds, parallel):
    require(all(b["archive_sha256"] == builds[0]["archive_sha256"] for b in builds),
            "Archive changed within the group")
    work = [b["work"] for b in builds]
    a, b = work[:2]
    same = work[:3] if mode == "controls" else work
    require(all(w[key] == a[key] for w in same for key in IDENTITY),
            "Different build inputs or delivered artifacts")
    statuses = [w["status"] for w in work]
    if mode == "observe":
        require(statuses == ["observed", "observed"] and a["job_id"] != b["job_id"]
                and sorted(w["duplicate_count"] for w in work) == [0, 1],
                "Expected two actual builds and one observed duplicate")
        if parallel:
            require(max(b["run"]["started_at_ns"] for b in builds)
                    < min(b["run"]["finished_at_ns"] for b in builds),
                    "Parallel baseline commands did not overlap")
    elif mode == "coalesce":
        require(sorted(statuses) == ["built", "joined"] and a["job_id"] == b["job_id"]
                and sum(w["executed"] for w in work) == 1, "Expected one shared build")
    else:
        expected = ["built", "hit"] + (["verified", "built"] if mode == "controls" else [])
        require(statuses == expected, f"Unexpected artifact decisions: {statuses}")
        if mode == "controls":
            verified, changed = work[2:]
            require(verified["expected_sha256"] == a["artifact_sha256"]
                    and verified["job_id"] != a["job_id"], "Missing fresh artifact comparison")
            require(all(changed[key] == a[key] for key in FIXED_INPUTS)
                    and changed["environment_sha256"] != a["environment_sha256"]
                    and changed["key"] != a["key"], "Changing jobs did not invalidate the key")


def delivered(obj, work, files):
    source = Path(obj["workspace_path"]) / FIXTURE.directory
    require(FIXTURE.hashes(source) == files, "Committed fixture changed")
    program = Path(obj["env"]["SANGULUM_OUTPUT_DIR"]) / "program"
    require(program.resolve(strict=True) == program and os.access(program, os.X_OK)
            and program.stat().st_size == work["artifact_bytes"] and digest(program) == work["artifact_sha256"],
            "Incorrect delivered executable")
    return program


def prepare(engine, mode, parallel, files):
    specs = [("a", mode, 1), ("b", mode, 1)]
    if mode == "controls":
        specs = [("cold", "artifact", 1), ("warm", "artifact", 1),
                 ("forced", "verify", 1), ("changed", "artifact", 2)]

    def build(spec):
        name, policy, jobs = spec
        return invoke(engine, name, "prepare", "--source", str(ROOT), "--rev", engine.revision,
                      "--name", name, "--recipe", "blood-v1", "--package", FIXTURE.directory,
                      "--profile", "release", "--jobs", str(jobs), "--reuse", policy)

    if parallel:
        with ThreadPoolExecutor(max_workers=2) as pool:
            bases = list(pool.map(build, specs))
    else:
        bases = list(map(build, specs))
    for base, (name, policy, jobs) in zip(bases, specs, strict=True):
        require(base["name"] == name and base["id"], "Wrong preparation identity")
        argv = validate_work(base, policy, jobs)
        engine.sequence += 1
        engine.validate_object(base, name, "prepare", None, argv)
        delivered(base, base["work"], files)
    validate_group(mode, bases, parallel)
    return bases


def writable_forks(engine, bases, files):
    forks = []
    programs = []
    for base in bases:
        fork = engine.call("fork", f"trial-{base['name']}", parent=base)
        program = delivered(fork, base["work"], files)
        for root in (Path(fork["workspace_path"]), program.parent):
            with (root / ".fork-owner").open("x") as marker:
                marker.write(fork["name"])
        forks.append(fork)
        programs.append(program)
    for base in bases:
        programs.append(delivered(base, base["work"], files))
        for root in (Path(base["workspace_path"]), programs[-1].parent):
            require(not (root / ".fork-owner").exists(), "Branch write reached a base")
    require(len({(p.stat().st_dev, p.stat().st_ino) for p in programs}) == len(programs),
            "Delivered executable shared an inode")
    return forks


def verify(engine, fork, work, files):
    name = fork["name"]
    program = delivered(fork, work, files)
    for root in (Path(fork["workspace_path"]), program.parent):
        require((root / ".fork-owner").read_text() == name, "Branch write leaked")
    probe = engine.call("exec", name, argv=[str(program)])
    FIXTURE.verify_output(*engine.streams(), edited=False)
    tests = engine.call("exec", name, argv=[executable("env"), "-C", FIXTURE.directory,
                                            executable("blood"), *TEST])
    FIXTURE.verify_tests(engine.streams()[0])
    delivered(fork, work, files)
    return {"fork_ns": fork["duration_ns"], "copy_mode": fork["copy_mode"],
            "probe_ns": probe["duration_ns"], "test_ns": tests["duration_ns"],
            "output_verified": True, "uncached_tests": len(FIXTURE.tests)}


def cleanup(engine, bases, forks):
    for fork in forks:
        engine.call("drop", fork["name"])
    for base in bases:
        name = base["name"]
        preview = invoke(engine, f"preview-{name}", "gc", "--dry-run", "--expire", name)
        require(preview["dry_run"] is True and base["id"] in preview["candidates"],
                "Base not eligible for collection")
        done = invoke(engine, f"collect-{name}", "gc", "--collect", "--expire", name)
        require(done["dry_run"] is False and sorted(done["collected"]) == sorted(preview["candidates"]),
                "Collection disagreed with preview")


def measure(directory, args, info, mode, deadline):
    start = time.monotonic_ns()
    directory.mkdir()
    engine = Engine(args.engine, directory, info["revision"], deadline)
    require(engine.sha256 == args.engine_sha256, "Engine checksum mismatch")
    engine.env.update(SANGULUM_BLOOD_V1_PATH=info["tool_path"], BLOOD_TOOLCHAIN_AUTO="0",
                      BLOOD_CPU="generic", BLOOD_JOBS="1")
    ready = time.monotonic_ns()
    bases = prepare(engine, mode, args.case == "parallel", info["files_sha256"])
    prepared = time.monotonic_ns()
    forks = writable_forks(engine, bases, info["files_sha256"])
    samples = []
    for base, fork in zip(bases, forks, strict=True):
        checks = verify(engine, fork, base["work"], info["files_sha256"])
        samples.append({"prepare_ns": base["duration_ns"], "work": base["work"], **checks})
    before = allocated(engine.home)
    checked = time.monotonic_ns()
    cleanup(engine, bases, forks)
    after = allocated(engine.home)
    require(digest(Path(args.engine)) == args.engine_sha256, "Engine executable changed")
    end = time.monotonic_ns()
    remaining(deadline)
    return {
        "mode": mode, "samples": samples, "archive_sha256": bases[0]["archive_sha256"],
        "setup_ns": ready - start, "prepare_ns": prepared - ready, "check_ns": checked - prepared,
        "cleanup_ns": end - checked, "wall_ns": end - start,
        "before_cleanup_bytes": before, "after_cleanup_bytes": after,
    }


def compare(baseline, treatment):
    require(baseline["archive_sha256"] == treatment["archive_sha256"], "Archive changed between arms")
    for left, right in zip(baseline["samples"], treatment["samples"], strict=True):
        require(all(left["work"][k] == right["work"][k] for k in IDENTITY),
                "Incomparable measurements")
    return baseline["wall_ns"] - treatment["wall_ns"]


def run(args, directory):
    start = time.monotonic()
    deadline = start + args.seconds
    result = {"case": args.case, "status": "incomplete", "seconds": args.seconds, "arms": []}
    report = directory / "result.json"
    save(report, result)
    try:
        info = inputs(deadline)
        info.update(tool_path=pinned_tools(), engine_sha256=args.engine_sha256, reference=ENGINE_REVISION)
        save(directory / "inputs.json", info)
        modes = {"parallel": ("observe", "coalesce"), "serial": ("observe", "artifact"),
                 "controls": ("controls",)}
        for mode in modes[args.case]:
            result["arms"].append(measure(directory / mode, args, info, mode, deadline))
            save(report, result)
        net = {} if args.case == "controls" else {"net_saved_ns": compare(*result["arms"])}
        elapsed = time.monotonic() - start
        if elapsed >= args.seconds:
            raise TimeoutError("Elapsed budget exhausted")
        result.update(status="complete", elapsed_s=elapsed, **net)
    except Exception as error:
        result.update(error=str(error), elapsed_s=time.monotonic() - start)
        print(f"Incomplete: {error}", file=sys.stderr)
    save(report, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--engine", type=engine_path, required=True, help="absolute frozen engine executable")
    parser.add_argument("--engine-sha256", required=True, help="expected SHA-256 of that executable")
    parser.add_argument("--output", type=Path, required=True, help="existing private parent outside the checkout")
    parser.add_argument("--case", choices=("parallel", "serial", "controls"), required=True)
    parser.add_argument("--seconds", type=int, default=80, help="total case budget, 1–80 seconds")
    args = parser.parse_args()
    if not HASH.fullmatch(args.engine_sha256) or not 1 <= args.seconds <= 80:
        parser.error("Expected lowercase SHA-256 and 1–80 seconds")
    parent = args.output.resolve()
    if not parent.is_dir() or parent.is_relative_to(ROOT):
        parser.error("Choose an existing results directory outside the checkout")
    os.umask(0o077)
    directory = Path(tempfile.mkdtemp(prefix=f"{args.case}.", dir=parent))
    print(f"Evidence: {directory}", file=sys.stderr, flush=True)
    result = run(args, directory)
    print(json.dumps({k: v for k, v in result.items() if k not in ("arms", "error")}))
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())

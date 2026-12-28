"""Compare default Blood workers with 2 and 4 on fresh local Sanguis forks."""

import argparse
import json
import os
import signal
import sys
import tempfile
import time
from pathlib import Path

from baseline import allocated, engine_path, executable, inputs
from engine import Engine, ROOTS, object_bytes, require
from prepare import PACKAGE_DIR, PROGRAM, commands
from workload import MAIN, ROOT, WORKLOADS, digest


WORKLOAD = WORKLOADS["tuner"]
ALTERNATIVES = (2, 4)
ROUNDS = 3
MAX_SECONDS = 80


def save(path: Path, data: dict):
    pending = path.with_suffix(".pending")
    pending.write_text(json.dumps(data, indent=2) + "\n")
    pending.replace(path)


def print_retention(run: Path):
    try:
        size = allocated(run) + run.stat().st_blocks * 512
    except OSError as error:
        print(f"Retained evidence: {run} (allocation unavailable: {error})", file=sys.stderr)
        return
    print(f"Retained evidence: {run} — {size} allocated bytes ({size / 2**20:.1f} MiB); "
          "shared reflink blocks may count more than once", flush=True)


def search_and_confirm(trial):
    def checked(phase, jobs):
        sample = trial(phase, jobs)
        require(sample["verified"] is True and sample["jobs"] == jobs and sample["phase"] == phase,
                "Unverified or mismatched trial")
        return sample

    ratios = {}
    for jobs in ALTERNATIVES:
        control = checked("search", None)
        candidate = checked("search", jobs)
        ratios[jobs] = candidate["build_ns"] / control["build_ns"]
    finalist = min(ratios, key=ratios.get)
    pairs = []
    for index in range(ROUNDS):
        order = (None, finalist) if index % 2 else (finalist, None)
        pair = {jobs: checked(f"confirm-{index + 1}", jobs) for jobs in order}
        pairs.append((pair[None], pair[finalist]))
    confirmed = all(
        candidate["build_ns"] * 100 <= control["build_ns"] * 95
        and candidate["build_ns"] + candidate["test_ns"] <= control["build_ns"] + control["test_ns"]
        for control, candidate in pairs
    )
    return {
        "status": "confirmed" if confirmed else "inconclusive",
        "finalist_jobs": finalist,
        "recommended_jobs": finalist if confirmed else None,
    }


def source_of(obj, expected):
    source = Path(obj["workspace_path"]) / PACKAGE_DIR
    require(source.resolve(strict=True) == source, "Invalid source path")
    require(all((source / name).resolve(strict=True) == source / name for name in expected),
            "Symlink in workload")
    require(WORKLOAD.hashes(source) == expected, "Source mismatch")
    return source


def binary_of(obj):
    binary = Path(obj["workspace_path"]) / PACKAGE_DIR / PROGRAM
    require(binary.is_file() and binary.resolve(strict=True) == binary and os.access(binary, os.X_OK),
            "Missing build output")
    return binary


def trial_commands(jobs):
    require(jobs is None or jobs in ALTERNATIVES, "Unexpected worker count")
    prefix = [executable("env"), "-C", PACKAGE_DIR]
    steps = commands()
    if jobs is not None:
        steps["build"].insert(0, f"BLOOD_JOBS={jobs}")
    return {phase: [*prefix, *argv] for phase, argv in steps.items()}


def verify_original(engine, base):
    stdout, stderr = engine.streams()
    steps = [json.loads(line) for line in stdout.splitlines()]
    require(not stderr and [s["phase"] for s in steps] == ["build", "test", "probe"]
            and all(s["exit"] == 0 and not s["timed_out"] for s in steps), "Incomplete preparation")
    require(all(step["env"][key] == base["env"][key] for step in steps for key in ROOTS),
            "Setup did not use the reported private roots")
    build, test, probe = steps
    require(json.loads(build["stdout"])["ok"] is True, "Original build failed")
    WORKLOAD.verify_tests(test["stdout"])
    WORKLOAD.verify_output(probe["stdout"], probe["stderr"], False)
    return {
        "base_id": base["id"], "duration_ns": base["duration_ns"],
        "run_id": base["run"]["run_id"], "binary_sha256": digest(binary_of(base)),
        **{s["phase"] + "_ns": s["elapsed_ns"] for s in steps},
    }


class Experiment:
    def __init__(self, engine: Engine, info: dict, report: dict):
        self.engine = engine
        self.report = report
        self.original = info["files_sha256"]
        self.edited = self.original | {MAIN: info["edited_sha256"]}

    def prepare(self):
        setup = [sys.executable, "-B", str(ROOT / "bench/prepare.py"), str(self.engine.directory / "input")]
        self.base = self.engine.call("prepare", "original", argv=setup)
        source_of(self.base, self.original)
        self.report["setup"] = verify_original(self.engine, self.base)
        self.report["setup"]["disk_bytes"] = object_bytes(self.base)
        self.checkpoint()

    def checkpoint(self):
        save(self.engine.directory / "experiment.json", self.report)

    def run_step(self, sample, phase, argv):
        reply = self.engine.call("exec", sample["branch"], argv=argv)
        run = reply["run"]
        sample[phase + "_ns"] = run["duration_ns"]
        sample[phase + "_id"] = run["run_id"]
        require(run["duration_ns"] > 0, "Missing elapsed time")
        return self.engine.streams()

    def measure(self, sample, branch):
        source = source_of(branch, self.original)
        base_source = source_of(self.base, self.original)
        binary = binary_of(branch)
        original_hash = self.report["setup"]["binary_sha256"]
        require(digest(binary) == original_hash and not binary.samefile(binary_of(self.base)),
                "Fork did not inherit an independent original binary")
        require(not (source / MAIN).samefile(base_source / MAIN), "Shared mutable source")
        start = time.monotonic_ns()
        WORKLOAD.edit(source)
        sample["edit_ns"] = time.monotonic_ns() - start
        source_of(branch, self.edited)
        steps = trial_commands(sample["jobs"])
        build, _ = self.run_step(sample, "build", steps["build"])
        require(json.loads(build)["ok"] is True, "Edited build failed")
        sample["binary_sha256"] = digest(binary_of(branch))
        require(sample["binary_sha256"] != original_hash, "Stale original binary")
        test, _ = self.run_step(sample, "test", steps["test"])
        WORKLOAD.verify_tests(test)
        streams = self.run_step(sample, "probe", steps["probe"])
        WORKLOAD.verify_output(*streams, edited=True)
        require(digest(binary_of(branch)) == sample["binary_sha256"], "Output changed after build")
        self.engine.call("inspect", sample["branch"])
        source_of(branch, self.edited)
        source_of(self.base, self.original)
        require(digest(binary_of(self.base)) == original_hash, "Prepared output mutated")

    def trial(self, phase, jobs):
        samples = self.report["samples"]
        name = f"trial-{len(samples) + 1:02}"
        sample = {"phase": phase, "branch": name, "jobs": jobs, "verified": False}
        samples.append(sample)
        self.checkpoint()
        branch = self.engine.call("fork", name, parent=self.base)
        sample.update(id=branch["id"], fork_ns=branch["duration_ns"], copy_mode=branch["copy_mode"])
        try:
            sample["fork_allocated_bytes"] = object_bytes(branch)
            self.measure(sample, branch)
            sample["allocated_bytes"] = object_bytes(branch)
            sample["growth_bytes"] = sample["allocated_bytes"] - sample["fork_allocated_bytes"]
        finally:
            start = time.monotonic_ns()
            if name in self.engine.pending:
                self.engine.call("inspect", name)
            self.engine.call("drop", name)
            sample["cleanup_ns"] = time.monotonic_ns() - start
            self.checkpoint()
        sample["verified"] = True
        self.checkpoint()
        print(f"{phase} jobs={jobs or 'default'}: build {sample['build_ns']/1e9:.3f}s, "
              f"tests {sample['test_ns']/1e9:.3f}s", flush=True)
        return sample


def run_experiment(prog, description, evaluate, extra_scripts=()):
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument("--engine", type=engine_path, default=os.getenv("SANGUIS_ENGINE"),
                        help="absolute engine executable (or SANGUIS_ENGINE)")
    parser.add_argument("--output", type=Path, default=Path.home() / "scratch",
                        help="existing evidence parent outside the checkout")
    parser.add_argument("--seconds", type=int, default=MAX_SECONDS, help="elapsed budget, 1–80 seconds")
    args = parser.parse_args()
    if not args.engine or not 1 <= args.seconds <= MAX_SECONDS:
        parser.error("Provide an engine executable and a budget of 1–80 seconds")
    directory = args.output.resolve()
    if not directory.is_dir() or directory.is_relative_to(ROOT):
        parser.error("Choose an existing results directory outside the checkout")
    os.umask(0o077)
    run = Path(tempfile.mkdtemp(prefix="work.", dir=directory))
    print(f"Evidence: {run}", flush=True)
    start = time.monotonic()
    report = {"experiment": prog, "status": "incomplete", "seconds": args.seconds, "model_calls": 0, "samples": []}
    save(run / "experiment.json", report)
    try:
        info = inputs(run, "tuner", args.engine)
        info["engine_sha256"] = digest(Path(args.engine))
        for script in ("bench/engine.py", "bench/prepare.py", "bench/tune.py", *extra_scripts):
            info["runner_sha256"][script] = digest(ROOT / script)
        save(run / "inputs.json", info)
        engine = Engine(args.engine, run, info["revision"], start + args.seconds)
        require(engine.sha256 == info["engine_sha256"], "Engine changed before preparation")
        experiment = Experiment(engine, info, report)
        experiment.prepare()
        decision = evaluate(experiment)
        engine.call("inspect", "original")
        require(digest(Path(args.engine)) == info["engine_sha256"], "Engine changed during comparison")
        require(time.monotonic() <= engine.deadline, "Elapsed budget exhausted")
        report.update(decision)
    except Exception as error:
        report["error"] = str(error)
        print(f"Incomplete: {error}", file=sys.stderr)
        return None
    finally:
        report["elapsed_s"] = time.monotonic() - start
        save(run / "experiment.json", report)
        print_retention(run)
    return report


def main():
    report = run_experiment("sanguis tune", __doc__, lambda experiment: search_and_confirm(experiment.trial))
    if report is None:
        return 1
    print(f"{report['status']}: " + (f"BLOOD_JOBS={report['recommended_jobs']}"
                                   if report["recommended_jobs"] else "keep the default"))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Experiment interrupted"))
    sys.exit(main())

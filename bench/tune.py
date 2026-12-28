"""Compare default Blood workers with 2 and 4 on fresh local Sangulum forks."""

import argparse
import contextlib
from fractions import Fraction
import json
import os
import shutil
import signal
import sys
import time
import weakref
from pathlib import Path

from advisor import Advisor, MAX_CALLS, MODEL, price_cap
from baseline import allocated, engine_path, executable, inputs
from engine import ENGINE_REVISION, Engine, object_bytes, object_roots, require
from evidence import Evidence, output_parent, write_once
from prepare import PACKAGE_DIR, PROGRAM, commands, preparation_times, verify
from report import public_result, render
from workload import MAIN, ROOT, WORKLOADS, digest


WORKLOAD = WORKLOADS["tuner"]
ALTERNATIVES = (2, 4)
ROUNDS = 3
MAX_SECONDS = 80
MAX_TRIALS = 10


def print_retention(evidence, page):
    run = evidence.path
    pinned = evidence.pinned_path()
    try:
        size = allocated(pinned) + pinned.stat().st_blocks * 512
    except OSError as error:
        output = sys.stderr
        text = f"Retained evidence: {run} (allocation unavailable: {error})\n"
    else:
        output = sys.stdout
        text = (f"Retained evidence: {run} — {size} allocated bytes ({size / 2**20:.1f} MiB); "
                "shared reflink blocks may count more than once\n")
    evidence.check()
    deadline = evidence.arm()
    if page:
        write_once(sys.stdout, f"Read-only report: {run / 'public/index.html'}\n")
    write_once(output, text)
    evidence.disarm(deadline)


def meets_target(control, candidate):
    build = candidate["build_ns"] * 100 <= control["build_ns"] * 95
    cycle = candidate["build_ns"] + candidate["test_ns"] <= control["build_ns"] + control["test_ns"]
    return build and cycle


def rank_candidate(control, candidate):
    """Prefer passing pairs, then the lowest exact build ratio even if none passed."""
    candidate["meets_target"] = meets_target(control, candidate)
    return not candidate["meets_target"], Fraction(candidate["build_ns"], control["build_ns"])


def confirm(checked, finalist):
    results = []
    for index in range(ROUNDS):
        order = (None, finalist) if index % 2 else (finalist, None)
        pair = {strategy: checked(f"confirm-{index + 1}", strategy) for strategy in order}
        pair[finalist]["meets_target"] = meets_target(pair[None], pair[finalist])
        results.append(pair[finalist]["meets_target"])
    return all(results)


def search_and_confirm(trial, advisor=None):
    measurements = []

    def checked(phase, jobs):
        require(len(measurements) < MAX_TRIALS, "Trial budget exhausted")
        sample = trial(phase, jobs)
        require(sample["verified"] is True and sample["jobs"] == jobs and sample["phase"] == phase,
                "Unverified or mismatched trial")
        require(all(type(sample[k]) is int and sample[k] > 0 for k in ("build_ns", "test_ns")),
                "Missing trial timing")
        measurements.append({k: sample[k] for k in ("jobs", "build_ns", "test_ns")})
        return sample

    ranks = {}
    remaining = {f"try_{jobs}": jobs for jobs in ALTERNATIVES}
    control = checked("search", None)
    while True:
        allowed = [*remaining, *(["confirm"] if ranks else []), "stop"]
        action = (advisor.choose(allowed, measurements, MAX_TRIALS - len(measurements))
                  if advisor else allowed[0])
        require(action in allowed, "Invalid search action")
        if action == "stop":
            return {"status": "inconclusive", "recommended_jobs": None, "stopped": True}
        if action == "confirm":
            break
        jobs = remaining.pop(action)
        if ranks:
            control = checked("search", None)
        candidate = checked("search", jobs)
        ranks[jobs] = rank_candidate(control, candidate)
    finalist = min(ranks, key=ranks.get)
    confirmed = confirm(checked, finalist)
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


def trial_commands(jobs=None):
    require(jobs is None or (type(jobs) is int and jobs in ALTERNATIVES), "Unexpected worker count")
    prefix = [executable("env"), "-C", PACKAGE_DIR]
    steps = commands()
    if jobs is not None:
        steps["build"].insert(0, f"BLOOD_JOBS={jobs}")
    return {phase: [*prefix, *argv] for phase, argv in steps.items()}


def verify_original(engine, base):
    timings = preparation_times(base, *engine.streams())
    return {
        "base_id": base["id"], "duration_ns": base["duration_ns"],
        "run_id": base["run"]["run_id"], "binary_sha256": digest(binary_of(base)),
        **timings,
    }


class Experiment:
    def __init__(self, engine: Engine, info: dict, report: dict, evidence=None):
        self.engine = engine
        if evidence is None:
            evidence = Evidence()
            weakref.finalize(self, evidence.close)
            evidence.attach(engine.directory)
        self.evidence = evidence
        self.report = report
        self.original = info["files_sha256"]
        self.edited = self.original | {MAIN: info["edited_sha256"]}
        self.unbuilt = None

    def prepare(self):
        setup = [sys.executable, "-B", str(ROOT / "bench/prepare.py"), str(self.engine.directory / "input")]
        self.base = self.engine.call("prepare", "original", argv=setup)
        source_of(self.base, self.original)
        self.report["setup"] = verify_original(self.engine, self.base)
        self.report["setup"]["disk_bytes"] = object_bytes(self.base)
        self.checkpoint()

    def checkpoint(self):
        self.evidence.save("experiment.json", self.report)

    def run_step(self, sample, phase, argv):
        reply = self.engine.call("exec", sample["branch"], argv=argv)
        run = reply["run"]
        sample[phase + "_ns"] = run["duration_ns"]
        sample[phase + "_id"] = run["run_id"]
        require(run["duration_ns"] > 0, "Missing elapsed time")
        return self.engine.streams()

    def measure(self, sample, branch):
        if sample.get("fresh"):
            require(all(not any(root.iterdir()) for root in object_roots(branch)[1:]), "Nonempty fresh roots")
            shutil.copytree(self.engine.directory / "input", Path(branch["workspace_path"]) / PACKAGE_DIR)
        source = source_of(branch, self.original)
        base_source = source_of(self.base, self.original)
        original_hash = self.report["setup"]["binary_sha256"]
        if sample.get("fresh"):
            require(not os.path.lexists(source / PROGRAM), "Unexpected fresh output")
        else:
            binary = binary_of(branch)
            require(digest(binary) == original_hash and not binary.samefile(binary_of(self.base)),
                    "Fork did not inherit an independent original binary")
        require((source / MAIN).stat().st_nlink == 1 and not (source / MAIN).samefile(base_source / MAIN),
                "Shared mutable source")
        start = time.monotonic_ns()
        WORKLOAD.edit(source)
        sample["edit_ns"] = time.monotonic_ns() - start
        source_of(branch, self.edited)
        steps = trial_commands(sample["jobs"])
        verify("build", *self.run_step(sample, "build", steps["build"]))
        sample["binary_sha256"] = digest(binary_of(branch))
        require(sample["binary_sha256"] != original_hash, "Stale original binary")
        verify("test", *self.run_step(sample, "test", steps["test"]))
        verify("probe", *self.run_step(sample, "probe", steps["probe"]), edited=WORKLOAD)
        require(digest(binary_of(branch)) == sample["binary_sha256"], "Output changed after build")
        self.engine.call("inspect", sample["branch"])
        source_of(branch, self.edited)
        source_of(self.base, self.original)
        require(digest(binary_of(self.base)) == original_hash, "Prepared output mutated")

    def trial(self, phase, jobs, *, fresh=False, progress=True):
        samples = self.report["samples"]
        require(len(samples) < MAX_TRIALS, "Trial budget exhausted")
        name = f"trial-{len(samples) + 1:02}"
        sample = {"phase": phase, "branch": name, "jobs": jobs, "verified": False}
        if fresh:
            require(jobs is None, "Fresh trials use default workers")
            sample["fresh"] = True
        samples.append(sample)
        self.checkpoint()
        if fresh and self.unbuilt is None:
            self.unbuilt = self.engine.call("prepare", "unbuilt")
        branch = self.engine.call("fork", name, parent=self.unbuilt if fresh else self.base)
        sample.update(id=branch["id"], fork_ns=branch["duration_ns"], copy_mode=branch["copy_mode"])
        try:
            sample["fork_allocated_bytes"] = object_bytes(branch)
            self.measure(sample, branch)
            sample["allocated_bytes"] = object_bytes(branch)
            sample["growth_bytes"] = sample["allocated_bytes"] - sample["fork_allocated_bytes"]
        finally:
            start = time.monotonic_ns()
            if time.monotonic() < self.engine.cleanup_deadline:
                if name in self.engine.pending:
                    self.engine.call("inspect", name)
                self.engine.call("drop", name)
                require(not any(os.path.lexists(path) for path in object_roots(branch)), "Dropped roots remain")
                sample["cleanup_ns"] = time.monotonic_ns() - start
        require("cleanup_ns" in sample, "Elapsed budget exhausted")
        sample["verified"] = True
        self.checkpoint()
        if progress:
            print(f"{phase} jobs={jobs or 'default'}: build {sample['build_ns']/1e9:.3f}s, "
                  f"tests {sample['test_ns']/1e9:.3f}s", flush=True)
        return sample


def run_experiment(prog, description, evaluate=None, extra_scripts=(), *, verdict=None):
    parser = argparse.ArgumentParser(prog=prog, description=description, allow_abbrev=False)
    parser.add_argument("--engine", type=engine_path, default=os.getenv("SANGULUM_ENGINE"),
                        help="absolute engine executable (or SANGULUM_ENGINE)")
    parser.add_argument("--output", type=Path, default=Path.home() / "scratch",
                        help="existing evidence parent outside the checkout")
    parser.add_argument("--seconds", type=int, default=MAX_SECONDS, help="elapsed budget, 1–80 seconds")
    if evaluate is None:
        parser.add_argument("--json", action="store_true", help="print a redacted JSON result; progress goes to stderr")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--offline", action="store_true", help="deterministic search, no connector (default)")
        mode.add_argument("--sprite-model", metavar="PROVIDER/MODEL",
                          help="opt in to an exact catalog model via Sprites 2; zero price caps by default")
        for kind in ("prompt", "completion"):
            parser.add_argument(f"--max-{kind}-usd-per-token", type=price_cap, metavar="USD",
                                help=f"maximum USD per {kind} token; set both caps with --sprite-model")
    args = parser.parse_args()
    model = getattr(args, "sprite_model", None)
    if model is not None and not MODEL.fullmatch(model):
        parser.error("Provide a provider/model slug")
    caps = {}
    if evaluate is None:
        prompt, completion = args.max_prompt_usd_per_token, args.max_completion_usd_per_token
        if prompt is not None or completion is not None:
            if not model or prompt is None or completion is None:
                parser.error("Price caps require --sprite-model and both token limits")
            caps = {"prompt_cap": prompt, "completion_cap": completion}
    if not args.engine or not 1 <= args.seconds <= MAX_SECONDS:
        parser.error("Provide an engine executable and a budget of 1–80 seconds")
    directory = output_parent(args.output, ROOT, parser)
    as_json = getattr(args, "json", False)
    output = sys.stdout
    with contextlib.redirect_stdout(sys.stderr if as_json else output):
        report = execute_experiment(prog, args, directory, model, caps, evaluate, extra_scripts, output, verdict)
    return None if report["status"] == "incomplete" else report


def execute_experiment(prog, args, directory, model, caps, evaluate, extra_scripts, output=None, verdict=None):
    os.umask(0o077)
    start = time.monotonic()
    report = {
        "experiment": prog, "status": "incomplete", "seconds": args.seconds, "samples": [],
        "mode": "sprite" if model else "offline", "actions": [], "model_calls": 0, "model_usage": [],
        "model_limit": MAX_CALLS if model else 0, "trial_limit": MAX_TRIALS,
        "discovery_ns": 0, "model_ns": 0, "engine_target": ENGINE_REVISION,
    }
    deadline = start + args.seconds

    def compare():
        run = evidence.create(directory)
        print(f"Evidence: {run}", flush=True)
        evidence.save("experiment.json", report)
        info = inputs(run, "tuner", args.engine)
        if model:
            info.pop("invocation")
        info["engine_sha256"] = digest(Path(args.engine))
        for script in ("bench/engine.py", "bench/evidence.py", "bench/prepare.py", "bench/tune.py",
                       "bench/advisor.py", "bench/report.py", *extra_scripts):
            info["runner_sha256"][script] = digest(ROOT / script)
        evidence.save("inputs.json", info)
        engine = Engine(args.engine, run, info["revision"], deadline, evidence=evidence)
        require(engine.sha256 == info["engine_sha256"], "Engine changed before preparation")
        experiment = Experiment(engine, info, report, evidence)
        experiment.prepare()
        if evaluate is None:
            advisor = Advisor(model, report, engine.deadline, **caps) if model else None
            decision = search_and_confirm(experiment.trial, advisor)
        else:
            decision = evaluate(experiment)
        engine.call("inspect", "original")
        require(digest(Path(args.engine)) == info["engine_sha256"], "Engine changed during comparison")
        require(time.monotonic() <= deadline, "Elapsed budget exhausted")
        return decision

    def terminal():
        if getattr(args, "json", False):
            return json.dumps(public_result(report), allow_nan=False) + "\n"
        if verdict is not None and report["status"] != "incomplete":
            return verdict(report) + "\n"
        if evaluate is None and report["status"] != "incomplete":
            jobs = report["recommended_jobs"]
            return f"{report['status']}: " + (f"BLOOD_JOBS={jobs}\n" if jobs else "keep the default\n")

    def publish():
        evidence.save("experiment.json", report)
        if evaluate is None:
            evidence.page(render(report))
        print_retention(evidence, page=evaluate is None)
        return terminal()

    def recover():
        report.update(status="incomplete", error="Evidence finalization failed")
        for key in ("recommended_jobs", "finalist_jobs", "stopped"):
            report.pop(key, None)
        try:
            evidence.save("experiment.json", report)
            if evaluate is None:
                evidence.page(render(report))
        except (OSError, ValueError):
            print("Could not finalize incomplete evidence.", file=sys.stderr)
        return terminal()

    with Evidence() as evidence:
        signal.setitimer(signal.ITIMER_REAL, args.seconds)
        try:
            decision = compare()
        except (Exception, KeyboardInterrupt) as error:
            decision = dict(status="incomplete", error=str(error))
            evidence.interrupted = None
        finally:
            evidence.working = False
            signal.setitimer(signal.ITIMER_REAL, 0)
        report.update(decision, elapsed_s=time.monotonic() - start)
        evidence.finish(publish, recover, output if output is not None else sys.stdout)
    if "error" in report:
        print(f"Incomplete: {report['error']}", file=sys.stderr)
    return report


def main():
    report = run_experiment("sangulum tune", __doc__)
    return 1 if report is None else 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Experiment interrupted"))
    sys.exit(main())

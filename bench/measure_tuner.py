"""Measure fixed release-build waves in a fresh, disposable directory engine home."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

from baseline import allocated, command, engine_path, executable
from check_replay import check_dropped, unchanged_state
from engine import Engine, ROOTS, check_result, envelope, integer, invalid_number, object_roots, require, unique_fields
from measure_tiny import COUNTS, SHA, capabilities, digest, peak_overlap
from metrics import scope_snapshot
from prepare import PROGRAM, commands
from tune import save
from workload import MAIN, USAGE, WORKLOADS


TUNER = WORKLOADS["tuner"]
SETUP = Path(__file__).resolve().with_name("prepare.py")
JOB = {"job_cpu": 1, "job_memory_mib": 384, "job_disk_mib": 256}
MIB = 1 << 20


def admission_plan(args):
    """Size whole waves, separately from the engine's per-command reservations."""
    caps = {"cpu": args.cpu, "memory_mib": args.memory_mib, "disk_mib": args.disk_mib}
    widths, estimates = {}, []
    for mode, overhead, disk in (("fresh", 128, 896), ("prepared", 256, 1280)):
        widths[mode] = 0
        for width in (1, 2):
            need = {"cpu": width, "memory_mib": overhead + width * JOB["job_memory_mib"],
                    "disk_mib": width * disk}
            blocked = [key for key in caps if need[key] > caps[key]]
            if width > args.builds:
                blocked.append("builds")
            if width > args.concurrency:
                blocked.append("concurrency")
            estimates.append(dict(case=mode, width=width, **need, blocked_by=blocked))
            if not blocked:
                widths[mode] = width

    fresh, prepared = widths["fresh"], widths["prepared"]
    if args.case != "auto":
        chosen, reason = args.case, "explicit"
    elif args.objective == "first":
        chosen, reason = "fresh", "first_result"
    elif args.builds == 1:
        chosen, reason = "fresh", "single_edit"
    elif args.builds == 2 and fresh == 2:
        chosen, reason = "fresh", "one_parallel_wave"
    elif args.objective == "batch" and args.builds == 8 and fresh == 2 and prepared == 1:
        chosen, reason = "prepared", "eight_edit_crossover"
    elif not prepared or prepared < fresh:
        chosen, reason = "fresh", "fresh_only" if not prepared else "wider_fresh"
    else:
        chosen, reason = "prepared", "amortize_setup"
    width = widths[chosen]
    return {"requested_case": args.case, "requested_concurrency": args.concurrency, "objective": args.objective,
            "caps": caps, "estimates": estimates, "widths": widths, "chosen_case": chosen if width else None,
            "width": width, "reason": reason if width else "insufficient_capacity",
            "policy": {"workers": width, **caps, **JOB} if width else None, "checks": []}


def check_limits(data, policy, disk_mib, *, clearing=False, full=True):
    """Validate an idle v1 snapshot. Only the clear receipt may lack a measurement."""
    require(all(data.get(k) is None for k in ("run", "work", "vm")), "Unexpected work in limits reply")
    require(data["enabled"] is (policy is not None), "Unexpected limits state")
    for key in ("active_slots", "reserved_cpu", "reserved_memory_mib", "reserved_disk_mib"):
        require(integer(data[key]) and data[key] == 0, f"Expected idle limits: {key}")
    used = data["observed_bytes"]
    require((clearing and policy is None and used is None) or (integer(used) and used <= disk_mib * MIB),
            "Invalid or over-budget observed_bytes")
    width = data["available_width"]
    if policy is None:
        require(data["policy"] is None and width is None, "Invalid disabled limits")
        return
    require(used > 0, "Enabled limits require positive observed_bytes")
    actual = data["policy"]
    require(isinstance(actual, dict) and all(integer(actual.get(k)) and actual[k] == v for k, v in policy.items()),
            "Wrong limits policy")
    remaining = disk_mib - (used + MIB - 1) // MIB
    expected = min(policy["workers"], policy["cpu"] // policy["job_cpu"],
                   policy["memory_mib"] // policy["job_memory_mib"], remaining // policy["job_disk_mib"])
    require(integer(width) and width == expected and (not full or width == policy["workers"]),
            "Inconsistent or insufficient available_width")


def decode(text):
    return json.loads(text, object_pairs_hook=unique_fields, parse_constant=invalid_number)


def scope_counters():
    """Keep the release benchmark's original required fields and optional reclaim count."""
    return scope_snapshot(partial=False)[1]


def verify(phase, stdout, stderr, edited=None):
    if phase == "build":
        require(decode(stdout)["ok"] is True, "Release build failed")
    elif phase == "test":
        data = decode(stdout)
        TUNER.verify_tests(stdout)
        require(data["requested_engine"] == "release" and all(integer(data[k]) for k in (
            "exit_code", "picked", "executed", "passed", "failed", "skipped", "refused", "cached", "omitted"
        )) and all(
            c["cached"] is False and c["engine"] == c["observation"]["engine"] == "release"
            and c["observation"]["stop"] == "Complete" and integer(c["observation"]["ran"])
            and c["observation"]["ran"] == 1
            for c in data["choices"]), "Expected uncached native executions")
    else:
        (edited or TUNER).verify_output(stdout, stderr, edited=edited is not None)


def product(folder):
    path = folder / PROGRAM
    require(path.is_file() and path.resolve() == path and path.stat().st_nlink == 1 and os.access(path, os.X_OK),
            "Expected an independent release executable")
    return digest(path)


def check_run(obj):
    check_result(obj, 0, 0, None)
    run = obj["run"]
    require(0 < run["started_at_ns"] < run["finished_at_ns"] and 0 < run["duration_ns"] <= obj["duration_ns"]
            and run["launch_failed"] is False and run["changes_error"] == run["evidence_error"] == "",
            "Incomplete execution evidence")
    if obj["operation"] == "exec":
        require(run["input_id"] == run["run_id"] and SHA.fullmatch(run["workspace_sha256"])
                and SHA.fullmatch(run["output_sha256"]), "Missing execution input or output evidence")


def collect(call, label, expected, *options):
    keys = sorted(expected)
    require(keys and len(keys) == len(set(keys)) and all(keys), "Invalid disposal set")

    def matches(values):
        return isinstance(values, list) and sorted(values) == keys

    preview = call("preview-" + label, "gc", "--dry-run", *options)
    require(preview["dry_run"] is True and preview["collected"] == [] and matches(preview["candidates"]),
            "Unexpected GC candidates")
    done = call("collect-" + label, "gc", "--collect", *options)
    require(done["dry_run"] is False and matches(done["candidates"]) and matches(done["collected"]),
            "Collection did not match preview")


def check_wave(samples, builds):
    for key in ("source_sha256", "binary_sha256", "help_sha256"):
        require(len({s[key] for s in samples}) == len(samples), f"Duplicate {key}")
    overlap = peak_overlap([(r["started_at_ns"], r["finished_at_ns"]) for r in builds])
    require(overlap > 0 and (len(builds) == 1 or overlap > 1), "Build commands did not overlap")
    return overlap


class Benchmark:
    def __init__(self, args, directory):
        self.args, self.directory = args, directory
        self.start, self.cpu = time.monotonic_ns(), time.process_time_ns()
        self.deadline = self.start + args.seconds * 10**9
        self.lock = threading.Lock()
        self.failure = None
        self.events = []
        self.result = {"status": "incomplete", "backend": "directory", "case": args.case,
                       "disposal": args.disposal, "builds": args.builds, "concurrency": args.concurrency,
                       "seconds": args.seconds, "jobs": 1, "samples": [], "waves": [],
                       "limits": ["One observation; host contention and page cache uncontrolled.",
                                  "Controller and wait4 CLI CPU exclude separate Git checks and unwaited children.",
                                  "Optional scope counters include startup and cache. Peak is not a delta.",
                                  "Engine block samples can miss peaks and count shared extents more than once."]}
        self.admission = None
        if getattr(args, "cpu", None) is not None:
            self.admission = admission_plan(args)
            self.result.update(admission=self.admission, case=self.admission["chosen_case"],
                               concurrency=self.admission["width"], verified_builds_per_second=None)
            self.result["limits"].append("Trusted release estimates only; use external hard limits for enforcement.")

    def elapsed(self):
        return time.monotonic_ns() - self.start

    def remaining(self):
        if self.failure:
            raise RuntimeError("Another operation failed") from self.failure
        left = self.deadline - time.monotonic_ns()
        if left <= 0:
            raise TimeoutError("Case deadline exhausted")
        return left / 1e9

    def inputs(self):
        args = self.args

        def git(*options):
            return subprocess.check_output(["git", "--no-replace-objects", *options], cwd=args.source,
                                           env=self.engine.env, timeout=self.remaining())

        require(Path(os.fsdecode(git("rev-parse", "--show-toplevel")).rstrip("\n")) == args.source
                and git("rev-parse", "HEAD").decode().strip() == args.rev
                and not git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"),
                "Expected a clean source root at the declared commit")
        require(not git("ls-tree", "--name-only", args.rev, "--", "program"), "Committed build output")
        require(all((args.source / f).resolve() == args.source / f for f in TUNER.files), "Linked source")
        files = {f: hashlib.sha256(git("show", f"{args.rev}:{f}")).hexdigest() for f in TUNER.files}
        require(files == TUNER.hashes(args.source), "Checkout differs from committed workload")
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            archive = Path(tmp) / "source.tar"
            git("archive", "--format=tar", "-o", str(archive), args.rev)
            return {"rev": args.rev, "archive_sha256": digest(archive), "files_sha256": files,
                    "engine_sha256": digest(Path(args.engine)), "driver_sha256": digest(Path(__file__)),
                    "setup_sha256": digest(SETUP), "blood_sha256": digest(Path(executable("blood"))),
                    "cc_sha256": digest(Path(self.engine.env["BLOOD_CC"]))}

    def call(self, label, op, *options, argv=None, name="control"):
        require(digest(Path(self.args.engine)) == self.args.engine_sha256, "Engine executable changed")
        cli = [self.args.engine, op, *options]
        if op not in ("list", "gc", "limits"):
            cli.extend(["--backend", "directory"])
        cli.append("--json")
        if argv:
            cli.extend(["--", *argv])
        home = self.directory / "home" / name
        home.mkdir(exist_ok=True)
        start = self.elapsed()
        raw = command(cli, self.directory, self.engine.env | {"HOME": str(home)}, self.remaining())
        metrics = ("exit", "timed_out", "user_s", "system_s", "peak_rss_kib")
        event = {"label": label, "start_ns": start, "end_ns": self.elapsed(), **{k: raw[k] for k in metrics}}
        self.events.append(event)
        save(self.directory / f"{label}.json", event | {k: raw[k] for k in ("argv", "stdout", "stderr")})
        if raw["timed_out"]:
            raise TimeoutError(f"{label} timed out")
        data = envelope(raw["stdout"], op, raw["exit"])
        require(data["ok"], f"{label} exited {raw['exit']}")
        if op in ("prepare", "fork", "exec", "inspect", "drop"):
            require(integer(data["duration_ns"]) and 0 < data["duration_ns"] <= event["end_ns"] - start,
                    "Invalid CLI operation timing")
        self.remaining()
        return data

    def limits(self, stage, *options, enabled=True, full=True):
        label = "limits-" + stage
        data = self.call(label, "limits", *options)
        plan = self.admission
        check_limits(data, plan["policy"] if enabled else None, plan["caps"]["disk_mib"],
                     clearing=stage == "clear", full=full)
        fields = ("enabled", "active_slots", "reserved_cpu", "reserved_memory_mib",
                  "reserved_disk_mib", "observed_bytes", "available_width")
        plan["checks"].append({"label": label, **{k: data[k] for k in fields}})

    def enable_limits(self):
        options = []
        for key, value in self.admission["policy"].items():
            options.extend(["--" + key.replace("_", "-"), str(value)])
        self.limits("set", "--set", *options)
        self.limits("ready")
        save(self.directory / "result.json", self.result)

    def operation(self, phase, op, name, *options, parent=None, argv=None):
        obj = self.call(f"{phase}-{name}", op, *options, name=name, argv=argv)
        require(obj["name"] == name and isinstance(obj["id"], str) and obj["id"]
                and obj["backend"] == "directory" and obj["vm"] is obj["work"] is None
                and obj["source_mode"] == "git_archive" and obj["archive_sha256"] == self.info["archive_sha256"],
                f"Wrong object, input or shared work for {name}")
        with self.lock:
            engine = self.engine
            old = engine.objects.get(name, {}).get("runs", [])
            require(obj["runs"][:len(old)] == old and (not obj["runs"] or obj["run"] == obj["runs"][-1]),
                    "Inconsistent run evidence")
            engine.sequence += 1
            engine.validate_object(obj, name, op, parent, argv)
            if not argv:
                return obj
            check_run(obj)
            run = obj["run"]
            streams = engine.streams()
            for key, text in zip(("stdout", "stderr"), streams, strict=True):
                require(hashlib.sha256(text.encode()).hexdigest() == run[key + "_sha256"], "Log digest mismatch")
            return (obj, *streams)

    def prepare(self, name):
        options = ("--source", str(self.args.source), "--rev", self.args.rev, "--name", name)
        if self.result["case"] == "fresh":
            base = self.operation("import", "prepare", name, *options)
            require(not os.path.lexists(Path(base["workspace_path"]) / PROGRAM), "Unexpected original program")
        else:
            base, out, err = self.operation("seed", "prepare", name, *options,
                                            argv=[sys.executable, "-B", str(SETUP), "--in-place"])
            require(not err, "Unexpected setup diagnostic")
            seed = {"binary_sha256": product(Path(base["workspace_path"])), "tests": len(TUNER.tests)}
            for (phase, argv), line in zip(commands().items(), out.splitlines(), strict=True):
                step = decode(line)
                require(step["phase"] == phase and step["argv"] == argv and integer(step["exit"]) and step["exit"] == 0
                        and step["timed_out"] is False and integer(step["elapsed_ns"]) and step["elapsed_ns"] > 0
                        and all(step["env"][k] == base["env"][k] for k in ROOTS), "Invalid seed execution")
                verify(phase, step["stdout"], step["stderr"])
                seed[phase + "_ns"] = step["elapsed_ns"]
            require(sum(seed[k + "_ns"] for k in commands()) <= base["run"]["duration_ns"], "Invalid seed timing")
            self.result["seed"] = seed
        require(TUNER.hashes(Path(base["workspace_path"])) == self.info["files_sha256"], "Wrong seed sources")
        return base, unchanged_state(base)

    def fork(self, index):
        base, _ = self.bases[0 if self.result["case"] == "prepared" else index - 1]
        name = f"trial-{index}"
        obj = self.operation("fork", "fork", name, base["name"], "--name", name, parent=base)
        folder = Path(obj["workspace_path"])
        require(all(not p.is_symlink() and (p.is_dir() or p.stat().st_nlink == 1)
                    for root in object_roots(obj) for p in root.rglob("*")), "Linked mutable input")
        require(TUNER.hashes(folder) == self.info["files_sha256"], "Wrong fork sources")
        if self.result["case"] == "prepared":
            require(product(folder) == self.result["seed"]["binary_sha256"], "Wrong inherited executable")
        else:
            require(not os.path.lexists(folder / PROGRAM), "Unexpected executable")
        return obj

    def trial(self, index, branch):
        name, folder = branch["name"], Path(branch["workspace_path"])
        job = replace(TUNER, after=f"Sanguis Build Run{index:02d}", edited="Sanguis Build Run%02d" % index + USAGE)
        expected = (folder / MAIN).read_bytes().replace(job.before.encode(), job.after.encode())
        files = self.info["files_sha256"] | {MAIN: hashlib.sha256(expected).hexdigest()}
        start = self.elapsed()
        job.edit(folder)
        edit_ns = self.elapsed() - start
        sample = {"branch": name, "id": branch["id"], "fork_ns": branch["duration_ns"],
                  "copy_mode": branch["copy_mode"], "edit_ns": edit_ns, "source_sha256": files[MAIN]}
        require(job.hashes(folder) == files, "Unexpected edit")
        for phase, argv in commands().items():
            obj, out, err = self.operation(phase, "exec", name, name, argv=argv)
            verify(phase, out, err, job)
            run = obj["run"]
            sample[phase + "_ns"] = run["duration_ns"]
            sample[phase + "_id"] = run["run_id"]
            if phase == "build":
                sample["binary_sha256"] = product(folder)
                require(sample["binary_sha256"] != self.result.get("seed", {}).get("binary_sha256"), "Stale seed")
            elif phase == "test":
                sample["tests"] = len(job.tests)
            else:
                sample["help_sha256"] = run["stdout_sha256"]
        self.operation("inspect", "inspect", name, name)
        require(job.hashes(folder) == files and product(folder) == sample["binary_sha256"], "Trial changed")
        sample["checked_ns"] = self.elapsed()
        return sample

    def dispose(self, wave, pending):
        start = self.elapsed()
        ids = []
        for sample in pending:
            obj = self.engine.objects[sample["branch"]]
            folder = Path(obj["workspace_path"])
            verified = [sample[k] for k in ("build_id", "test_id", "probe_id")]
            require(obj["run_ids"] == verified and product(folder) == sample["binary_sha256"]
                    and TUNER.hashes(folder) == self.info["files_sha256"] | {MAIN: sample["source_sha256"]},
                    "Verified trial changed before disposal")
            ids.extend(verified)
        for sample in pending:
            name = sample["branch"]
            drop = self.call("drop-" + name, "drop", name)
            obj = self.engine.objects[name]
            require(drop["name"] == name and drop["id"] == sample["id"] and drop["state"] == "dropped"
                    and drop["backend"] == "directory" and drop["run_ids"] == obj["run_ids"]
                    and drop["runs"] == obj["runs"] and drop["run"] == obj["run"],
                    "Wrong branch dropped")
            check_dropped(obj)
        wave["dropped_bytes"] = allocated(self.engine.home)
        collect(self.call, f"wave-{wave['index']}", ids)
        wave.update(collected_bytes=allocated(self.engine.home), disposal_ns=self.elapsed() - start)
        pending.clear()

    def workload(self):
        def parallel(fn, *items):
            def attempt(*args):
                self.remaining()
                try:
                    return fn(*args)
                except Exception as error:
                    with self.lock:
                        self.failure = self.failure or error
                    raise

            return list(pool.map(attempt, *items))

        args, result = self.args, self.result
        ids = range(1, args.builds + 1)
        width = result["concurrency"]
        names = ["original"] if result["case"] == "prepared" else [f"base-{i}" for i in ids]
        pending = []
        with ThreadPoolExecutor(max_workers=width) as pool:
            self.bases = parallel(self.prepare, names)
            result.update(ready_bytes=allocated(self.engine.home), ready_ns=self.elapsed())
            for offset in range(0, args.builds, width):
                indices = ids[offset:offset + width]
                wave = {"index": len(result["waves"]) + 1, "start_ns": self.elapsed()}
                result["waves"].append(wave)
                if self.admission:
                    self.limits(f"wave-{wave['index']}-before")
                forks = parallel(self.fork, indices)
                samples = parallel(self.trial, indices, forks)
                result["samples"].extend(samples)
                pending.extend(samples)
                builds = [self.engine.runs[s["build_id"]] for s in samples]
                wave["build_overlap"] = check_wave(result["samples"], builds)
                for base, state in self.bases:
                    require(unchanged_state(base) == state, "Seed changed")
                wave.update(checked_ns=self.elapsed(), checked_bytes=allocated(self.engine.home))
                result["first_checked_ns"] = min(s["checked_ns"] for s in result["samples"])
                save(self.directory / "result.json", result)
                if self.admission:
                    self.limits(f"wave-{wave['index']}-checked", full=False)
                if args.disposal == "wave" or indices[-1] == args.builds:
                    self.dispose(wave, pending)
        for base, state in self.bases:
            name = base["name"]
            self.operation("inspect", "inspect", name, name)
            require(unchanged_state(base) == state, "Seed changed before expiry")
            collect(self.call, name, [base["id"]], "--expire", name)
            check_dropped(base)
        require(self.call("remaining", "list")["objects"] == [], "Nonempty inventory")
        gc = self.call("pending", "gc", "--dry-run")
        require(gc["dry_run"] is True and gc["candidates"] == gc["collected"] == [], "Pending collection")
        result["retained_bytes"] = allocated(self.engine.home)

    def run(self):
        path = self.directory / "result.json"
        save(path, self.result)
        before = scope_counters()
        try:
            args = self.args
            if self.admission:
                require(self.admission["width"], "Insufficient capacity for the requested case")
            self.engine = Engine(args.engine, self.directory, args.rev, self.deadline / 1e9)
            require(self.engine.sha256 == args.engine_sha256, "Engine executable changed")
            self.engine.env.update(BLOOD_JOBS="1", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
            self.info = self.inputs()
            save(self.directory / "inputs.json", self.info)
            if self.admission:
                self.limits("before", enabled=False)
            capabilities(self.call("capabilities", "capabilities"), "directory")
            if self.admission:
                self.enable_limits()
            self.workload()
            require(self.inputs() == self.info, "Benchmark inputs changed")
            if self.admission:
                self.limits("final")
                self.limits("clear", "--clear", enabled=False)
                self.limits("disabled", enabled=False)
                self.result["retained_bytes"] = allocated(self.engine.home)
        except Exception as error:
            cause = self.failure or error
            self.result["error"] = f"{type(cause).__name__}: {cause}"
        after = scope_counters() if before else None
        self.result.update(elapsed_ns=self.elapsed(), controller_cpu_ns=time.process_time_ns() - self.cpu,
                           cli_cpu_s=sum(e["user_s"] + e["system_s"] for e in self.events),
                           scope_before=before, scope_after=after, events=sorted(self.events, key=lambda e: e["start_ns"]))
        if "error" not in self.result:
            if self.result["elapsed_ns"] >= self.args.seconds * 10**9:
                self.result["error"] = "Case deadline exhausted"
            else:
                self.result["status"] = "complete"
        if self.admission:
            observations = (c["observed_bytes"] for c in self.admission["checks"] if c["observed_bytes"] is not None)
            self.result.update(scope_cpu_s=(after["cpu_usec"] - before["cpu_usec"]) / 1e6 if after else None,
                               peak_including_cache_bytes=after["peak_including_cache_bytes"] if after else None,
                               max_observed_bytes=max(observations, default=None))
            if self.result["status"] == "complete":
                self.result["verified_builds_per_second"] = len(self.result["samples"]) * 1e9 / self.result["elapsed_ns"]
        save(path, self.result)
        return self.result["status"]


def budget_number(value):
    if not re.fullmatch("[1-9][0-9]{0,9}", value):
        raise argparse.ArgumentTypeError("expected a positive decimal integer without leading zeros")
    return int(value)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--engine", type=engine_path, required=True)
    parser.add_argument("--engine-sha256", required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--rev", required=True)
    parser.add_argument("--case", choices=("fresh", "prepared", "auto"), required=True)
    parser.add_argument("--objective", choices=("first", "batch"), help="auto selection goal (default: batch)")
    parser.add_argument("--cpu", type=budget_number, help="project CPU units for wave disposal")
    parser.add_argument("--memory-mib", type=budget_number, help="project memory budget in MiB")
    parser.add_argument("--disk-mib", type=budget_number, help="project disk budget in MiB")
    parser.add_argument("--disposal", choices=("end", "wave"), required=True,
                        help="retire verified disposable successes at batch end or after each wave")
    parser.add_argument("--builds", type=int, choices=COUNTS, required=True)
    parser.add_argument("--concurrency", type=int, choices=range(1, 5), default=2,
                        help="upper bound on clients (default 2; budgeted cases use at most 2)")
    parser.add_argument("--seconds", type=int, default=80)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    budgets = (args.cpu, args.memory_mib, args.disk_mib)
    flags = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if flags.count("--case") > 1:
        parser.error("Choose only one case")
    if args.case == "auto" or any(budgets) or args.objective:
        if len(set(flags)) != len(flags):
            parser.error("Do not repeat options for budgeted runs")
        if not all(budgets) or args.disposal != "wave":
            parser.error("Budgets require --cpu, --memory-mib, --disk-mib and --disposal wave")
        if args.cpu > 65536 or max(args.memory_mib, args.disk_mib) > 1 << 30:
            parser.error("Maximum budget: 65536 CPU units and 1073741824 MiB each of memory and disk")
        if args.case == "auto":
            args.objective = args.objective or "batch"
        elif args.objective:
            parser.error("--objective requires --case auto")
    else:
        args.concurrency = min(args.builds, args.concurrency)
    if not SHA.fullmatch(args.engine_sha256) or not re.fullmatch("[0-9a-f]{40}", args.rev):
        parser.error("Expected lowercase engine SHA-256 and full Git commit ID")
    if not 1 <= args.seconds <= 80:
        parser.error("Expected 1–80 seconds")
    if any(not p.is_dir() or p.resolve() != p for p in (args.source, args.output)):
        parser.error("Expected absolute canonical source and output directories")
    if any((p / ".git").exists() for p in (args.output, *args.output.parents)):
        parser.error("Choose an evidence parent outside repositories")
    return args


def main():
    args = parse_args(sys.argv[1:])
    os.umask(0o077)
    directory = Path(tempfile.mkdtemp(prefix="tuner.", dir=args.output))
    print(f"Evidence: {directory}", file=sys.stderr, flush=True)
    status = Benchmark(args, directory).run()
    print(status)
    return int(status != "complete")


if __name__ == "__main__":
    sys.exit(main())

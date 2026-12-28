"""Measure a fixed external Cargo workload with serial, independently bounded directory operations."""

import argparse
import hashlib
import json
import os
import resource
import shutil
import subprocess
import sys
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(HERE))

import antt
from antt_case import IDENTITY, POLICY, SHA, check_engine
from engine import ENGINE_REVISION, integer, require


FILES = ("measure_antt.py", "antt_case.py", "antt.py", "sangulum_diagnostics.rs",
         "engine.py", "baseline.py", "workload.py")
SCOPE = ["systemd-run", "--user", "--scope", "--quiet", "-p", "RuntimeMaxSec=90s",
         "-p", "TimeoutStopSec=3s", "-p", "MemoryMax=6G", "-p", "MemorySwapMax=0",
         "-p", "CPUQuota=400%", "-p", "TasksMax=300", "--", "taskset", "-c", "0-3"]
ENV = dict(HOME="/work/home", PATH="/opt/rust/bin:/usr/bin:/bin", LC_ALL="C", TZ="UTC",
           GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_OPTIONAL_LOCKS="0")
SECOND = 10**9
TOTALS = {
    "capabilities_ns", "limits_ns", "prepare_ns", "fork_ns", "inspect_ns", "exec_ns", "drop_ns", "gc_ns", "list_ns",
    "seed_cargo_ns", "build_cargo_ns", "verify_cargo_ns", "edit_ns", "probe_ns", "disposal_ns",
    "alias_groups", "alias_copied_bytes", "alias_elapsed_ns",
}


def plan(case, builds):
    yield "setup", 0
    if case == "prepared":
        yield "seed", 0
    for index in range(builds):
        for phase in ("fork", "build", "verify"):
            yield phase, index
    yield "finish", builds


def scoped():
    """Run outside the mount namespace to check the actual cgroup and account for its children."""
    spec = antt.decode(sys.stdin.read())
    line, = Path("/proc/self/cgroup").read_text().splitlines()
    group = Path("/sys/fs/cgroup") / line[4:]
    limits = {"cpu.max": "400000 100000", "memory.max": str(6 << 30), "memory.swap.max": "0", "pids.max": "300"}
    if not (line.startswith("0::/") and group.name.startswith("run-") and group.suffix == ".scope"
            and os.sched_getaffinity(0) == set(range(4)) and
            all((group / name).read_text().strip() == value for name, value in limits.items())):
        raise ValueError("Unexpected scope")
    output = Path(spec["output"])
    binaries = output / "bin"
    require(list(binaries.iterdir()) == [binaries / "engine"], "Unexpected sandbox tools")
    check_engine(binaries / "engine", spec["request"]["ledger"]["engine_sha256"])
    cmd = [spec["bwrap"], "--unshare-all", "--die-with-parent", "--new-session", "--ro-bind", spec["linux"], "/",
           "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--ro-bind", spec["vendor"], "/vendor",
           "--ro-bind", spec["rattle"], "/source", "--ro-bind", str(binaries), "/engine",
           "--bind", str(output / "work"), "/work", "--ro-bind", str(output / "driver"), "/work/driver", "--clearenv"]
    for key, value in ENV.items():
        cmd.extend(["--setenv", key, value])
    cmd.extend(["--chdir", "/work", "--", "python3", "-B", "/work/driver/antt_case.py"])
    remaining = (spec["request"]["deadline"] - time.monotonic_ns()) / SECOND
    if remaining <= 0:
        raise TimeoutError("Scope deadline")
    proc = subprocess.run(cmd, input=json.dumps(spec["request"]).encode(), stdout=subprocess.PIPE, timeout=remaining)
    cpu = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
    events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
    record = dict(scope=line, cpu_us=int(cpu["usage_usec"]), peak_bytes=int((group / "memory.peak").read_text()),
                  rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                  exit=proc.returncode, oom=int(events["oom_kill"]))
    print(json.dumps(dict(metrics=record, ledger=antt.decode(proc.stdout) if proc.stdout else None)))
    return int(proc.returncode != 0 or record["oom"] != 0)


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("x") as stream:
        json.dump(data, stream, indent=2)
    tmp.replace(path)


def launch(args, request):
    output = args.output
    spec = {key: str(getattr(args, key)) for key in ("output", "linux", "vendor", "rattle", "bwrap")}
    check_engine(args.bin_dir / "engine", args.engine_sha256)
    if hashes(args) != request["ledger"]["driver_sha256"]:
        raise ValueError("Driver or sandbox executable changed")
    cmd = [*SCOPE, sys.executable, "-IB", str(output / "driver/measure_antt.py"), "scope"]
    with (output / "diagnostics").open("ab") as err:
        timeout = (request["deadline"] - time.monotonic_ns()) / SECOND
        if timeout <= 0:
            raise TimeoutError("Stage deadline")
        proc = subprocess.run(cmd, input=json.dumps(spec | {"request": request}).encode(),
                              stdout=subprocess.PIPE, stderr=err, timeout=timeout)
    reply = antt.decode(proc.stdout)
    return proc.returncode, reply["metrics"], reply["ledger"]


def hashes(args):
    directory = args.output / "driver"
    require({p.name for p in directory.iterdir()} == set(FILES), "Unexpected driver files")
    paths = [antt.regular(directory / name) for name in FILES]
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths} | {
        "bubblewrap": hashlib.sha256(args.bwrap.read_bytes()).hexdigest()}


def initialize(args):
    out = args.output
    for path in (args.linux, args.vendor, args.rattle, args.bin_dir, HERE.parent):
        if not path.is_dir() or path.resolve(strict=True) != path or out.is_relative_to(path):
            raise ValueError("Expected separate absolute input directories")
    if out.resolve() != out:
        raise ValueError("Expected a new absolute output path")
    if not (args.bwrap.resolve(strict=True) == args.bwrap and args.bwrap.is_file() and os.access(args.bwrap, os.X_OK)):
        raise ValueError("Expected an absolute bubblewrap executable")
    engine = args.bin_dir / "engine"
    check_engine(engine, args.engine_sha256)
    out.mkdir(mode=0o700)
    for folder in ("bin", "driver", "work", "work/tmp", "work/home", "work/logs", "work/state", "work/driver"):
        (out / folder).mkdir(mode=0o700)
    staged = out / "bin/engine"
    shutil.copyfile(engine, staged)
    staged.chmod(0o500)
    check_engine(staged, args.engine_sha256)
    for name in FILES:
        shutil.copyfile(HERE / name, out / "driver" / name)
    return hashes(args)


def check_stage(previous, update, phase, index, started):
    require(isinstance(update, dict) and all(previous[k] == update[k] for k in (
        "start", "case", "builds", "driver_sha256", "engine_sha256")), "Missing or mismatched stage")
    require(all(integer(update[k]) for k in ("start", "builds", "sequence", "index", "checked", "disk", "rss"))
            and update["sequence"] > previous["sequence"] and update["phase"] == phase and update["index"] == index
            and update["clean"] is (phase == "finish") and update["checked"] == index + (phase == "verify")
            and "failure" not in update, "Inconsistent stage ledger")
    inputs = update["inputs"]
    require(inputs["engine_target"] == ENGINE_REVISION and inputs["engine_sha256"] == previous["engine_sha256"]
            and (phase == "setup" or inputs == previous["inputs"]), "Changed inputs")
    totals = update["totals"]
    require(isinstance(totals, dict) and previous["totals"].keys() <= totals.keys() <= TOTALS
            and all(integer(v) and v >= previous["totals"].get(k, 0) for k, v in totals.items())
            and totals["limits_ns"] > previous["totals"].get("limits_ns", 0)
            and 0 < update["disk"] <= POLICY["disk_mib"] << 20 and update["disk"] >= previous["disk"]
            and update["rss"] >= previous["rss"], "Invalid accounting")
    require(isinstance(update["objects"], dict) and isinstance(update["used"], dict)
            and update["used"].keys() == previous["used"].keys(), "Invalid history")
    for key, old in previous["used"].items():
        entries = update["used"][key]
        require(isinstance(entries, list) and entries[:len(old)] == old and len(set(entries)) == len(entries),
                "Changed writer history")
    for name, old in previous["objects"].items():
        obj = update["objects"][name]
        require(all(obj[k] == old[k] for k in IDENTITY) and obj["runs"][:len(old["runs"])] == old["runs"],
                "Changed object history")
    for key in ("seed_products", "base_sha256"):
        if key in previous:
            require(update[key] == previous[key], "Changed base evidence")
    samples = update["samples"]
    require(isinstance(samples, list) and len(samples) == index + (phase in ("build", "verify"))
            and samples[:index] == previous["samples"][:index], "Changed samples")
    if phase in ("fork", "build", "verify"):
        obj = update["objects"][f"edit-{index}"]
        count = {"fork": 0, "build": 1, "verify": 2}[phase]
        require(len(obj["runs"]) == count and obj["run_ids"] == [run["run_id"] for run in obj["runs"]]
                and all(run["input_id"] == run["run_id"] and run["result"] == "success" for run in obj["runs"]),
                "Missing execution receipts")
    if phase in ("build", "verify"):
        sample = samples[index]
        products = sample["products"]
        require(isinstance(products, dict) and set(products) == set(antt.TARGETS) and SHA.fullmatch(sample["lexer_sha256"])
                and all(SHA.fullmatch(p["sha256"]) for p in products.values())
                and integer(sample["fresh_dependencies"]) and sample["fresh_dependencies"] <= 12,
                "Invalid build sample")
        if phase == "verify":
            expected = hashlib.sha256(antt.expected(index).encode()).hexdigest()
            require(sample == previous["samples"][index] | {"observer_sha256": expected}, "Changed verified product")
        else:
            require("observer_sha256" not in sample, "Premature observer")
    first = update["first_checked_ns"]
    if phase == "verify" and index == 0:
        require(integer(first) and started < update["start"] + first <= time.monotonic_ns(), "Invalid first check")
    else:
        require((first is None or integer(first)) and first == previous["first_checked_ns"], "Changed first check")


def run(args):
    start = time.monotonic_ns()
    cpu = time.process_time_ns()
    deadline = start + args.seconds * SECOND
    ledger = dict(start=start, case=args.case, builds=args.builds, objects={}, samples=[], totals={},
                  used=dict(ids=[], roots=[], logs=[]), sequence=0, disk=0, rss=0, first_checked_ns=None,
                  engine_sha256=args.engine_sha256, checked=0, clean=False)
    scopes = []
    result = dict(status="incomplete", case=args.case, builds=args.builds, seconds=args.seconds,
                  operation_seconds=args.operation_seconds, verified_builds_per_second=None)
    out = args.output
    ledger["driver_sha256"] = initialize(args)
    result["stages_ns"] = {"initialize": time.monotonic_ns() - start}
    save(out / "result.json", result)
    try:
        for phase, index in plan(args.case, args.builds):
            update = None
            now = time.monotonic_ns()
            stop = min(deadline, now + args.operation_seconds * SECOND)
            if now >= stop:
                raise TimeoutError("Case deadline")
            save(out / "ledger.json", dict(ledger=ledger, scopes=scopes, pending=[phase, index]))
            code, metrics, update = launch(args, dict(phase=phase, index=index, deadline=stop, ledger=ledger))
            elapsed = time.monotonic_ns() - now
            stages = result["stages_ns"]
            stages[phase] = stages.get(phase, 0) + elapsed
            require(isinstance(metrics["scope"], str) and metrics["scope"]
                    and metrics["scope"] not in {s["scope"] for s in scopes}
                    and all(integer(metrics[k]) and metrics[k] > 0 for k in ("cpu_us", "peak_bytes", "rss_kib"))
                    and integer(metrics["oom"]) and type(metrics["exit"]) is int and type(code) is int,
                    "Invalid scope receipt")
            scopes.append(metrics | dict(phase=phase, index=index, elapsed_ns=elapsed))
            check_stage(ledger, update, phase, index, now)
            if time.monotonic_ns() >= stop:
                raise TimeoutError("Stage deadline")
            if code or metrics["exit"] or metrics["oom"]:
                if phase == "verify" and update.get("disposing") == f"edit-{index}" and not metrics["oom"]:
                    ledger = update
                raise ValueError("Incomplete stage")
            require("disposing" not in update, "Incomplete disposal")
            ledger = update
        if not (ledger["clean"] and ledger["checked"] == len(ledger["samples"]) == args.builds
                and 0 < ledger["first_checked_ns"] <= time.monotonic_ns() - start
                and len({s["observer_sha256"] for s in ledger["samples"]}) == args.builds):
            raise ValueError("Incomplete case")
        check_engine(args.bin_dir / "engine", args.engine_sha256)
        check_engine(out / "bin/engine", args.engine_sha256)
        result["status"] = "complete"
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        ledger["failure"] = dict(phase=phase, index=index, reason=type(error).__name__, detail=str(error))
        if update is not None and update is not ledger:
            ledger["failure"]["unverified_stage"] = update
    finally:
        save(out / "ledger.json", dict(ledger=ledger, scopes=scopes))
        elapsed = time.monotonic_ns() - start
        if start + elapsed >= deadline:
            result["status"] = "incomplete"
        result.update(elapsed_ns=elapsed, first_checked_ns=ledger["first_checked_ns"], checked=ledger["checked"],
                      cleanup_verified=ledger["clean"], cpu_s=(time.process_time_ns() - cpu) / SECOND
                      + sum(s["cpu_us"] for s in scopes) / 1e6,
                      peak_including_cache_bytes=max((s["peak_bytes"] for s in scopes), default=None),
                      peak_rss_kib=max(ledger["rss"], resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                                       *(s["rss_kib"] for s in scopes)),
                      max_observed_bytes=ledger["disk"], totals=ledger["totals"])
        if result["status"] == "complete":
            result["verified_builds_per_second"] = args.builds * SECOND / elapsed
        save(out / "result.json", result)
    return result


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for option in ("linux", "rattle", "vendor", "bin-dir", "bwrap", "output"):
        parser.add_argument("--" + option, type=Path, required=True)
    parser.add_argument("--engine-sha256", required=True, help="expected lowercase SHA-256 of BIN_DIR/engine")
    parser.add_argument("--case", choices=("fresh", "prepared"), required=True)
    parser.add_argument("--builds", type=int, choices=(1, 2, 4, 8), required=True)
    parser.add_argument("--operation-seconds", type=int, default=85)
    parser.add_argument("--seconds", type=int, required=True)
    args = parser.parse_args(argv)
    if not SHA.fullmatch(args.engine_sha256):
        parser.error("Expected 64 lowercase hex digits for --engine-sha256")
    if not 1 <= args.operation_seconds <= 85 or not 1 <= args.seconds <= 2400:
        parser.error("Expected 1–85 seconds per operation group and 1–2400 overall")
    return args


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["scope"]:
        sys.exit(scoped())
    try:
        report = run(parse_args(sys.argv[1:]))
    except (OSError, ValueError):
        sys.exit("Unable to initialize or save the private case")
    print(json.dumps(report))
    sys.exit(int(report["status"] != "complete"))

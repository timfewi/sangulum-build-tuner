"""Trace fixed TinyCC builds through one explicitly selected local CLI v1 backend."""

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from baseline import allocated, command, engine_path
from engine import RUN_FIELDS, check_result, envelope, history, integer, require
from metrics import sample_disk, scope_snapshot
from tune import save


FIXTURE = "d9515881ebdd0cf84a90fc251032d2caca35ffad5755e081e3bc59d5fbce20df"
TCC = "9d49c20e1a050937b4d2aa85312f58990c6f658fde623dcb8fc9dcc29677e901"
SHA = re.compile("[0-9a-f]{64}")
UUID = re.compile("[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}")
KVM_FORMAT = "kvm-x86_64-linux-full-v1"
BACKENDS = {
    "directory": ("tcc",),
    "firecracker": ("tcc", "kernel", "initrd", "mkfs", "setpriv", "firecracker"),
    "kvm": ("mkfs", "kernel", "initrd"),
}
COUNTS = (1, 2, 4, 8)
PROBE = r'''result=0
./tiny || result=$?
printf 'result=%s\n' "$result"
hash=$(sha256sum < "$(command -v tcc)")
printf 'tcc=%s\n' "${hash%% *}"
if test "$1" != directory; then
    printf 'instance=%s sequence=%s\n' "$SANGUIS_INSTANCE_ID" "$SANGUIS_SEQUENCE"
    hostname
fi'''


class Unavailable(Exception):
    pass


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def controller_peak_kib():
    """VmHWM covers this address space; ru_maxrss can include the shell before exec."""
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1])
    return None


def capabilities(data, backend):
    require(data["backend"] == backend, "Unexpected backend")
    flags = data["capabilities"]
    require(flags["filesystem_snapshot"] is True and all(
        flags[k] is (backend != "directory")
        for k in ("memory_snapshot", "process_resume", "hardware_isolation")
    ), "Incompatible backend capabilities")
    if data["operation"] == "capabilities":
        require(isinstance(data.get("reason"), str) and data["reason"].strip(), "Missing availability reason")
        if backend == "kvm":
            require(data.get("experimental") is True and data.get("format") == KVM_FORMAT,
                    "Incompatible experimental KVM backend")
            require(all(data.get(k) is None for k in ("run", "vm", "work")),
                    "Invalid KVM capability response")
        if data["available"] is False:
            raise Unavailable(data["reason"])
        require(data["available"] is True, "Invalid availability")


def host_boot_sha256():
    boot = Path("/proc/sys/kernel/random/boot_id").read_bytes().strip()
    require(UUID.fullmatch(boot.decode("ascii")), "Invalid Linux boot ID")
    return hashlib.sha256(boot).hexdigest()


def check_vm(obj, bundle, previous):
    """Guest paths are opaque. Only run log paths belong to the host."""
    vm = obj["vm"]
    direct = obj["backend"] == "kvm"
    if direct:
        require(isinstance(vm.get("generation"), str) and UUID.fullmatch(vm["generation"])
                and UUID.fullmatch(obj["id"]), "Invalid KVM identity")
        require(vm.get("host_boot_sha256") == host_boot_sha256()
                and (previous is None or previous["vm"]["host_boot_sha256"] == vm["host_boot_sha256"]),
                "KVM host boot mismatch")
    require(obj["workspace_path"] == "/data/workspace"
            and obj["env"]["SANGUIS_INSTANCE_ID"] == obj["id"] and vm["stopped"] is True
            and isinstance(vm["generation"], str) and vm["generation"]
            and integer(vm["sequence"]) and vm["sequence"] > 0
            and integer(vm["memory_mib"]) and vm["memory_mib"] == 96
            and vm["format"] == (KVM_FORMAT if direct else "fc-1.19.0-v13-full-x86_64"),
            "Invalid guest identity or snapshot")
    hashes = ("state_sha256", "ram_sha256", "disk_sha256")
    require(all(SHA.fullmatch(vm[k]) for k in hashes)
            and all(vm[k + "_sha256"] == bundle[k] for k in ("kernel", "initrd")),
            "Invalid guest digests")
    if previous is None:
        require(vm["sequence"] == 1, "Wrong boot sequence")
        return
    old = previous["vm"]
    require(obj["backend"] == previous["backend"], "Snapshot backend changed")
    if obj["operation"] in ("inspect", "drop"):
        require(vm == old, "Snapshot changed")
        return
    require(vm["generation"] != old["generation"], "Snapshot generation reused")
    if obj["operation"] == "fork":
        require(all(vm[k] == old[k] for k in (*hashes, "sequence")), "Fork lost parent state")
    else:
        require(vm["sequence"] == old["sequence"] + 1, "Guest did not resume")


def verify_logs(home, run, expected, label):
    for key, content in (("stdout", expected), ("stderr", b"")):
        path = Path(run[key + "_path"])
        require(path.is_absolute() and home in path.parents and path.resolve(strict=True) == path
                and path.is_file() and path.stat().st_size <= 8192, "Invalid host log")
        raw = path.read_bytes()
        (home.parent / f"{label}.{key}").write_bytes(raw)
        require(hashlib.sha256(raw).hexdigest() == run[key + "_sha256"] and raw == content,
                f"Incorrect {key} for {run['run_id']}")


def probe_output(obj, value, tcc):
    text = f"result={value}\ntcc={tcc}\n"
    if obj["backend"] != "directory":
        text += f"instance={obj['id']} sequence={obj['vm']['sequence']}\n{obj['id']}\n"
    return text.encode()


def peak_overlap(intervals):
    return max(sum(left <= start < right for left, right in intervals) for start, _ in intervals)


def check_overlap(result):
    if result["concurrency"] > 1:
        require(result["peak_build_clients"] > 1, "Build clients did not overlap")
        if result["case"] == "prepared":
            require(result["peak_build_exchanges"] > 1, "Sibling build exchanges did not overlap")


def check_identities(objects):
    require(len({o["id"] for o in objects}) == len(objects), "Duplicate object identity")
    ids = [rid for obj in objects for rid in obj["run_ids"]]
    require(len(set(ids)) == len(ids), "Duplicate run identity")
    if objects[0]["backend"] != "directory":
        require(len({o["vm"]["generation"] for o in objects}) == len(objects), "Shared VM generation")
    else:
        require(len({o["workspace_path"] for o in objects}) == len(objects), "Shared workspace")


class Trace:
    def __init__(self, args, directory):
        self.args = args
        self.directory = directory
        self.start = time.monotonic_ns()
        self.cpu_start = time.process_time_ns()
        self.deadline = self.start + args.seconds * 10**9
        self.home = directory / "state"
        self.home.mkdir()
        self.env = {
            "PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": str(directory),
            "TMPDIR": str(directory), "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
            "SANGUIS_HOME": str(self.home), "SANGUIS_VM_DIR": str(args.vm_dir),
        }
        self.events = []
        self.result = {"status": "incomplete", "backend": args.backend, "case": args.case,
                       "builds": args.builds, "concurrency": args.concurrency, "seconds": args.seconds}

    def elapsed(self):
        return time.monotonic_ns() - self.start

    def remaining(self):
        left = self.deadline - time.monotonic_ns()
        if left <= 0:
            raise TimeoutError("Case deadline exhausted")
        return left / 1e9

    def source(self):
        def git(*args):
            return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=self.args.source,
                                           env=self.env, timeout=self.remaining())

        require(Path(os.fsdecode(git("rev-parse", "--show-toplevel")).strip()) == self.args.source
                and git("rev-parse", "HEAD").decode().strip() == self.args.rev,
                "Expected the declared commit at the source root")
        require(not git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"),
                "Expected clean Git input")
        require(not git("ls-tree", "--name-only", "HEAD", "--", "tiny", "tiny.c"),
                "Build outputs already exist in the source")
        with tempfile.TemporaryDirectory(dir=self.directory) as tmp:
            archive = Path(tmp) / "input.tar"
            git("archive", "--format=tar", "-o", str(archive), self.args.rev)
            return digest(archive)

    def bundle(self):
        require(self.args.vm_dir.is_dir() and self.args.vm_dir.stat().st_mode & 0o077 == 0,
                "Expected a private VM bundle")
        files = BACKENDS[self.args.backend]
        for name in files:
            path = self.args.vm_dir / name
            require(not path.is_symlink() and path.is_file(), f"Missing trusted bundle file: {name}")
        hashes = {name: digest(self.args.vm_dir / name) for name in files}
        if self.args.backend == "kvm":
            require(os.access(self.args.vm_dir / "mkfs", os.X_OK), "Expected executable mkfs")
        else:
            require(hashes["tcc"] == TCC and os.access(self.args.vm_dir / "tcc", os.X_OK),
                    "Expected the reference TinyCC executable")
        return hashes

    @contextmanager
    def compiler_path(self):
        """Expose only the pinned host compiler to the unmodified directory fixture."""
        if self.args.backend != "directory":
            yield
            return
        with tempfile.TemporaryDirectory(dir=self.directory) as tools:
            require(os.pathsep not in tools, "Directory output path cannot contain ':'")
            compiler = Path(tools) / "tcc"
            source = self.args.vm_dir / "tcc"
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as src, compiler.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            require(digest(compiler) == TCC, "TinyCC changed during staging")
            compiler.chmod(0o500)
            require(os.access(compiler, os.X_OK), "Staged TinyCC is not executable")
            original = self.env["PATH"]
            self.env["PATH"] = f"{tools}:{original}"
            try:
                yield
            finally:
                self.env["PATH"] = original

    def call(self, label, operation, *options, argv=None):
        args = self.args
        require(digest(Path(args.engine)) == args.engine_sha256, "Engine executable changed")
        cli = [args.engine, operation, *options]
        if operation not in ("list", "gc"):
            cli.extend(["--backend", args.backend])
        cli.append("--json")
        if argv:
            cli.extend(["--", *argv])
        start = self.elapsed()
        raw = command(cli, self.directory, self.env, self.remaining())
        end = self.elapsed()
        metrics = ("exit", "timed_out", "user_s", "system_s", "peak_rss_kib")
        event = {"label": label, "start_ns": start, "end_ns": end, **{k: raw[k] for k in metrics}}
        self.events.append(event)
        fields = (*metrics, "argv", "elapsed_ns", "stdout", "stderr")
        save(self.directory / f"{label}.json", {key: raw[key] for key in fields})
        if raw["timed_out"]:
            raise TimeoutError(f"{label} timed out")
        data = envelope(raw["stdout"], operation, raw["exit"])
        require(data["ok"], f"{label} exited {raw['exit']}")
        if operation == "drop" and args.backend != "kvm":
            require(data.get("backend", args.backend) == args.backend, "Wrong backend dropped")
        elif operation not in ("list", "gc"):
            capabilities(data, args.backend)
        elif args.backend == "kvm":
            require(data.get("backend", args.backend) == args.backend, "Unexpected cleanup backend")
        self.remaining()
        return data

    def object(self, op, name, previous=None, value=None, probe=False):
        argv = None
        if value is not None:
            argv = (["sh", "-ec", PROBE, "probe", self.args.backend] if probe
                    else ["sh", "-ec", self.script, "build", str(value)])
        if op == "prepare":
            opts = ["--source", str(self.args.source), "--rev", self.args.rev, "--name", name]
        elif op == "fork":
            opts = [previous["name"], "--name", name]
        else:
            opts = [name]
        label = f"{'probe' if probe else op}-{name}"
        obj = self.call(label, op, *opts, argv=argv)
        require(obj.get("work") is None, f"Unexpected shared build in {label}")
        base = op in ("prepare", "inspect")
        parent_id = "" if base else previous["id" if op == "fork" else "parent_id"]
        require(obj["name"] == name and isinstance(obj["id"], str) and obj["id"]
                and obj["kind"] == ("base" if base else "branch") and obj["state"] == "ready"
                and obj["source_mode"] == "git_archive"
                and obj["revision"] == self.args.rev and obj["archive_sha256"] == self.archive
                and obj["parent_id"] == parent_id and obj["copy_mode"] in ("import", "full", "reflink")
                and integer(obj["duration_ns"]), f"Invalid {label} lineage")
        prior = []
        if op in ("exec", "inspect"):
            require(obj["id"] == previous["id"], "Instance identity changed")
            prior = [{k: run[k] for k in RUN_FIELDS} for run in previous["runs"]]
        history(obj, prior, argv)
        if self.args.backend == "kvm":
            require(obj["run"] == (obj["runs"][-1] if obj["runs"] else None)
                    and (not prior or obj["runs"][:len(prior)] == previous["runs"]),
                    "Inconsistent KVM run history")
        if self.args.backend != "directory":
            check_vm(obj, self.hashes, previous)
        else:
            workspace = Path(obj["workspace_path"])
            require(obj["vm"] is None and self.home in workspace.parents
                    and workspace.resolve(strict=True) == workspace and workspace.is_dir(),
                    "Invalid directory workspace")
            if op in ("exec", "inspect"):
                require(obj["workspace_path"] == previous["workspace_path"], "Workspace changed")
        if argv:
            check_result(obj, 0, 0, None)
            expected = probe_output(obj, value, TCC) if probe else f"result={value}\n".encode()
            verify_logs(self.home, obj["run"], expected, label)
        return obj

    def wave(self, fn, items):
        replies = []
        limit = self.args.concurrency
        with ThreadPoolExecutor(max_workers=limit) as pool:
            for offset in range(0, len(items), limit):
                replies.extend(pool.map(fn, items[offset:offset + limit]))
        return replies

    def cleanup(self, branches, bases):
        for branch in branches:
            name = branch["name"]
            drop = self.call(f"drop-{name}", "drop", name)
            require(drop["id"] == branch["id"] and drop["name"] == name and drop["state"] == "dropped",
                    "Wrong branch dropped")
            if self.args.backend == "kvm":
                check_vm(drop, self.hashes, branch)
                require(drop["runs"] == branch["runs"] and drop["run"] == branch["run"]
                        and drop["run_ids"] == branch["run_ids"], "Dropped history changed")
        for base in bases:
            name = base["name"]
            preview = self.call(f"preview-{name}", "gc", "--dry-run", "--expire", name)
            require(preview["dry_run"] is True and preview["collected"] == []
                    and base["id"] in preview["candidates"],
                    "Base still referenced")
            if self.args.backend == "kvm":
                require(preview["candidates"] == [base["id"]], "Unexpected KVM collection candidates")
            done = self.call(f"collect-{name}", "gc", "--collect", "--expire", name)
            require(done["dry_run"] is False and sorted(done["collected"]) == sorted(preview["candidates"]),
                    "Collection did not match preview")
            if self.args.backend == "kvm":
                require(done["candidates"] == preview["candidates"], "KVM collection candidates changed")
        require(self.call("remaining", "list")["objects"] == [], "Objects remain after cleanup")
        pending = self.call("pending", "gc", "--dry-run")
        require(pending["dry_run"] is True and pending["candidates"] == pending["collected"] == [],
                "Incomplete collection")

    def workload(self):
        values = list(range(42, 42 + self.args.builds))
        prepared = self.args.case == "prepared"
        parent = self.object("prepare", "parent", value=41) if prepared else None
        ready = self.elapsed()
        self.result["ready_ns"] = ready
        branches = {}
        if prepared:
            forks = self.wave(lambda n: self.object("fork", f"b{n}", parent), values)
            check_identities([parent, *forks])
            branches = dict(zip(values, forks, strict=True))

        def build(n):
            obj = (self.object("exec", f"b{n}", branches[n], n) if prepared
                   else self.object("prepare", f"b{n}", value=n))
            return obj, self.elapsed()

        results = self.wave(build, values)
        built = [obj for obj, _ in results]
        first = min(t for _, t in results)
        calls = [(e["start_ns"], e["end_ns"]) for e in self.events
                 if e["label"].startswith("exec-b" if prepared else "prepare-b")]
        exchanges = [(o["run"]["started_at_ns"], o["run"]["finished_at_ns"]) for o in built]
        self.result.update(first_correct_ns=first, batch_first_correct_ns=first - ready,
                           batch_ns=max(t for _, t in results) - ready, peak_build_clients=peak_overlap(calls),
                           peak_build_exchanges=peak_overlap(exchanges), built_bytes=allocated(self.home))
        writes = [parent, *built] if prepared else built
        check_identities(writes)
        if self.args.backend != "directory":
            require(len({o["vm"]["disk_sha256"] for o in writes}) == len(writes), "Aliased build disks")
        if prepared:
            bases, children = [parent], built
        else:
            bases = built
            forks = self.wave(lambda b: self.object("fork", "check-" + b["name"], b), bases)
            children = forks
        probes = self.wave(lambda pair: self.object("exec", pair[0]["name"], pair[0], pair[1], True),
                           list(zip(children, values, strict=True)))
        if prepared:
            self.object("inspect", "parent", parent)
            late = self.object("fork", "late", parent)
            probes.append(self.object("exec", "late", late, 41, True))
        check_identities(bases + probes)
        if self.args.backend == "kvm":
            snapshots = bases + forks + probes
            if prepared:
                snapshots.extend([*built, late])
            require(len({o["vm"]["generation"] for o in snapshots}) == len(snapshots),
                    "Reused KVM generation")
        self.result["samples"] = [
            {"value": value, "id": obj["id"], "verified_ns": t, "operation_ns": obj["duration_ns"],
             "command_ns": obj["run"]["duration_ns"], "copy_mode": obj["copy_mode"],
             "fork_ns": fork["duration_ns"], "fork_copy_mode": fork["copy_mode"],
             "probe_id": fork["id"], "output_verified": True}
            for value, (obj, t), fork in zip(values, results, forks, strict=True)]
        self.result["checked_bytes"] = allocated(self.home)
        cleanup = self.elapsed()
        self.cleanup(probes, bases)
        self.result.update(cleanup_ns=self.elapsed() - cleanup, retained_bytes=allocated(self.home))
        check_overlap(self.result)

    def run(self):
        path = self.directory / "result.json"
        scope, before = scope_snapshot() if self.args.scope_counters else (None, None)
        self.result.update(scope_status="unavailable" if self.args.scope_counters else "disabled",
                           scope_before=before, scope_after=None, disk_interval_ms=self.args.sample_disk_ms, disk=None)
        save(path, self.result)
        try:
            fixture = self.args.fixture.read_bytes()
            require(hashlib.sha256(fixture).hexdigest() == FIXTURE, "Unexpected build fixture")
            self.script = fixture.decode()
            self.hashes = self.bundle()
            self.archive = self.source()
            inputs = {
                "rev": self.args.rev, "archive_sha256": self.archive, "engine_sha256": self.args.engine_sha256,
                "bundle": self.hashes, "fixture_sha256": FIXTURE, "driver_sha256": digest(Path(__file__)),
            }
            if self.args.backend == "kvm":
                inputs["expected_guest_tcc_sha256"] = TCC
            save(self.directory / "inputs.json", inputs)
            self.call("capabilities", "capabilities")
            with self.compiler_path():
                self.result["preflight_ns"] = self.elapsed()
                with sample_disk(self.home, self.args.sample_disk_ms, self.deadline) as disk:
                    self.result["disk"] = disk
                    self.workload()
            require(self.bundle() == self.hashes and self.source() == self.archive
                    and digest(self.args.fixture) == FIXTURE and digest(Path(self.args.engine)) == self.args.engine_sha256,
                    "Inputs changed")
            if disk is not None:
                self.remaining()
                disk["final_bytes"] = allocated(self.home)
                disk["max_bytes"] = max(disk["periodic_max_bytes"] or 0, disk["final_bytes"],
                                        self.result["built_bytes"], self.result["checked_bytes"],
                                        self.result["retained_bytes"])
            self.remaining()
            self.result["status"] = "complete"
        except Unavailable as error:
            self.result.update(status="skipped", reason=str(error))
        except Exception as error:
            self.result.update(error=f"{type(error).__name__}: {error}")
        if scope is not None:
            _, after = scope_snapshot(scope)
            if after is not None:
                partial = None in before.values() or None in after.values()
                self.result.update(scope_after=after, scope_status="partial" if partial else "measured")
        self.result.update(elapsed_ns=self.elapsed(), controller_cpu_ns=time.process_time_ns() - self.cpu_start,
                           controller_rss_kib=controller_peak_kib(),
                           events=sorted(self.events, key=lambda e: e["start_ns"]),
                           user_s=sum(e["user_s"] for e in self.events),
                           system_s=sum(e["system_s"] for e in self.events),
                           max_rss_kib=max((e["peak_rss_kib"] for e in self.events), default=None))
        if self.result["status"] == "complete" and self.result["elapsed_ns"] >= self.args.seconds * 10**9:
            self.result.update(status="incomplete", error="Case deadline exhausted")
        save(path, self.result)
        return self.result["status"]


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--engine", type=engine_path, required=True)
    parser.add_argument("--engine-sha256", required=True)
    parser.add_argument("--backend", choices=BACKENDS, required=True, help="kvm requires an experimental engine")
    parser.add_argument("--case", choices=("fresh", "prepared"), required=True)
    parser.add_argument("--builds", type=int, choices=COUNTS, required=True)
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--seconds", type=int, default=80)
    parser.add_argument("--scope-counters", action="store_true", help="read dedicated cgroup v2 counters before and after")
    parser.add_argument("--sample-disk-ms", type=int, help="sample engine home allocation; wait 1–1000 ms between scans")
    parser.add_argument("--rev", required=True, help="full commit ID of the clean input checkout")
    for key in ("source", "fixture", "vm-dir", "output"):
        parser.add_argument("--" + key, required=True)
    args = parser.parse_args()
    if not SHA.fullmatch(args.engine_sha256) or not re.fullmatch("[0-9a-f]{40}", args.rev):
        parser.error("Expected lowercase engine SHA-256 and full Git commit ID")
    if not 1 <= args.seconds <= 80 or not 1 <= args.concurrency <= max(COUNTS):
        parser.error("Expected 1–80 seconds and 1–8 concurrent clients")
    if args.sample_disk_ms is not None and not 1 <= args.sample_disk_ms <= 1000:
        parser.error("Expected 1–1000 ms between disk scans")
    args.concurrency = min(args.builds, args.concurrency)
    for key in ("source", "fixture", "vm_dir", "output"):
        path = Path(getattr(args, key))
        if not path.is_absolute() or path.resolve() != path or not path.exists():
            parser.error(f"Expected an existing absolute canonical path for {key}")
        setattr(args, key, path)
    parent = args.output
    if not parent.is_dir() or parent.is_relative_to(args.vm_dir) or any(
        (p / ".git").exists() for p in (parent, *parent.parents)
    ):
        parser.error("Choose an evidence parent outside repositories and the bundle")
    os.umask(0o077)
    directory = Path(tempfile.mkdtemp(prefix="tiny.", dir=parent))
    print(f"Evidence: {directory}", file=sys.stderr, flush=True)
    status = Trace(args, directory).run()
    print(status)
    return {"complete": 0, "skipped": 77, "incomplete": 1}[status]


if __name__ == "__main__":
    sys.exit(main())

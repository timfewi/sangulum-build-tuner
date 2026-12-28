"""Serial, local measurements for trusted Blood packages on Linux."""

import argparse
from contextlib import ExitStack
import json
import os
import platform
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from workload import BUILD, MAIN, ROOT, TEST, WORKLOADS, Workload, digest


CASES = ("clean", "warm", "noop", "worktree")
TREES = Path.home() / "code/.worktrees/sangulum-build-tuner"


def executable(name: str) -> str:
    path = shutil.which(name)
    if not path or not Path(path).is_absolute():
        raise ValueError(f"Missing {name}; run in devenv shell")
    return path


def engine_path(value: str) -> str:
    path = Path(value)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        raise argparse.ArgumentTypeError("Engine must be an absolute executable file path")
    tuner = ROOT / "build/sangulum"
    if tuner.exists() and path.samefile(tuner):
        raise argparse.ArgumentTypeError("The tuner is not the engine")
    return str(path.resolve())


def output(*argv: str) -> str:
    return subprocess.check_output(argv, cwd=ROOT, text=True).strip()


def group_controls(directory: int) -> dict[str, str]:
    limits = {}
    for name in ("cpu.max", "memory.max", "pids.max"):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            continue
        with os.fdopen(fd) as stream:
            limits[name] = stream.read().strip()
    return limits


def cgroup_limits(*, strict=False) -> list[dict[str, str]]:
    """Read each visible v2 group once, starting at the mount root."""
    root = Path("/sys/fs/cgroup")
    groups = {}
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if not line.startswith("0::/"):
            continue
        member = Path(line[4:])
        if member.is_absolute() or ".." in member.parts:
            raise ValueError("Invalid cgroup membership")
        with ExitStack() as stack:
            parent = None
            for part in (root, *member.parts):
                try:
                    parent = os.open(part, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
                except FileNotFoundError:
                    if strict:
                        raise
                    break
                stack.callback(os.close, parent)
                info = os.fstat(parent)
                key = info.st_dev, info.st_ino
                if key not in groups:
                    groups[key] = group_controls(parent)
    return list(groups.values())


def resources(*, strict=False) -> dict:
    return {
        "affinity": sorted(os.sched_getaffinity(0)), "cgroup_limits": cgroup_limits(strict=strict),
        "memory_bytes": os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"),
    }


def host(directory: Path) -> dict:
    cpu = Path("/proc/cpuinfo").read_text().splitlines()
    return {
        "kernel": platform.release(), "arch": platform.machine(),
        "cpu": next((s.split(":", 1)[1].strip() for s in cpu if s.startswith("model name")), None),
        **resources(),
        "filesystem": output("stat", "-f", "-c", "%T", str(directory)),
        "block_bytes": directory.stat().st_blksize,
        "blood": json.loads(output("blood", "--frozen", "--json", "--version")),
        "clang": output(os.environ["BLOOD_CC"], "--version"),
        "git": output("git", "--version"), "python": sys.version,
    }


def environment(state: Path, cache: Path) -> dict[str, str]:
    bins = [Path(executable(name)).parent for name in ("blood", "clang", "cat", "bash", "git")]
    return {
        "PATH": os.pathsep.join(map(str, bins)),
        "HOME": str(state / "home"), "TMPDIR": str(state / "tmp"),
        "XDG_CACHE_HOME": str(state / "home/.cache"), "TZ": "UTC", "LC_ALL": "C",
        "BLOOD_CC": os.environ["BLOOD_CC"], "BLOOD_STD_STORE": os.environ["BLOOD_STD_STORE"],
        "BLOOD_CACHE_DIR": str(cache), "BLOOD_OFFLINE": "1",
        "BLOOD_DAEMON": "0", "BLOOD_NO_VERDICT_CACHE": "1",
    }


def allocated(path: Path) -> int:
    """Allocated bytes, counting a hard-linked inode once within each root."""
    seen = set()
    total = 0
    if path.exists():
        for item in path.rglob("*"):
            info = item.lstat()
            key = info.st_dev, info.st_ino
            if key not in seen:
                total += info.st_blocks * 512
                seen.add(key)
    return total


def command(argv: list[str], cwd: Path, env: dict[str, str], timeout: float | None = None) -> dict:
    timed_out = False
    with (
        tempfile.TemporaryFile(dir=env["TMPDIR"]) as out,
        tempfile.TemporaryFile(dir=env["TMPDIR"]) as err,
    ):
        start = time.monotonic_ns()
        with subprocess.Popen(
            argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
            start_new_session=timeout is not None,
        ) as proc:
            try:
                if timeout is not None:
                    fd = os.pidfd_open(proc.pid)
                    try:
                        timed_out = not select.select([fd], [], [], timeout)[0]
                    finally:
                        os.close(fd)
                    if timed_out:
                        os.killpg(proc.pid, signal.SIGKILL)
                _, status, usage = os.wait4(proc.pid, 0)
            except BaseException:
                if timeout is not None:
                    os.killpg(proc.pid, signal.SIGKILL)
                raise
            proc.returncode = os.waitstatus_to_exitcode(status)
        elapsed = time.monotonic_ns() - start
        out.seek(0)
        err.seek(0)
        return {
            "argv": argv, "cwd": str(cwd), "env": env, "exit": proc.returncode, "timed_out": timed_out,
            "elapsed_ns": elapsed, "user_s": usage.ru_utime, "system_s": usage.ru_stime,
            "peak_rss_kib": usage.ru_maxrss,
            "stdout": out.read().decode(errors="backslashreplace"),
            "stderr": err.read().decode(errors="backslashreplace"),
        }


class Trial:
    def __init__(self, case: str, run: Path, workload: Workload, inputs: dict):
        self.case = case
        self.run = run
        self.workload = workload
        self.inputs = inputs
        self.state = run / "state"
        self.cache = run / "cache"
        self.tree = TREES / run.name
        self.steps = []
        self.record = {"id": run.name, "case": case, "steps": self.steps, "status": "incomplete"}

    def save(self):
        tmp = self.run / "pending.json"
        tmp.write_text(json.dumps(self.record, indent=2) + "\n")
        tmp.replace(self.run / f"{self.case}.json")

    def disk(self):
        sizes = {"state": allocated(self.state), "cache": allocated(self.cache)}
        if self.case == "worktree":
            sizes["worktree"] = allocated(self.tree)
        return sizes

    def run_step(self, label, argv, cwd, env):
        before = self.disk()
        step = command(argv, cwd, env)
        step.update(phase=label, disk_before=before, disk_after=self.disk())
        self.steps.append(step)
        self.save()
        if step["exit"] != 0:
            raise RuntimeError(f"{label} exited {step['exit']}: {step['stderr'] or step['stdout']}")
        return step

    def cycle(self, phase: str, source: Path, state: Path, edited: bool):
        expected = self.inputs["files_sha256"].copy()
        if edited:
            expected[MAIN] = self.inputs["edited_sha256"]
        if self.workload.hashes(source) != expected:
            raise ValueError(f"{phase}: input mismatch")
        env = environment(state, self.cache)
        binary = state / "out/program"
        blood = executable("blood")
        build = self.run_step(f"{phase}.build", [blood, *BUILD, str(binary)], source, env)
        if not json.loads(build["stdout"])["ok"] or not binary.is_file():
            raise ValueError("Build did not produce an executable")
        build["binary_sha256"] = digest(binary)
        test = self.run_step(f"{phase}.test", [blood, *TEST], source, env)
        self.workload.verify_tests(test["stdout"])
        probe = self.run_step(f"{phase}.probe", [str(binary), *self.workload.arguments], source, env)
        self.workload.verify_output(probe["stdout"], probe["stderr"], edited)
        if self.workload.hashes(source) != expected:
            raise ValueError(f"{phase}: source changed during execution")
        if not edited:
            try:
                self.workload.verify_output(probe["stdout"], probe["stderr"], True)
            except ValueError:
                probe["stale_rejected"] = True
            else:
                raise ValueError("Edited oracle accepted the base binary")

    def checkout(self, source: Path, state: Path) -> Path:
        start = time.monotonic_ns()
        for name in ("out", "tmp", "home"):
            (state / name).mkdir(parents=True)
        copy_start = time.monotonic_ns()
        shutil.copytree(self.run / "input", source)
        self.record[f"{state.name}_source_copy_ns"] = time.monotonic_ns() - copy_start
        self.record[f"{state.name}_setup_ns"] = time.monotonic_ns() - start
        return source

    def measure(self):
        base = self.state / "primary"
        source = self.checkout(base / "source", base)
        if self.case == "noop":
            self.workload.edit(source)
        if self.case != "clean":
            self.cycle("prepare", source, base, self.case == "noop")
        if self.case == "worktree":
            self.linked_trial(base)
        else:
            self.measured_cycle(source, base)

    def linked_trial(self, base: Path):
        env = environment(base, self.cache)
        git = executable("git")
        tree = str(self.tree)
        if self.tree.exists() or self.tree.is_symlink():
            raise FileExistsError(tree)
        self.record["worktree"] = tree
        self.record["worktree_filesystem"] = output("stat", "-f", "-c", "%T", str(TREES))
        repo = self.state / "repo.git"
        clone = [git, "clone", "--bare", "--local", "--no-hardlinks", str(ROOT), str(repo)]
        self.run_step("worktree.isolate", clone, ROOT, env)
        add = [git, "worktree", "add", "--detach", tree, self.inputs["revision"]]
        try:
            self.run_step("worktree.add", add, repo, env)
            state = self.state / "linked"
            with tempfile.TemporaryDirectory(dir=self.tree, prefix="m0-") as directory:
                source = self.checkout(Path(directory) / "source", state)
                self.measured_cycle(source, state)
        finally:
            if (self.tree / ".git").is_file():
                self.run_step("worktree.remove", [git, "worktree", "remove", tree], repo, env)

    def measured_cycle(self, source: Path, state: Path):
        start = time.monotonic_ns()
        if self.case != "noop":
            self.workload.edit(source)
        self.record["edit_ns"] = time.monotonic_ns() - start if self.case != "noop" else 0
        self.record["edited_sha256"] = digest(source / MAIN)
        self.record["ready_ns"] = time.monotonic_ns() - self.start
        self.cycle("trial", source, state, True)
        self.record["verified_ns"] = time.monotonic_ns() - self.start

    def run_case(self):
        self.start = time.monotonic_ns()
        self.state.mkdir()
        self.cache.mkdir()
        try:
            try:
                self.measure()
            finally:
                self.record["disk_bytes"] = self.disk()
                cleanup = time.monotonic_ns()
                shutil.rmtree(self.state)
                shutil.rmtree(self.cache)
                self.record["cleanup_ns"] = time.monotonic_ns() - cleanup
                self.record["remaining_bytes"] = self.disk()
            if self.case == "worktree" and self.tree.exists():
                raise RuntimeError(f"Worktree cleanup incomplete: {self.tree}")
            self.record["status"] = "passed"
        except BaseException as error:
            self.record.update(status="failed", error=str(error))
            raise
        finally:
            self.record["total_ns"] = time.monotonic_ns() - self.start
            self.save()


def inputs(run: Path, name: str, engine: str | None) -> dict:
    workload = WORKLOADS[name]
    revision = output("git", "rev-parse", "HEAD")
    files = workload.snapshot(run / "input")
    with tempfile.TemporaryDirectory(dir=run) as staging:
        source = shutil.copytree(run / "input", Path(staging) / "source")
        workload.edit(source)
        edited_hash = digest(source / MAIN)
    return {
        "id": run.name, "started": datetime.now(timezone.utc).isoformat(),
        "invocation": sys.argv, "revision": revision, "workload": name,
        "source": "allowlisted working copy", "files_sha256": files,
        "edit_file": MAIN, "edited_sha256": edited_hash,
        "dirty": bool(output("git", "--no-optional-locks", "status", "--porcelain")),
        "recipe": asdict(workload), "build": BUILD, "test": TEST,
        "runner_sha256": {name: digest(ROOT / name) for name in (
            "bench/baseline.py", "bench/workload.py", "devenv.nix", "devenv.lock"
        )},
        "host": host(run), "engine": engine,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workload", choices=WORKLOADS)
    parser.add_argument("--output", type=Path, required=True, help="Existing results directory outside the repository")
    parser.add_argument("--engine", type=engine_path, default=os.getenv("SANGULUM_ENGINE"),
                        help="Absolute engine executable; recorded only for M0")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--case", choices=CASES)
    mode.add_argument("--snapshot-only", action="store_true")
    args = parser.parse_args()
    directory = args.output.resolve(strict=True)
    if not directory.is_dir() or directory.is_relative_to(ROOT):
        parser.error("Choose a directory outside the repository")
    os.umask(0o077)
    run = Path(tempfile.mkdtemp(prefix=f"m0-{args.workload}-", dir=directory))
    print(run, flush=True)
    workload = WORKLOADS[args.workload]
    info = inputs(run, args.workload, args.engine)
    (run / "inputs.json").write_text(json.dumps(info, indent=2) + "\n")
    if args.snapshot_only:
        return
    for case in (args.case,) if args.case else CASES:
        if case == "worktree":
            TREES.mkdir(parents=True, exist_ok=True)
        trial = Trial(case, run, workload, info)
        trial.run_case()
        print(f"{case}: passed", flush=True)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("Measurement interrupted"))
    main()

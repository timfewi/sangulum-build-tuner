"""Admission and CLI measurements for the fixed, committed tuner self-build."""

import hashlib
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from admission import MIB
from baseline import executable, inputs
from engine import Engine, integer, object_roots, require
from prepare import PACKAGE_DIR
from tune import Experiment, WORKLOAD, binary_of, source_of
from workload import ROOT, digest


SCRIPTS = ("agent.py", "self_build.py", "admission.py", "agent_admission.py", "pi_host.py", "pi_agent.mjs", "tune.py",
           "engine.py", "evidence.py", "advisor.py", "prepare.py", "report.py")


def estimates(host, directory, *, admission=False):
    cpu, ram = len(host["affinity"]), host["memory_bytes"]
    if admission:
        require(integer(ram) and all(integer(n) for n in host["affinity"])
                and len(set(host["affinity"])) == cpu, "Invalid host resources")
    for limits in host["cgroup_limits"]:
        quota, period = limits.get("cpu.max", "max 1").split()
        if admission:
            require(re.fullmatch(r"[1-9][0-9]*", period)
                    and all(v == "max" or re.fullmatch(r"0|[1-9][0-9]*", v)
                            for v in (quota, limits.get("memory.max", "max"))), "Invalid cgroup limit")
        if quota != "max":
            cpu = min(cpu, max(0 if admission else 1, int(quota) // int(period)))
        if limits.get("memory.max", "max") != "max":
            ram = min(ram, int(limits["memory.max"]))
    disk = shutil.disk_usage(directory).free
    if admission:
        require(integer(disk), "Invalid disk capacity")
        return {"cpu": cpu, "memory_mib": ram // MIB, "disk_mib": disk // MIB}
    result = [min(256, cpu), min(MIB, ram // MIB), min(MIB, disk // MIB)]
    require(all(v > 0 for v in result), "No available resources")
    return result


def tools(engine):
    return {name: digest(Path(path)) for name, path in (
        ("engine", engine.path), ("blood", executable("blood")), ("cc", engine.env["BLOOD_CC"]),
    )}


def check_checkout(engine, info):
    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=ROOT, env=engine.env,
                                       stderr=subprocess.DEVNULL, timeout=engine.deadline - time.monotonic())

    rev = info["revision"]
    require(not info["dirty"] and Path(os.fsdecode(git("rev-parse", "--show-toplevel")).rstrip("\n")) == ROOT
            and git("rev-parse", "HEAD").decode().strip() == rev
            and not git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"),
            "Expected clean tuner HEAD")
    require(not git("ls-tree", "--name-only", rev, "--", PACKAGE_DIR), "Reserved input path")
    for name, expected in (info["files_sha256"] | info["runner_sha256"]).items():
        path = ROOT / name
        require(path.resolve(strict=True) == path and digest(path) == expected
                and hashlib.sha256(git("cat-file", "blob", f"{rev}:{name}")).hexdigest() == expected,
                "Input differs from HEAD")
    snapshot = engine.directory / "input"
    require({str(p.relative_to(snapshot)) for p in snapshot.rglob("*") if not p.is_dir()} == set(WORKLOAD.files)
            and all((snapshot / f).resolve() == snapshot / f for f in WORKLOAD.files)
            and WORKLOAD.hashes(snapshot) == info["files_sha256"]
            and tools(engine) == info["tools_sha256"] and engine.sha256 == info["tools_sha256"]["engine"],
            "Input or executable changed")


def cli_usage(usage):
    cpu = [usage["user_s"], usage["system_s"]]
    rss = usage["peak_rss_kib"]
    require(all(type(s) in (float, int) and math.isfinite(s) and s >= 0 for s in cpu)
            and integer(rss) and rss > 0, "Invalid CLI usage")
    return sum(cpu), rss


class SelfBuildEngine(Engine):
    admission = None

    def call(self, operation, name, **options):
        if self.admission is None:
            return super().call(operation, name, **options)
        if operation in ("prepare", "fork", "exec"):
            with self.admission.work(operation, name, options.get("parent")):
                return super().call(operation, name, **options)
        if operation == "drop":
            with self.admission.dropping(name):
                data = super().call(operation, name, **options)
                self.admission.dropped(data, self.objects[name])
                return data
        require(operation == "inspect", "Unexpected admission operation")
        self.admission.verify_home()
        return super().call(operation, name, **options)

    def validate_object(self, data, name, operation, parent, argv):
        require(data["backend"] == "directory" and data["vm"] is data["work"] is None
                and data["source_mode"] == "git_archive" and data["archive_sha256"] == self.archive_sha256,
                "Unexpected execution or input")
        super().validate_object(data, name, operation, parent, argv)


def admit(evidence, path, deadline, report):
    directory = evidence.path
    info = inputs(directory, "tuner", path)
    info.pop("invocation")
    info["runner_sha256"].update({"bench/" + name: digest(ROOT / "bench" / name) for name in SCRIPTS})
    engine = SelfBuildEngine(path, directory, info["revision"], deadline, evidence=evidence)
    engine.cleanup_deadline += min(1, report["seconds"] / 10)
    engine.env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1")
    info["tools_sha256"] = tools(engine)
    check_checkout(engine, info)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        archive = Path(tmp) / "source.tar"
        subprocess.run(["git", "archive", "--format=tar", "-o", archive, engine.revision],
                       cwd=ROOT, env=engine.env, check=True, stderr=subprocess.DEVNULL,
                       timeout=deadline - time.monotonic())
        engine.archive_sha256 = info["archive_sha256"] = digest(archive)
    report["machine"] = estimates(info["host"], directory)
    evidence.save("inputs.json", info)
    return SelfBuild(engine, info, report, evidence)


class SelfBuild(Experiment):
    def __init__(self, engine, info, report, evidence=None):
        super().__init__(engine, info, report, evidence)
        self.info = info

    def run_step(self, sample, phase, argv):
        streams = super().run_step(sample, phase, argv)
        cpu, rss = cli_usage(self.engine.last_usage)
        sample["cpu_s"] = sample.get("cpu_s", 0) + cpu
        sample["peak_rss_kib"] = max(sample.get("peak_rss_kib", 0), rss)
        return streams

    def measure(self, sample, branch):
        require(all(not p.is_symlink() and (p.is_dir() or p.stat().st_nlink == 1)
                    for root in object_roots(branch) for p in root.rglob("*")), "Linked mutable input")
        require(WORKLOAD.hashes(Path(branch["workspace_path"])) == self.original, "Unexpected fork source")
        super().measure(sample, branch)
        require(binary_of(branch).stat().st_nlink == 1, "Shared output")

    def finish(self):
        for base in (self.base, self.unbuilt):
            if base:
                self.engine.call("inspect", base["name"])
        source_of(self.base, self.original)
        require(digest(binary_of(self.base)) == self.report["setup"]["binary_sha256"]
                and not self.engine.pending, "Incomplete final inspection")
        check_checkout(self.engine, self.info)

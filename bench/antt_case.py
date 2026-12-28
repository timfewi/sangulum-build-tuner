"""One bounded stage of a serial AnTT case, inside the offline sandbox."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import antt
from baseline import command
from engine import (ENGINE_REVISION, ROOTS, RUN_FIELDS, check_result, envelope, history, integer,
                    object_roots, require)
from workload import digest


WORK = Path("/work")
ENGINE = Path("/engine/engine")
REV = "3237c1496bb7566637d2bacf51c67d8c984d4e56"
TREE = "622e065c08bc3f4300aabff45c91902fb0d28b38"
ARCHIVE = "d261d4f06da153609edef7307f5111a3182c8488af5b46e5b59a4953f7531b18"
VENDOR = "f2bc2c68c314fbc1764d9259623342cbf8fa30f913a92d1b219fba1464b43983"
RUST_BIN = Path("/opt/rust/bin")
RUST_COMMIT = "d453bdd8f092d099bc336f0bda4163f809ad18e0"
TOOLCHAIN = {"rustc": RUST_COMMIT, "rustdoc": RUST_COMMIT, "cargo": "eb98b54bc9f3c74519f43d066cb3fd02ebc88df0"}
POLICY = dict(workers=1, cpu=4, memory_mib=6144, disk_mib=12288,
              job_cpu=4, job_memory_mib=6144, job_disk_mib=2048)
CAPS = dict(filesystem_snapshot=True, memory_snapshot=False, process_resume=False, hardware_isolation=False)
IDENTITY = ("name", "id", "kind", "parent_id", "copy_mode", "workspace_path", "env")
SHA = re.compile("[0-9a-f]{64}")


def remaining(deadline):
    left = deadline - time.monotonic_ns()
    if left <= 0:
        raise TimeoutError("Stage deadline")
    return left / 1e9


def executable_digest(path):
    info = antt.regular(path).stat()
    require(info.st_size and not info.st_mode & 0o7000 and os.access(path, os.X_OK), "Unsafe executable")
    return digest(path)


def check_engine(path, expected):
    require(SHA.fullmatch(expected) and executable_digest(path) == expected, "Engine digest mismatch")


def tools():
    return {name: executable_digest(RUST_BIN / name) for name in TOOLCHAIN}


def inputs(env, deadline, engine_sha256):
    def run(*argv):
        return subprocess.check_output(argv, cwd=antt.SOURCE, env=env, stdin=subprocess.DEVNULL,
                                       timeout=remaining(deadline))

    def git(*args):
        return run("git", "--no-replace-objects", "-c", "tar.umask=0002", *args)

    check_engine(ENGINE, engine_sha256)
    require(digest(antt.OBSERVER) == antt.PROBE_SHA, "Unexpected observer")
    binaries = tools()
    for tool, commit in TOOLCHAIN.items():
        version = run(str(RUST_BIN / tool), "-Vv" if tool == "cargo" else "-vV").decode().splitlines()
        require([v for v in version if v.startswith("commit-hash:")] == ["commit-hash: " + commit]
                and [v for v in version if v.startswith("release:")] == ["release: 1.99.0-nightly"],
                "Wrong Rust toolchain")
    require(git("rev-parse", "--show-toplevel", "--show-prefix", "HEAD", "HEAD:antt").decode().splitlines()
            == ["/source", "antt/", REV, TREE]
            and not git("status", "--porcelain", "-uall", "--", ".")
            and git("ls-tree", "-r", "-z", REV, "--", ".").count(b"\0") == 24030, "Wrong checkout")
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        tar = Path(tmp) / "input.tar"
        git("archive", "--format=tar", "-o", str(tar), REV)
        with tar.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == ARCHIVE, "Wrong subdirectory archive")
    antt.sources(antt.SOURCE)
    require(antt.fingerprint(Path("/vendor")) == VENDOR, "Wrong vendor tree")
    return dict(revision=REV, tree=TREE, archive_sha256=ARCHIVE, vendor_sha256=VENDOR,
                engine_target=ENGINE_REVISION, engine_sha256=engine_sha256, tools=binaries,
                observer_sha256=antt.PROBE_SHA, tests_sha256=antt.TEST_SHA, lock_sha256=antt.LOCK_SHA,
                config_sha256=hashlib.sha256(antt.CONFIG.encode()).hexdigest())


def idle(data, enabled):
    used = data["observed_bytes"]
    require(data["enabled"] is enabled and data["policy"] == (POLICY if enabled else None)
            and all(integer(v) for v in (data["policy"] or {}).values())
            and all(integer(data[k]) and data[k] == 0 for k in (
                "active_slots", "reserved_cpu", "reserved_memory_mib", "reserved_disk_mib"))
            and integer(used) and used <= POLICY["disk_mib"] << 20
            and not any(data.get(k) is not None for k in ("work", "run", "vm")), "Bad admission snapshot")
    width = data["available_width"]
    if enabled:
        require(integer(width) and width == 1 and 0 < used <= (POLICY["disk_mib"] - POLICY["job_disk_mib"]) << 20,
                "No full writer slot")
    else:
        require(width is None, "Policy still enabled")
    return used


def xdg(obj):
    return Path(obj["env"]["XDG_CACHE_HOME"])


def check_object(data, name, previous, parent, argv, home, used):
    op = data["operation"]
    fresh = op in ("fork", "prepare")
    require(fresh == (previous is None) and data["name"] == name and isinstance(data["id"], str) and data["id"]
            and data["kind"] == ("branch" if parent else "base") and data["parent_id"] == (parent or "")
            and data["state"] == ("dropped" if op == "drop" else "ready")
            and data["copy_mode"] in (("full", "reflink") if parent else ("import",))
            and data["backend"] == "directory" and all(data["capabilities"][k] is v for k, v in CAPS.items())
            and data["vm"] is data["work"] is None and data["revision"] == REV
            and data["source_mode"] == "git_archive" and data["archive_sha256"] == ARCHIVE
            and all(data[k] == "" for k in ("source_id", "source_run_id", "replay_of", "replay_status"))
            and set(data["env"]) == set(ROOTS), "Wrong object, input or backend")
    old = [] if fresh else previous["runs"]
    if fresh:
        require(data["id"] not in used["ids"], "Reused object")
        used["ids"].append(data["id"])
    else:
        require(all(data[k] == previous[k] for k in IDENTITY), "Changed writer")
    for path in object_roots(data):
        if op == "drop":
            require(not os.path.lexists(path), "Dropped root remains")
            continue
        require(home in path.parents and path.resolve(strict=True) == path and path.is_dir(), "Bad private root")
        if fresh:
            require(all(not path.is_relative_to(p) and not Path(p).is_relative_to(path) for p in used["roots"]),
                    "Overlapping writers")
            used["roots"].append(str(path))
    history(data, [{k: run[k] for k in RUN_FIELDS} for run in old], argv)
    run = data["run"]
    require(data["runs"][:len(old)] == old and (not run or run == data["runs"][-1]), "Rewritten history")
    if argv is None:
        return
    check_result(data, 0, 0, None)
    require(run["run_id"] not in used["ids"] and 0 < run["started_at_ns"] < run["finished_at_ns"]
            and 0 < run["duration_ns"] <= data["duration_ns"] and run["launch_failed"] is False
            and run["changes"] == [] and run["changes_error"] == run["evidence_error"] == "", "Bad execution")
    used["ids"].append(run["run_id"])
    if op == "exec":
        require(run["input_id"] == run["run_id"] and SHA.fullmatch(run["workspace_sha256"])
                and SHA.fullmatch(run["output_sha256"]), "Missing execution capture")
        if old:
            require(all(old[0][k] == run[k] for k in ("workspace_sha256", "output_sha256")),
                    "Changed verification input")


class Case:
    def __init__(self, ledger, deadline):
        self.data, self.deadline = ledger, deadline
        self.home = WORK / "state"
        self.logs = WORK / "logs"
        self.env = dict(os.environ, SANGULUM_HOME=str(self.home), TMPDIR=str(WORK / "tmp"),
                        GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
        self.prepared = ledger["case"] == "prepared"
        self.stats = ledger["totals"]

    def call(self, op, *args, argv=None):
        check_engine(ENGINE, self.data["engine_sha256"])
        cmd = [str(ENGINE), op, *args]
        if op not in ("list", "gc", "limits"):
            cmd.extend(["--backend", "directory"])
        cmd.append("--json")
        if argv:
            cmd.extend(["--", *argv])
        started = time.time_ns()
        row = command(cmd, WORK, self.env, remaining(self.deadline))
        finished = time.time_ns()
        del row["env"]
        self.data["sequence"] += 1
        with (self.logs / f"{self.data['sequence']:04}.json").open("x") as out:
            json.dump(row, out)
        key = op + "_ns"
        self.stats[key] = self.stats.get(key, 0) + row["elapsed_ns"]
        self.data["rss"] = max(self.data["rss"], row["peak_rss_kib"])
        if row["timed_out"] is not False:
            raise TimeoutError("CLI deadline")
        remaining(self.deadline)
        data = envelope(row["stdout"], op, row["exit"])
        require(data["ok"], "CLI failed")
        if argv:
            require(started <= data["run"]["started_at_ns"] < data["run"]["finished_at_ns"] <= finished,
                    "Run outside current CLI call")
        if op in ("prepare", "fork", "exec", "inspect", "drop"):
            require(integer(data["duration_ns"]) and 0 < data["duration_ns"] <= row["elapsed_ns"], "Bad timing")
        return data

    def limits(self, *args, enabled=True):
        size = idle(self.call("limits", *args), enabled)
        self.data["disk"] = max(size, self.data["disk"])

    def operation(self, op, name, *args, phase=None, parent=None):
        argv = ["python3", "-B", "/work/driver/antt.py", phase] if phase else None
        obj = self.call(op, *args, argv=argv)
        previous = self.data["objects"].get(name)
        check_object(obj, name, previous, parent, argv, self.home, self.data["used"])
        self.data["objects"][name] = obj
        if phase:
            run = obj["run"]
            logs = {}
            for stream in ("stdout", "stderr"):
                path = antt.regular(Path(run[stream + "_path"]))
                require(self.home in path.parents and str(path) not in self.data["used"]["logs"], "Reused log")
                logs[stream] = path.read_bytes()
                require(hashlib.sha256(logs[stream]).hexdigest() == run[stream + "_sha256"], "Stale or corrupt log")
                self.data["used"]["logs"].append(str(path))
                with (self.logs / f"{name}-{phase}.{stream}").open("xb") as out:
                    out.write(logs[stream])
            require(not logs["stderr"], "Worker diagnostic")
            proof = antt.decode(logs["stdout"])
            self.operation("inspect", name, name, parent=parent)
            self.accept(obj, proof, phase)
        return obj

    def accept(self, obj, proof, phase):
        root, cache = Path(obj["workspace_path"]), xdg(obj)
        index = None if phase == "seed" else self.data["index"]
        antt.sources(root, index)
        require(proof["phase"] == phase and proof["lexer_sha256"] == digest(root / antt.LEXER)
                and ("probe" in proof) == (phase == "verify") and not antt.aliases(cache), "Wrong worker evidence")
        products, fresh = antt.artifacts(proof["cargo"], root, cache, phase)
        require(products == proof["products"], "Changed worker product")
        norm = proof["normalization"]
        require(all(integer(norm[k]) for k in ("groups", "copied_bytes", "elapsed_ns")), "Bad alias receipt")
        elapsed = proof["cargo"]["elapsed_ns"]
        self.stats[phase + "_cargo_ns"] = self.stats.get(phase + "_cargo_ns", 0) + elapsed
        for key in ("groups", "copied_bytes", "elapsed_ns"):
            self.stats["alias_" + key] = self.stats.get("alias_" + key, 0) + norm[key]
        if phase == "verify":
            sample = self.data["samples"][-1]
            require(products == sample["products"] and fresh == 12, "Tests used different artifacts")
            probe = proof["probe"]
            antt.step(probe, [products[antt.EXAMPLE]["path"]], root, cache)
            require(not probe["stderr"] and probe["stdout"] == antt.expected(index), "Stale diagnostic")
            sample["observer_sha256"] = hashlib.sha256(probe["stdout"].encode()).hexdigest()
            self.stats["probe_ns"] = self.stats.get("probe_ns", 0) + probe["elapsed_ns"]
            elapsed += probe["elapsed_ns"]
        elif phase == "seed":
            require(fresh == 0, "Warm original")
            self.data["seed_products"] = products
        else:
            require(self.prepared or fresh == 0, "Warm fresh build")
            if self.prepared:
                require(products["library"]["sha256"] != self.data["seed_products"]["library"]["sha256"],
                        "Unchanged seed library")
            for sample in self.data["samples"]:
                require(sample["lexer_sha256"] != proof["lexer_sha256"] and
                        sample["products"][antt.EXAMPLE]["sha256"] != products[antt.EXAMPLE]["sha256"],
                        "Reused edit or observer")
            self.data["samples"].append(dict(lexer_sha256=proof["lexer_sha256"], products=products,
                                             fresh_dependencies=fresh))
        require(elapsed + norm["elapsed_ns"] <= obj["run"]["duration_ns"], "Impossible worker timing")

    def prepare(self, name):
        base = self.operation("prepare", name, "--source", str(antt.SOURCE), "--rev", REV, "--name", name,
                              phase="seed" if self.prepared else None)
        if not self.prepared:
            antt.sources(Path(base["workspace_path"]))
            require(not any(xdg(base).iterdir()), "Nonempty fresh cache")
        self.data["base_sha256"] = antt.fingerprint(xdg(base))
        self.limits()

    def collect(self, ids, *args):
        require(ids and len(ids) == len(set(ids)), "Missing disposal IDs")
        for flag in ("--dry-run", "--collect"):
            result = self.call("gc", flag, *args)
            preview = flag == "--dry-run"
            require(result["dry_run"] is preview and isinstance(result["candidates"], list)
                    and isinstance(result["collected"], list) and sorted(result["candidates"]) == sorted(ids)
                    and sorted(result["collected"]) == ([] if preview else sorted(ids)), "Unexpected GC set")

    def stage(self, phase, index):
        data = self.data
        data.update(phase=phase, index=index)
        base = "seed" if self.prepared else f"base-{index}"
        name = f"edit-{index}"
        if phase == "setup":
            data["inputs"] = inputs(self.env, self.deadline, data["engine_sha256"])
            caps = self.call("capabilities")
            require(caps["available"] is True and caps["backend"] == "directory"
                    and all(caps["capabilities"][k] is v for k, v in CAPS.items()), "Directory unavailable")
            self.limits(enabled=False)
            self.limits("--set", *(a for k, v in POLICY.items() for a in ("--" + k.replace("_", "-"), str(v))))
            self.limits()
            return
        self.limits()
        if phase == "seed":
            self.prepare(base)
            return
        if phase == "finish":
            pending = self.call("gc", "--dry-run")
            require(pending["dry_run"] is True and pending["candidates"] == pending["collected"] == []
                    and self.call("list")["objects"] == []
                    and inputs(self.env, self.deadline, data["engine_sha256"]) == data["inputs"],
                    "Retained objects or changed inputs")
            self.limits("--clear", enabled=False)
            self.limits(enabled=False)
            data["clean"] = True
            return
        if phase == "fork" and not self.prepared:
            self.prepare(base)
        parent = self.operation("inspect", base, base)
        key = parent["id"]
        if phase == "fork":
            branch = self.operation("fork", name, base, "--name", name, "--copy", "auto", parent=key)
            root = Path(branch["workspace_path"])
            antt.sources(root)
            require(antt.fingerprint(xdg(branch)) == data["base_sha256"], "Incomplete restore")
            start = time.monotonic_ns()
            antt.edit(root, index)
            self.stats["edit_ns"] = self.stats.get("edit_ns", 0) + time.monotonic_ns() - start
            self.limits()
            return
        branch = self.operation("inspect", name, name, parent=key)
        root = Path(branch["workspace_path"])
        antt.sources(root, index)
        if phase == "verify":
            require(len(branch["run_ids"]) == 1, "Missing build receipt")
            for item in data["samples"][-1]["products"].values():
                require(digest(antt.regular(Path(item["path"]))) == item["sha256"], "Changed build product")
        else:
            require(phase == "build" and not branch["run_ids"], "Unexpected build history")
        result = self.operation("exec", name, name, phase=phase, parent=key)
        self.limits()
        if phase == "build":
            return
        self.operation("inspect", base, base)
        antt.sources(Path(parent["workspace_path"]))
        require(antt.fingerprint(xdg(parent)) == data["base_sha256"] and len(result["run_ids"]) == 2,
                "Changed base or incomplete history")
        data["checked"] += 1
        if data["checked"] == 1:
            data["first_checked_ns"] = time.monotonic_ns() - data["start"]
        data["disposing"] = name
        start = time.monotonic_ns()
        self.operation("drop", name, name, parent=key)
        self.collect(result["run_ids"])
        if not self.prepared or index + 1 == data["builds"]:
            self.collect([key], "--expire", base)
        self.limits()
        self.stats["disposal_ns"] = self.stats.get("disposal_ns", 0) + time.monotonic_ns() - start
        del data["disposing"]


if __name__ == "__main__":
    os.umask(0o077)
    request = antt.decode(sys.stdin.read())
    ledger = request["ledger"]
    try:
        require(os.sched_getaffinity(0) == set(range(4)) and all(os.statvfs(p).f_flag & os.ST_RDONLY
                for p in ("/", "/work/driver", "/engine", "/source", "/vendor")), "Wrong isolation")
        if "inputs" in ledger:
            require(tools() == ledger["inputs"]["tools"], "Rust toolchain changed")
        Case(ledger, request["deadline"]).stage(request["phase"], request["index"])
        remaining(request["deadline"])
    finally:
        print(json.dumps(ledger))

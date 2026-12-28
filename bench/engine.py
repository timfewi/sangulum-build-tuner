"""Client for the public local Sangulum CLI v1. Keep raw replies before interpreting them."""

import hashlib
import json
import os
import re
import time
from pathlib import Path

from baseline import allocated, command, environment, executable
from workload import ROOT, digest


ENGINE_REVISION = "8b62c2d04e2c8c23394c741b7170b4711cfcb4c6"
ENGINE_ARCHIVE_SHA256 = "875cc32fe35bd30f60eb82b016ab636b4f6921ebb85c7b5e5a507228204d925e"
ROOTS = ("BLOOD_DB", "BLOOD_CACHE_DIR", "BLOOD_PKG_CACHE", "XDG_CACHE_HOME", "TMPDIR", "SANGULUM_OUTPUT_DIR")
RUN_FIELDS = (
    "run_id", "argv", "result", "exit_code", "started_at_ns", "finished_at_ns",
    "duration_ns", "stdout_path", "stderr_path",
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value):
    return type(value) is int and value >= 0


def object_roots(obj):
    return [Path(obj["workspace_path"]), *(Path(obj["env"][key]) for key in ROOTS)]


def object_bytes(obj):
    return sum(allocated(root) for root in object_roots(obj))


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "Duplicate engine JSON field")
    return fields


def invalid_number(value):
    raise ValueError(f"Invalid JSON number: {value}")


def envelope(raw: str, operation: str, code: int) -> dict:
    data = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=invalid_number)
    require(isinstance(data, dict), "Expected one engine JSON object")
    require(type(data.get("schema_version")) is int and data["schema_version"] == 1,
            "Unsupported engine schema")
    require(data.get("operation") == operation, "Wrong engine operation")
    require(data.get("ok") is (code == 0), "Engine exit and ok disagree")
    if "error" in data or (not data["ok"] and not data.get("run")):
        require(not data["ok"] and not data.get("run"), "Ambiguous engine error")
        error = data.get("error")
        require(isinstance(error, dict) and all(isinstance(error.get(k), str) for k in ("code", "message")),
                "Missing engine error details")
        raise RuntimeError(f"{operation}: {error['code']}: {error['message']}")
    return data


def check_result(data, code, expected_exit, replay_of):
    run = data["run"]
    require(run["result"] == ("failed" if code else "success") and run["exit_code"] == code,
            "Command result and exit disagree")
    if code != expected_exit:
        raise RuntimeError(f"{data['operation']} run {run['run_id']} exited {code}, expected {expected_exit}")
    if replay_of is not None:
        status = "reproduced_failure" if code else "reproduced_success"
        require(data["replay_of"] == replay_of["run_id"] and data["replay_status"] == status
                and code == replay_of["exit_code"], "Replay did not reproduce the requested run")


def check_operation(obj, elapsed_ns):
    duration = obj.get("duration_ns")
    require(integer(elapsed_ns) and integer(duration) and 0 < duration <= elapsed_ns,
            "Invalid CLI operation timing")


def check_run(obj, streams=None):
    check_result(obj, 0, 0, None)
    run = obj["run"]
    require(integer(obj.get("duration_ns")) and integer(run.get("exit_code"))
            and all(integer(run.get(k)) for k in ("started_at_ns", "finished_at_ns", "duration_ns"))
            and 0 < run["started_at_ns"] < run["finished_at_ns"] and 0 < run["duration_ns"] <= obj["duration_ns"]
            and run.get("launch_failed") is False and run.get("changes_error") == run.get("evidence_error") == "",
            "Incomplete execution evidence")
    if obj["operation"] == "exec":
        require(run.get("input_id") == run["run_id"] and all(
                isinstance(run.get(key), str) and re.fullmatch("[0-9a-f]{64}", run[key])
                for key in ("workspace_sha256", "output_sha256")), "Missing execution input or output evidence")
    if streams is not None:
        for key, text in zip(("stdout", "stderr"), streams, strict=True):
            require(hashlib.sha256(text.encode()).hexdigest() == run.get(key + "_sha256"),
                    "Log digest mismatch")


def history(data: dict, previous: list, argv: list[str] | None) -> list:
    runs = data["runs"]
    require(isinstance(runs, list) and len(runs) == len(previous) + int(argv is not None),
            "Unexpected run count")
    records = [{key: run[key] for key in RUN_FIELDS} for run in runs]
    ids = [r["run_id"] for r in records]
    require(all(isinstance(key, str) and key for key in ids) and len(set(ids)) == len(ids)
            and data["run_ids"] == ids, "Invalid run IDs")
    require(records[:len(previous)] == previous, "Run history changed")
    latest = data["run"]
    if not records:
        require(latest is None, "Unexpected latest run")
        return records
    require(isinstance(latest, dict) and {k: latest[k] for k in RUN_FIELDS} == records[-1],
            "Stale latest run")
    if argv is not None:
        require(latest["argv"] == argv, "Wrong command in run")
        require(all(integer(latest[k]) for k in ("duration_ns", "started_at_ns", "finished_at_ns")),
                "Invalid run timing")
        if latest["result"] == "interrupted":
            require(latest["exit_code"] is None and latest["duration_ns"] == latest["finished_at_ns"] == 0,
                    "Invalid interrupted run")
        else:
            require(latest["result"] in ("success", "failed") and integer(latest["exit_code"])
                    and latest["finished_at_ns"] >= latest["started_at_ns"], "Invalid completed run")
    return records


class Engine:
    def __init__(self, path: str, directory: Path, revision: str, deadline: float, *, evidence=None):
        self.path = path
        self.sha256 = digest(Path(path))
        self.directory = directory
        self.revision = revision
        self.deadline = deadline
        self.cleanup_deadline = deadline
        self.evidence = evidence
        self.home = directory / "engine"
        if evidence is None:
            self.logs = directory / "logs"
            self.logs.mkdir(mode=0o700)
        else:
            evidence.subdirectory("logs")
        for folder in (self.home, directory / "tmp", directory / "home"):
            folder.mkdir(mode=0o700)
        self.created_home = self.home.stat()
        self.verify_invocation = None
        self.env = environment(directory, directory / "cache")
        self.env.pop("BLOOD_CACHE_DIR")
        tools = ("git", "tar", "cp", "chmod", "sha256sum", "find")
        paths = self.env["PATH"].split(os.pathsep)
        paths.extend(str(Path(executable(tool)).parent) for tool in tools)
        self.env["PATH"] = os.pathsep.join(dict.fromkeys(paths))
        self.env.update(SANGULUM_HOME=str(self.home), GIT_OPTIONAL_LOCKS="0")
        self.objects = {}
        self.runs = {}
        self.used_paths = set()
        self.pending = {}
        self.sequence = 0
        self.verified_streams = None

    def private(self, value: str | Path, *, log=False) -> Path:
        path = Path(value)
        require(path.is_absolute() and path.resolve(strict=True) == path and self.home in path.parents,
                f"Expected a private engine path: {path}")
        require(path.is_file() if log else path.is_dir(), f"Wrong engine path type: {path}")
        return path

    def validate_object(self, data, name, operation, parent, argv):
        previous = self.objects.get(name)
        fresh = operation in ("prepare", "fork", "replay")
        require(fresh == (previous is None), "Unexpected object name reuse")
        base = operation == "prepare" if fresh else previous["kind"] == "base"
        parent_id = parent["id"] if parent else (previous["parent_id"] if previous else "")
        require(data["kind"] == ("base" if base else "branch") and data["state"] == "ready"
                and data["parent_id"] == parent_id and data["revision"] == self.revision,
                "Wrong object, revision or parent")
        require(data["copy_mode"] in (("import",) if base else ("full", "reflink")), "Unknown copy mode")
        require(data.get("backend", "directory") == "directory", "Unexpected backend")
        require(integer(data["duration_ns"]), "Invalid operation timing")
        caps = data["capabilities"]
        require(caps["filesystem_snapshot"] is True and all(
            caps[k] is False for k in ("hardware_isolation", "memory_snapshot", "process_resume")
        ), "Unexpected engine capabilities")
        roots = [self.private(path) for path in object_roots(data)]
        if fresh:
            require(data["id"] not in [item["id"] for item in self.objects.values()], "Reused object ID")
            for path in roots:
                require(all(path != other and path not in other.parents and other not in path.parents
                            for other in self.used_paths), "Overlapping engine roots")
                self.used_paths.add(path)
        else:
            require(all(data[k] == previous[k] for k in ("id", "workspace_path", "copy_mode"))
                    and all(data["env"][k] == previous["env"][k] for k in ROOTS),
                    "Engine object changed identity")
        old = [] if fresh else previous["runs"]
        records = history(data, [{k: r[k] for k in RUN_FIELDS} for r in old], argv)
        require(data["runs"][:len(old)] == old and (not records or data["run"] == data["runs"][-1]),
                "Inconsistent run evidence")
        if argv is None:
            require(data["ok"], "Operation failed without a command")
            self.objects[name] = data
            return
        run = records[-1]
        require(run["run_id"] not in self.runs, "Reused run ID")
        for stream in ("stdout", "stderr"):
            src = self.private(run[f"{stream}_path"], log=True)
            require(src not in self.used_paths, "Reused log path")
            self.used_paths.add(src)
            with self.open_log(stream, "xb") as copy:
                raw = src.read_bytes()
                require(copy.write(raw) == len(raw), "Short log copy")
        self.runs[run["run_id"]] = run
        self.objects[name] = data
        self.pending.pop(name, None)

    def call(self, operation, name, *, parent=None, argv=None, run_id=None, expected_exit=0):
        if self.evidence is not None:
            self.evidence.check()
        require(digest(Path(self.path)) == self.sha256, "Engine executable changed")
        require((operation == "replay") == (run_id is not None), "Expected a run ID only for replay")
        require(not expected_exit or operation in ("exec", "replay"), "Expected failure requires a command")
        recovery = operation == "inspect" and name in self.pending
        options = [operation]
        if operation == "prepare":
            options += ["--source", str(ROOT), "--rev", self.revision, "--name", name]
        elif operation == "fork":
            options += [parent["name"], "--name", name]
        elif operation == "replay":
            require(argv is None and run_id in self.runs, "Replay requires a known run ID only")
            options += [run_id, "--name", name]
        else:
            options += [name]
        options.append("--json")
        if argv is not None:
            options += ["--", *argv]
        limit = self.cleanup_deadline if recovery or operation == "drop" else self.deadline
        remaining = limit - time.monotonic()
        if recovery:
            remaining = min(remaining, 1)
        if operation == "drop":
            require(name not in self.pending and self.objects[name]["kind"] == "branch",
                    "Cannot drop a base or a branch with unread results")
            remaining = min(remaining, 3)
        if remaining <= 0:
            raise TimeoutError("Elapsed budget exhausted")
        self.sequence += 1
        self.verified_streams = None
        if operation == "exec":
            self.pending[name] = argv
        invocation = [self.path, *options]
        raw = command(invocation, self.directory, self.env, timeout=remaining)
        self.last_usage = {k: raw[k] for k in ("user_s", "system_s", "peak_rss_kib")}
        line = json.dumps({"sequence": self.sequence, **raw}) + "\n"
        if self.evidence is None:
            with (self.directory / "operations.jsonl").open("a") as out:
                out.write(line)
        else:
            self.evidence.operation(line.encode())
        if self.verify_invocation is not None:
            self.verify_invocation(raw, invocation)
        if raw["timed_out"] and not raw["stdout"]:
            raise TimeoutError(f"{operation} exceeded the elapsed budget")
        data = envelope(raw["stdout"], operation, raw["exit"])
        if data["ok"] and operation != "replay":
            check_operation(data, raw["elapsed_ns"])
        require(data["name"] == name and isinstance(data["id"], str) and data["id"], "Wrong name or ID")
        if operation == "drop":
            require(data["ok"] and data["state"] == "dropped" and data["id"] == self.objects[name]["id"],
                    "Drop did not confirm the requested branch")
        else:
            replay_of = self.runs.get(run_id)
            expected_argv = replay_of["argv"] if replay_of is not None else argv
            if recovery:
                expected_argv = self.pending[name]
            self.validate_object(data, name, operation, parent, expected_argv)
            if expected_argv is not None and not recovery:
                check_result(data, raw["exit"], expected_exit, replay_of)
                if data["ok"] and operation in ("prepare", "exec"):
                    streams = self.streams()
                    check_run(data, streams)
                    self.verified_streams = streams
        require(not raw["timed_out"], "Operation exceeded elapsed budget")
        return data

    def open_log(self, stream, mode):
        name = f"{self.sequence:03}.{stream}"
        if self.evidence is not None:
            return self.evidence.open_log(name, mode)
        return (self.logs / name).open(mode)

    def streams(self) -> tuple[str, str]:
        if self.verified_streams is not None:
            return self.verified_streams
        with self.open_log("stdout", "rb") as out, self.open_log("stderr", "rb") as err:
            return out.read().decode(), err.read().decode()

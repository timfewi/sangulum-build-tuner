"""Admission and trial disposal for one serial client in a fresh private CLI v1 home."""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time

from admission import JOB, MIB, RESERVATIONS, check_limits, collect, policy_options, release_need
from baseline import command, resources
from engine import envelope, integer, object_bytes, require
from evidence import DIRECTORY, private
from prepare import PACKAGE_DIR, decode
from self_build import cli_usage, estimates
from workload import digest


COPY_MIB = 192
PROOF_MIB = 1
PHASES = ("build", "test", "probe")
INVENTORY = ("name", "id", "kind", "backend", "workspace_path", "run_ids")


def plan(caps):
    return dict(requested=caps, minimum=release_need("prepared", 1),
                policy={"workers": 1, **caps, **JOB}, visible=None, feedback=None, reservations=None,
                decision="pending", last_check=None, blocked_by=[], checks=0, policy_state="unknown",
                usage=dict(observed_bytes=None, max_observed_bytes=None, collected_inputs=0,
                           cli_cpu_ms=None, peak_rss_kib=None))


class AgentAdmission:
    def __init__(self, evidence, report):
        self.evidence, self.report = evidence, report
        self.directory = evidence.path
        self.data = report["admission"]
        self.caps = self.data["requested"]
        self.usage = self.data["usage"]
        self.copy_mib = COPY_MIB
        self.cpu_us = 0
        self.collected = set()
        self.logs = {}
        self.drop = None
        self.owned = False

    @contextmanager
    def gate(self, label):
        previous = self.report["stage"]
        self.report["stage"] = "admission"
        self.data.update(last_check=label, decision="rejected", blocked_by=[label])
        yield
        self.data.update(decision="accepted", blocked_by=[])
        self.data["checks"] += 1
        self.report["stage"] = previous

    def capacity(self, observed=0, demand=0):
        self.data.update(visible=None, required_free_mib=demand, blocked_by=["capacity"])
        visible = estimates(resources(strict=True), self.directory, admission=True)
        self.data["visible"] = visible
        available = visible | {"disk_mib": visible["disk_mib"] + observed // MIB}
        blocked = [key for key, value in self.caps.items()
                   if not self.data["minimum"][key] <= value <= available[key]]
        if observed + demand * MIB > self.caps["disk_mib"] * MIB and "disk_mib" not in blocked:
            blocked.append("disk_mib")
        if blocked:
            self.data["blocked_by"] = blocked
            raise ValueError("Insufficient release capacity")

    def preflight(self):
        with self.gate("capacity"):
            self.evidence.check()
            self.capacity(demand=self.data["minimum"]["disk_mib"])

    def verify_home(self):
        self.evidence.check()
        engine = self.engine
        home = self.directory / "engine"
        info = os.fstat(self.home_fd)
        private(info, 0o700)
        require(engine.evidence is self.evidence and engine.directory == self.directory
                and engine.home == home and engine.env["SANGULUM_HOME"] == str(home)
                and os.path.samestat(info, engine.created_home) and os.path.samestat(info, home.lstat()),
                "Unexpected project home")
        require(digest(Path(engine.path)) == engine.sha256, "Engine changed")
        require(not self.evidence.interrupted and time.monotonic() < engine.deadline, "Admission timed out")

    def verify_invocation(self, raw, argv):
        self.verify_home()
        require(raw["cwd"] == str(self.directory) and raw["argv"] == argv and raw["env"] == self.engine.env
                and raw["timed_out"] is False and integer(raw["exit"]), "Unexpected CLI invocation")

    def control(self, label, operation, *options):
        self.data.update(last_check=label, blocked_by=[operation])
        engine = self.engine
        self.verify_home()
        left = engine.deadline - time.monotonic()
        require(left > 0, "Admission deadline exhausted")
        argv = [engine.path, operation, *options, "--json"]
        raw = command(argv, self.directory, engine.env, timeout=left)
        record = {k: v for k, v in raw.items() if k not in ("cwd", "env")}
        line = json.dumps(dict(label=label, after_operation=engine.sequence, **record)) + "\n"
        self.evidence.operation(line.encode(), name="admission.jsonl")
        self.verify_invocation(raw, argv)
        data = envelope(raw["stdout"], operation, raw["exit"])
        require(data["ok"] and all(data.get(k) is None for k in ("run", "work", "vm")),
                "Unexpected control operation")
        return data

    def limits(self, label, *options, enabled=True, full=True, demand=0):
        self.data.update(policy_state="unknown", available_width=None, reservations=None)
        reply = self.control(label, "limits", *options)
        if all(integer(reply.get(k)) for k in RESERVATIONS):
            self.data["reservations"] = {k: reply[k] for k in RESERVATIONS}
        observed = reply.get("observed_bytes")
        if integer(observed):
            self.usage["observed_bytes"] = observed
            self.usage["max_observed_bytes"] = max(self.usage["max_observed_bytes"] or 0, observed)
        policy = self.data["policy"] if enabled else None
        check_limits(reply, policy, self.caps["disk_mib"], clearing=label == "clear", full=full)
        self.data.update(policy_state="enabled" if enabled else "disabled", available_width=reply["available_width"])
        if enabled or label == "before-set":
            self.capacity(observed, demand)

    def empty_preview(self, label):
        preview = self.control(label, "gc", "--dry-run")
        require(preview["dry_run"] is True and preview["candidates"] == preview["collected"] == [],
                "Unexpected residual inputs")

    @contextmanager
    def session(self, engine):
        self.engine = engine
        self.home_fd = None
        try:
            self.start()
            yield
        finally:
            if self.home_fd is not None:
                os.close(self.home_fd)

    def start(self):
        with self.gate("home"):
            engine = self.engine
            self.home_fd = os.open("engine", DIRECTORY, dir_fd=self.evidence.folders[""])
            self.verify_home()
            require(not self.owned and engine.admission is None and not os.listdir(self.home_fd)
                    and not engine.objects and not engine.pending and not engine.runs and engine.sequence == 0,
                    "Expected a new engine home")
            self.limits("initial", enabled=False)
            self.inventory("inventory")
            self.empty_preview("initial-preview")
            self.limits("before-set", enabled=False)
            self.limits("set", *policy_options(self.data["policy"]))
            self.limits("ready")
            self.owned = True
            self.data["admitted_width"] = self.data["available_width"]
            self.data["feedback"] = [min(self.caps["cpu"], 256), min(self.caps["memory_mib"], MIB),
                                     min(self.caps["disk_mib"], MIB)]
            engine.admission = self
            engine.verify_invocation = self.verify_invocation

    def require_owner(self):
        require(self.owned and self.engine.admission is self, "Policy ownership not established")

    def check(self, label, copies):
        with self.gate(label):
            self.require_owner()
            demand = copies * self.copy_mib + JOB["job_disk_mib"] + PROOF_MIB
            self.limits(label, demand=demand)
            self.verify_home()

    def before(self, operation, name, parent):
        if operation == "prepare":
            self.check("prepare-" + name, 5 if name == "original" else 4)
            return
        source = parent if operation == "fork" else self.engine.objects[name]
        self.copy_mib = max(self.copy_mib, (object_bytes(source) + MIB - 1) // MIB + 1)
        copies = 4 if operation == "fork" else len(PHASES) - len(source["run_ids"])
        require(copies > 0, "Unexpected release operation")
        self.check(operation, copies)

    def decision(self):
        self.check("decision", 4)

    def account(self):
        cpu, rss = cli_usage(self.engine.last_usage)
        self.cpu_us += round(cpu * 1_000_000)
        self.usage["cli_cpu_ms"] = self.cpu_us // 1000
        self.usage["peak_rss_kib"] = max(self.usage["peak_rss_kib"] or 0, rss)

    def verify_logs(self, ids):
        for key in ids:
            for name, expected in self.logs[key].items():
                with self.evidence.open_log(name, "rb") as stream:
                    require(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "Copied log changed")

    @contextmanager
    def work(self, operation, name, parent):
        self.before(operation, name, parent)
        self.engine.last_usage = None
        try:
            yield
        except BaseException:
            self.data.update(decision="operation_failed", blocked_by=[operation])
            if self.engine.last_usage is not None:
                self.account()
            raise
        with self.gate("after-" + operation):
            self.account()
            obj = self.engine.objects[name]
            if obj["run"] is not None:
                run = obj["run"]
                self.logs[run["run_id"]] = {f"{self.engine.sequence:03}.{k}": run[k + "_sha256"]
                                            for k in ("stdout", "stderr")}
            if operation == "prepare" and name == "original":
                cwd = Path(obj["workspace_path"]) / PACKAGE_DIR
                stdout, _ = self.engine.streams()
                require(all(decode(line)["cwd"] == str(cwd) for line in stdout.splitlines()),
                        "Unexpected setup working directory")
            self.limits("after-" + operation, full=False)

    def inventory(self, label, branch=None):
        expected = [obj for obj in self.engine.objects.values() if obj["kind"] == "base" or obj is branch]
        objects = self.control(label, "list")["objects"]
        require(isinstance(objects, list) and len(objects) == len(expected)
                and all(any(all(obj[k] == item[k] for k in INVENTORY) and obj.get("state", "ready") == "ready"
                            for obj in objects) for item in expected), "Unexpected retained inventory")

    @contextmanager
    def dropping(self, name):
        prior = {k: self.data[k] for k in ("decision", "last_check", "blocked_by")}
        with self.gate("drop"):
            self.require_owner()
            branch = self.engine.objects[name]
            require(self.drop is None and branch["kind"] == "branch" and not self.engine.pending,
                    "Unresolved or unexpected drop")
            self.inventory("before-drop", branch)
            self.empty_preview("before-drop-preview")
            self.limits("drop-ready", full=False, demand=PROOF_MIB)
            self.verify_home()
            self.data.update(last_check="drop", blocked_by=["drop"])
            yield
            self.limits("dropped", full=False)
            self.inventory("bases-" + name)
        if prior["decision"] != "accepted":
            self.data.update(prior)

    def dropped(self, receipt, branch):
        fields = (*INVENTORY, "parent_id", "revision", "source_mode", "archive_sha256", "copy_mode",
                  "env", "runs", "run", "vm", "work")
        require(receipt["state"] == "dropped" and all(
            json.dumps(receipt[k], sort_keys=True) == json.dumps(branch[k], sort_keys=True) for k in fields
        ), "Unexpected drop receipt")
        self.drop = receipt

    def retire(self, sample):
        with self.gate("inputs"):
            self.require_owner()
            name, drop = sample["branch"], self.drop
            ids = [sample[phase + "_id"] for phase in PHASES]
            protected = {obj["id"] for obj in self.engine.objects.values()} | {self.report["setup"]["run_id"]}
            require(sample["verified"] is True and drop is not None
                    and drop["name"] == name and drop["id"] == sample["id"]
                    and drop["kind"] == "branch" and drop["backend"] == "directory" and drop["run_ids"] == ids
                    and [run["input_id"] for run in drop["runs"]] == ids
                    and [run["run_id"] for run in drop["runs"]] == ids and self.collected.isdisjoint(ids)
                    and protected.isdisjoint(ids) and all(key in self.engine.runs for key in ids),
                    "Unverified trial inputs")

            def before_collect():
                self.inventory("gc-bases-" + name)
                self.limits("gc-ready", full=False)
                self.verify_logs(ids)

            collect(self.control, name, ids, before_collect=before_collect)
            self.collected.update(ids)
            self.usage["collected_inputs"] = len(self.collected)
            self.drop = None
            self.empty_preview("residual-" + name)
            self.limits("retired")

    def finish(self, experiment):
        with self.gate("final"):
            self.require_owner()
            samples = self.report["samples"]
            require(self.drop is None and not self.engine.pending and samples
                    and all(sample["verified"] is True for sample in samples)
                    and len(self.collected) == len(samples) * len(PHASES)
                    and set(self.engine.runs) == self.collected | {self.report["setup"]["run_id"]},
                    "Incomplete trial retirement")
            bases = {b["id"] for b in (experiment.base, experiment.unbuilt) if b}
            require(bases == {o["id"] for o in self.engine.objects.values() if o["kind"] == "base"},
                    "Unexpected base")
            self.verify_logs(self.engine.runs)
            self.inventory("retained")
            self.empty_preview("final-preview")
            self.limits("final")
            self.limits("clear", "--clear", enabled=False)
            self.owned = False
            self.limits("disabled", enabled=False)

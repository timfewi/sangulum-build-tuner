"""Agent admission through the real v1 client with scripted commands and model replies."""

import contextlib
import hashlib
import io
import json
import sys
from unittest.mock import Mock, patch

import agent
from admission import MIB
from self_build import SelfBuildEngine
from test_agent import PRIVATE
from test_agent_cli import AgentCase, MODULES
from test_tuner import idle


FLAGS = ("--cpu", "2", "--memory-mib", "1024", "--disk-mib", "1280")
POLICY = dict(workers=1, cpu=2, memory_mib=1024, disk_mib=1280, job_cpu=1, job_memory_mib=384, job_disk_mib=256)


class BudgetTests(AgentCase):
    def setUp(self):
        super().setUp()
        self.host = dict(affinity=list(range(4)), memory_bytes=2048 * MIB, cgroup_limits=[])
        self.disk = Mock(free=4096 * MIB)
        self.enterContext(patch("agent_admission.resources", return_value=self.host))
        self.enterContext(patch("self_build.shutil.disk_usage", return_value=self.disk))
        self.enterContext(patch("agent_admission.command", side_effect=self.control))
        self.enterContext(patch("engine.command", side_effect=self.operation))
        self.change = self.damage = None

    def experiment(self, evidence, path, deadline, report):
        experiment = super().experiment(evidence, path, deadline, report)
        directory = evidence.path
        self.report = report
        self.policy, self.inputs, self.operations, self.controls = None, [], [], []
        with patch("engine.environment", return_value={"PATH": "", "BLOOD_CACHE_DIR": ""}), \
                patch("engine.executable", return_value=sys.executable):
            client = SelfBuildEngine(path, directory, "revision", deadline, evidence=evidence)
        client.archive_sha256 = "a" * 64
        self.engine.home = client.home
        self.project = experiment.engine = client
        if self.fault == "nonempty":
            (client.home / "unrelated").touch()
        if self.fault == "replaced":
            client.home.rename(directory / "saved")
            client.home.mkdir(mode=0o700)
        if self.fault == "foreign-ledger":
            (directory / "admission.jsonl").symlink_to(self.directory / "foreign")
        return experiment

    def run_record(self, name, argv, duration, key):
        run = dict(run_id=key, input_id=key if name != "original" else "", argv=argv,
                   started_at_ns=1, finished_at_ns=duration + 1, duration_ns=duration, result="success",
                   exit_code=0, launch_failed=False, changes_error="", evidence_error="",
                   workspace_sha256="b" * 64, output_sha256="c" * 64)
        for stream, text in zip(("stdout", "stderr"), self.engine.streams(), strict=True):
            if self.fault == "setup-cwd" and name == "original" and stream == "stdout":
                text = "\n".join(json.dumps(json.loads(line) | {"cwd": PRIVATE}) for line in text.splitlines())
            path = self.project.home / f"{key}.{stream}"
            path.write_text(text)
            run[stream + "_path"] = str(path)
            run[stream + "_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        if self.fault == "log-hash" and name != "original":
            run["stderr_sha256"] = "0" * 64
        return run

    def operation(self, argv, directory, env, timeout):
        op = argv[1]
        self.assertEqual((argv[0], directory, env["SANGULUM_HOME"]),
                         (self.project.path, self.project.directory, str(self.project.home)))
        self.assertGreater(timeout, 0)
        index = argv.index("--json")
        command = argv[index + 2:] if len(argv) > index + 1 else None
        if command:
            self.assertEqual(argv[index + 1], "--")
        name = argv[argv.index("--name") + 1] if op in ("fork", "prepare") else argv[2]
        parent = self.engine.objects[argv[2]] if op == "fork" else None
        self.operations.append((op, name, self.policy))
        raw = dict(argv=argv, cwd=str(directory), env=env, timed_out=False, user_s=0.01,
                   system_s=0.01, peak_rss_kib=4096, elapsed_ns=2_000_000_000)
        if self.fault == "refused" and op == "exec":
            reply = dict(schema_version=1, operation=op, ok=False, error=dict(code="resource_limit", message=PRIVATE))
            return dict(stdout=json.dumps(reply), exit=1, **raw)
        if self.fault == "drop" and op == "drop":
            raise TimeoutError(PRIVATE)
        response = self.engine.call(op, name, parent=parent, argv=command)
        if command:
            duration = response["run"]["duration_ns"]
        obj = self.engine.objects[name]
        if op in ("fork", "prepare"):
            caps = dict(filesystem_snapshot=True, memory_snapshot=False,
                        hardware_isolation=False, process_resume=False)
            obj.update(kind="branch" if op == "fork" else "base", backend="directory",
                       run_ids=[], runs=[], run=None, state="ready", parent_id=parent["id"] if parent else "",
                       copy_mode="full" if parent else "import", revision=self.project.revision, capabilities=caps,
                       archive_sha256=self.project.archive_sha256, source_mode="git_archive", vm=None, work=None)
        if command:
            key = f"input-{name}-{len(obj['runs'])}"
            if self.fault == "base-id" and op == "exec" and not obj["runs"]:
                key = "original"
            obj["run"] = self.run_record(name, command, duration, key)
            obj["run_ids"].append(key)
            obj["runs"].append(obj["run"])
            obj["duration_ns"] = duration + 1
        if op == "exec":
            raw.update(self.engine.last_usage)
            if self.fault == "exec-cwd":
                raw["cwd"] = PRIVATE
            if self.fault == "bad-time":
                raw["elapsed_ns"] = 1
        if self.fault == "bad-usage":
            raw["peak_rss_kib"] = True
        if op == "drop":
            obj["state"] = "dropped"
            self.inputs.extend(obj["run_ids"])
            if self.damage:
                self.damage(obj)
        data = dict(schema_version=1, operation=op, ok=True, **obj)
        return dict(stdout=json.dumps(data), exit=0, **raw)

    def control(self, argv, directory, env, timeout):
        op = argv[1]
        label = self.report["admission"]["last_check"]
        self.controls.append((label, argv[1:]))
        self.assertEqual((argv[0], argv[-1], env["SANGULUM_HOME"]),
                         (self.project.path, "--json", str(directory / "engine")))
        self.assertGreater(timeout, 0)
        if op == "limits":
            if argv[2] == "--set":
                pairs = zip(argv[3:-1:2], argv[4:-1:2], strict=True)
                self.policy = {k[2:].replace("-", "_"): int(v) for k, v in pairs}
            elif argv[2] == "--clear":
                self.assertIsNotNone(self.policy)
                self.policy = None
            else:
                self.assertEqual(argv[2:], ["--json"])
            reply = idle(self.policy, observed_bytes=None if label == "clear" else 10 * MIB)
        elif op == "list":
            reply = dict(objects=[o for o in self.engine.objects.values() if o["state"] == "ready"])
        else:
            self.assertEqual(op, "gc")
            preview = argv[2] == "--dry-run"
            self.assertIn(argv[2:], (["--dry-run", "--json"], ["--collect", "--json"]))
            reply = dict(dry_run=preview, candidates=self.inputs, collected=[] if preview else self.inputs)
            if not preview:
                if self.fault == "gc-timeout":
                    raise TimeoutError(PRIVATE)
                self.inputs = []
        data = dict(schema_version=1, operation=op, ok=True, **reply)
        if self.change:
            self.change(label, data)
        text = json.dumps(data)
        if self.fault == "duplicate-field":
            text = '{"schema_version":1,' + text[1:]
        cwd = PRIVATE if self.fault == "control-cwd" else str(directory)
        return dict(stdout=text, exit=0 if data["ok"] else 1, timed_out=False, argv=argv, cwd=cwd, env=env)

    def rejected(self, *script, **kwargs):
        data = self.invoke(*script, budget=kwargs.pop("budget", FLAGS), **kwargs)
        self.assertEqual(data["status"], "incomplete")
        self.assertIsNone(data["finalist"])
        self.assertIsNone(data["recommendation"])
        self.assertNotIn("input-trial", self.stdout)
        self.assertEqual(data["admission"], self.ledger["admission"])
        return data

    def test_all_or_none_canonical_bounded_and_unique_in_both_modes(self):
        base = ["agent", "--engine", sys.executable, "--output", str(self.directory)]
        for mode in (["--offline"], ["--sprite-model", "provider/model"]):
            upper = ["--cpu=65536", "--memory-mib=1073741824", "--disk-mib=1073741824"]
            with patch.object(sys, "argv", base + mode + upper):
                args = agent.parse_args()
                self.assertEqual(args.budget, dict(cpu=65536, memory_mib=1 << 30, disk_mib=1 << 30))
                self.assertEqual(args.seconds, 75)
            for i, flag in enumerate(FLAGS[::2]):
                for bad in ("0", "01", "-1", "+1", "1.0", "1e3", " 1", "１", "65537" if i == 0 else "1073741825",
                            None, "duplicate"):
                    args = list(FLAGS)
                    if bad is None:
                        del args[2*i:2*i+2]
                    elif bad == "duplicate":
                        args.append(flag + "=1")
                    else:
                        args[2*i+1] = bad
                    with self.subTest(mode=mode, flag=flag, bad=bad), patch.object(sys, "argv", base + mode + args), \
                            contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                        agent.parse_args()
                    self.assertEqual(caught.exception.code, 2)

    def test_omission_in_both_modes_keeps_all_replay_inputs_without_policy_calls(self):
        for offline in (True, False):
            data = self.invoke("try_4", "confirm", offline=offline)
            self.assertEqual(data["status"], "confirmed")
            self.assertNotIn("admission", data)
            self.assertFalse(self.controls)
            self.assertFalse((self.run_dir / "admission.jsonl").exists())
            self.assertEqual(len(self.inputs), 3 * data["verified_trials"])
            self.assertEqual(data["model_calls"], 0 if offline else 2)

    def test_malformed_visible_limits_fail_before_work(self):
        for limits in ({"cpu.max": "max 0"}, {"cpu.max": "max broken"}, {"cpu.max": "+200000 100000"},
                       {"memory.max": "1_073_741_824"}, {"memory.max": "unknown"}):
            with self.subTest(limits=limits):
                self.host["cgroup_limits"] = [limits]
                result = self.rejected()
                self.assertEqual(result["admission"]["last_check"], "capacity")
                self.assertIsNone(result["admission"]["visible"])
                self.admit.assert_not_called()
                self.http.assert_not_called()

    def test_visible_resources_and_prepared_floor_precede_checkout_and_connector(self):
        for key, value in (("cpu", "5"), ("memory_mib", "639"), ("memory_mib", "2049"),
                           ("disk_mib", "1279"), ("disk_mib", "4097")):
            flags = list(FLAGS)
            flags[flags.index("--" + key.replace("_", "-")) + 1] = value
            with self.subTest(key=key, value=value):
                data = self.rejected(budget=flags)
                self.assertEqual(data["admission"]["blocked_by"], [key])
                self.assertEqual(data["admission"]["requested"][key], int(value))
                self.assertEqual(data["model_calls"], 0)
                self.admit.assert_not_called()
        self.host["cgroup_limits"] = [{"cpu.max": "50000 100000", "memory.max": str(512 * MIB)}]
        data = self.rejected(budget=("--cpu=1", *FLAGS[2:]), human=True)
        self.assertEqual(data["admission"]["blocked_by"], ["cpu", "memory_mib"])
        self.assertIn("Blocked by: cpu, memory_mib", self.stdout)
        self.http.assert_not_called()
        self.discover.assert_not_called()

    def test_no_build_or_inference_on_unsupported_busy_or_inconsistent_policy(self):
        for stage, damage in (
            ("initial", dict(ok=False, error=dict(code="unsupported", message=PRIVATE))),
            ("initial", dict(schema_version=2)), ("initial", dict(enabled=True, policy=POLICY)),
            ("initial", dict(schema_version=True)), ("initial", dict(operation="gc")),
            ("initial", dict(active_slots=1)), ("inventory", dict(objects=[PRIVATE])),
            ("initial-preview", dict(candidates=[PRIVATE])), ("set", dict(available_width=0)),
            ("before-set", dict(enabled=True, policy=POLICY)), ("before-set", dict(reserved_cpu=1)),
            ("set", dict(policy=POLICY | {"cpu": True})), ("ready", dict(policy=POLICY | {"extra": 1})),
            ("ready", dict(reserved_disk_mib=1)), ("ready", dict(observed_bytes=0)),
            ("prepare-original", dict(available_width=0, observed_bytes=1200 * MIB)),
        ):
            with self.subTest(stage=stage, damage=damage):
                self.change = lambda label, data: data.update(damage) if label == stage else None
                result = self.rejected()
                self.assertEqual((result["stage"], result["admission"]["last_check"]), ("admission", stage))
                self.assertEqual(result["admission"]["decision"], "rejected")
                self.assertFalse(self.operations or self.posts)
                self.assertEqual(self.controls[-1][0], stage)
        for self.fault in ("nonempty", "replaced"):
            self.assertEqual(self.rejected()["admission"]["last_check"], "home")
            self.assertFalse(self.controls)
        self.fault = "duplicate-field"
        self.assertEqual(self.rejected()["admission"]["last_check"], "initial")
        self.assertFalse(self.operations or self.posts)

    def test_policy_must_survive_every_writer_and_decision_boundary(self):
        for stage, steps in (("after-prepare", 0), ("after-fork", 0), ("after-exec", 1), ("decision", 3)):
            with self.subTest(stage=stage):
                self.change = lambda k, d: d.update(policy=POLICY | {"job_cpu": 2}) if k == stage else None
                result = self.rejected()
                self.assertEqual((result["model_calls"], len(self.engine.steps)), (0, steps))
                self.assertEqual(result["admission"]["last_check"], stage)
                self.assertEqual(self.policy, POLICY)
        self.change = lambda k, d: d.update(active_slots=1) if k == "prepare-unbuilt" else None
        result = self.rejected("try_fresh")
        self.assertEqual((result["model_calls"], result["verified_trials"]), (1, 1))
        self.assertEqual(result["admission"]["reservations"]["active_slots"], 1)
        self.assertNotIn("unbuilt", self.project.objects)
        self.assertEqual(self.policy, POLICY)

    def test_replaced_home_before_collection_and_clear_stops_mutation(self):
        for stage in ("initial-preview", "drop-ready", "gc-ready", "final"):
            def replace(label, data):
                if label == stage:
                    self.project.home.rename(self.project.directory / "saved")
                    self.project.home.mkdir(mode=0o700)
                    (self.project.home / "unrelated").write_text("keep")

            self.change = replace
            result = self.rejected("try_4", "stop")
            self.assertEqual(result["admission"]["last_check"], stage)
            self.assertEqual(self.controls[-1][0], stage)
            self.assertEqual((self.project.home / "unrelated").read_text(), "keep")
            if stage != "final":
                self.assertFalse(any("--collect" in args for _, args in self.controls))
            self.assertFalse(any("--clear" in args for _, args in self.controls))

    def test_offline_ten_trials_retire_only_verified_inputs_and_clear_after_idle(self):
        data = self.invoke(offline=True, budget=FLAGS, human=True)
        self.assertEqual((data["status"], data["verified_trials"], data["model_calls"]), ("confirmed", 10, 0))
        self.assertTrue(all(policy == POLICY for _, _, policy in self.operations))
        self.assertEqual([op for op, _, _ in self.operations].count("exec"), 30)
        labels = [label for label, _ in self.controls]
        self.assertEqual(labels[:7], ["initial", "inventory", "initial-preview", "before-set",
                                     "set", "ready", "prepare-original"])
        self.assertEqual(labels[-5:], ["retained", "final-preview", "final", "clear", "disabled"])
        self.assertEqual((labels.count("fork"), labels.count("exec"), labels.count("retired")), (10, 30, 10))
        self.assertEqual(sum("--collect" in args for _, args in self.controls), 10)
        self.assertEqual((labels.count("after-prepare"), labels.count("after-fork"),
                          labels.count("after-exec"), labels.count("gc-ready")), (1, 10, 30, 10))
        self.assertEqual(labels.count("decision"), 3)
        self.assertEqual(data["admission"]["requested"], dict(cpu=2, memory_mib=1024, disk_mib=1280))
        self.assertEqual(data["admission"]["policy"], POLICY)
        self.assertEqual(data["admission"]["reservations"], dict(active_slots=0, reserved_cpu=0,
                                                                reserved_memory_mib=0, reserved_disk_mib=0))
        self.assertEqual(data["admission"]["decision"], "accepted")
        controls = [json.loads(line) for line in (self.run_dir / "admission.jsonl").read_text().splitlines()]
        self.assertEqual([c["label"] for c in controls], labels)
        self.assertTrue(all("env" not in c and "cwd" not in c for c in controls))
        self.assertIsNone(self.policy)
        self.assertFalse(self.inputs)
        self.assertTrue((self.project.home / "original").is_dir())
        self.assertEqual(data["admission"]["policy_state"], "disabled")
        self.assertEqual(data["admission"]["usage"], dict(observed_bytes=10*MIB, max_observed_bytes=10*MIB,
                         collected_inputs=30, cli_cpu_ms=7720, peak_rss_kib=8192))
        self.assertIn("not hard limits", self.stdout)
        self.assertIn("Latest Engine reservations: 0 slots", self.stdout)
        self.assertNotIn("input-trial", self.stdout)
        self.http.assert_not_called()

    def test_minimum_and_fresh_policy_keep_bounded_feedback_and_both_bases(self):
        flags = ("--cpu=1", "--memory-mib=640", "--disk-mib=1280")
        data = self.invoke("try_fresh", "try_4", "confirm", budget=flags, real=bool(MODULES))
        self.assertEqual((data["recommendation"], data["model_calls"]), ("try_fresh", 3))
        self.assertEqual(data["admission"]["usage"]["collected_inputs"], 30)
        self.assertTrue((self.project.home / "unbuilt").is_dir())
        self.assertTrue((self.project.home / "original").is_dir())
        for request in self.posts:
            value = json.loads(request["messages"][-1]["content"])
            self.assertEqual(value["machine"], [1, 640, 1280])
            self.assertEqual((request["max_tokens"], request["tool_choice"]), (64, "required"))
            tool, = request["tools"]
            self.assertEqual(tool["function"]["name"], "choose_step")
            self.assertEqual(tool["function"]["parameters"]["properties"]["action"]["enum"], value["allowed"])
            self.assertIn("capped project budgets", request["messages"][0]["content"])
            self.assertNotIn("admission", value)
        self.assertEqual([s for s, _ in self.controls].count("decision"), 3)
        self.assertTrue(all(p["workers"] == p["cpu"] == 1 for _, _, p in self.operations))

    def test_resource_loss_before_each_model_post_and_between_trials(self):
        for turn, key in enumerate(("cpu", "memory_mib", "disk_mib"), 1):
            def shrink(label, data):
                if label == "decision" and len(self.posts) == turn - 1:
                    if key == "disk_mib":
                        self.disk.free = 1024 * MIB
                    else:
                        control = {"cpu": {"cpu.max": "100000 100000"}, "memory_mib": {"memory.max": str(512*MIB)}}
                        self.host["cgroup_limits"] = [control[key]]

            self.change = shrink
            data = self.rejected("try_fresh", "try_4", "confirm")
            self.assertEqual((data["model_calls"], len(self.posts)), (turn - 1, turn - 1))
            self.assertEqual(data["admission"]["blocked_by"], [key])
            self.assertEqual(data["admission"]["last_check"], "decision")
            self.assertEqual(self.policy, POLICY)
            self.host["cgroup_limits"] = []
            self.disk.free = 4096 * MIB
        self.change = lambda k, d: d.update(policy=POLICY | {"workers": 2}) if k == "fork" and self.posts else None
        data = self.rejected("try_4")
        self.assertEqual((data["verified_trials"], data["model_calls"], len(self.engine.steps)), (1, 1, 3))
        self.assertEqual(self.policy, POLICY)

    def test_width_one_is_not_enough_for_fork_and_captured_inputs(self):
        for stage in ("fork", "exec", "decision"):
            self.change = lambda label, data: data.update(observed_bytes=900*MIB) if label == stage else None
            data = self.rejected()
            self.assertEqual(data["admission"]["blocked_by"], ["disk_mib"])
            self.assertEqual(data["admission"]["available_width"], 1)
            self.assertEqual(data["model_calls"], 0)
            self.assertFalse(list(self.project.home.glob("trial-*")))
            self.assertEqual(len(self.engine.steps), 3 if stage == "decision" else 0)

    def test_exec_rejection_still_drops_known_idle_branch_without_collect_or_clear(self):
        for self.fault in (None, "cached"):
            self.change = lambda k, d: d.update(reserved_cpu=1) if k == "exec" and self.engine.steps else None
            if self.fault:
                self.change = None
            data = self.rejected()
            self.assertEqual(data["model_calls"], 0)
            self.assertEqual(self.operations[-1][0], "drop")
            self.assertFalse(list(self.project.home.glob("trial-*")))
            self.assertFalse(any(k.startswith("collect-") for k, _ in self.controls))
            self.assertEqual(self.policy, POLICY)
            if not self.fault:
                self.assertEqual(data["admission"]["usage"]["cli_cpu_ms"], 290)
                self.assertEqual(data["admission"]["last_check"], "exec")

    def test_refused_exec_with_unresolved_history_never_drops_or_collects(self):
        self.fault = "refused"
        data = self.rejected()
        self.assertEqual(data["model_calls"], 0)
        self.assertEqual(self.operations[-1][0], "inspect")
        self.assertIn("trial-01", self.project.pending)
        self.assertTrue((self.project.home / "trial-01").is_dir())
        self.assertFalse(any("--collect" in args for _, args in self.controls))
        self.assertEqual(self.policy, POLICY)

    def test_gc_requires_exact_known_ids_receipt_and_empty_residual(self):
        for stage, damage in (("preview-trial-01", dict(candidates=[PRIVATE])),
                              ("preview-trial-01", dict(candidates=[])),
                              ("recheck-trial-01", dict(candidates=[PRIVATE])),
                              ("collect-trial-01", dict(candidates=[PRIVATE])),
                              ("collect-trial-01", dict(collected=[PRIVATE])),
                              ("residual-trial-01", dict(candidates=[PRIVATE]))):
            self.change = lambda label, data: data.update(damage) if stage == label else None
            data = self.rejected()
            self.assertEqual(self.controls[-1][0], stage)
            self.assertEqual(data["model_calls"], 0)
            self.assertEqual(self.policy, POLICY)
            self.assertEqual(len(self.inputs), 3 if stage.startswith(("preview", "recheck")) else 0)
        self.change = None
        self.damage = lambda obj: obj["runs"][0].update(input_id=PRIVATE)
        self.assertEqual(self.rejected()["admission"]["last_check"], "drop")
        self.assertFalse(any(k.startswith("collect-") for k, _ in self.controls))

    def test_no_collection_on_busy_changed_or_unrelated_state(self):
        for stage, damage in (("before-drop", dict(objects=[])), ("drop-ready", dict(reserved_cpu=1)),
                              ("before-drop-preview", dict(candidates=[PRIVATE])),
                              ("dropped", dict(active_slots=1)), ("bases-trial-01", dict(objects=[PRIVATE])),
                              ("gc-bases-trial-01", dict(objects=[])),
                              ("preview-trial-01", dict(candidates=[None, "other", 2])),
                              ("gc-ready", dict(enabled=False, policy=None, available_width=None)),
                              ("gc-ready", dict(reserved_memory_mib=1))):
            self.change = lambda label, data: data.update(damage) if stage == label else None
            result = self.rejected()
            self.assertEqual(result["model_calls"], 0)
            self.assertEqual(self.controls[-1][0], stage)
            self.assertFalse(any("--collect" in args for _, args in self.controls))
            self.assertEqual(self.policy, POLICY)
            if stage in ("before-drop", "before-drop-preview", "drop-ready"):
                self.assertTrue((self.project.home / "trial-01").exists())
        self.change = None
        self.fault = "base-id"
        self.assertEqual(self.rejected()["admission"]["last_check"], "inputs")
        self.assertFalse(any("--collect" in args for _, args in self.controls))

    def test_one_extra_input_among_three_known_ids_blocks_collection(self):
        def extra(label, data):
            if label == "preview-trial-01":
                data["candidates"].append(PRIVATE)

        self.change = extra
        data = self.rejected()
        self.assertEqual(data["model_calls"], 0)
        self.assertEqual(len(self.inputs), 4)
        self.assertIn(PRIVATE, self.inputs)
        self.assertEqual(self.policy, POLICY)
        self.assertFalse(any("--collect" in args for _, args in self.controls))

    def test_deadline_during_final_check_prevents_clear_and_withdraws_verdict(self):
        def expire(label, data):
            if label == "final":
                self.project.deadline = 0

        self.change = expire
        data = self.rejected("try_4", "confirm")
        self.assertEqual(data["verified_trials"], 8)
        self.assertEqual(self.controls[-1][0], "final")
        self.assertEqual(self.policy, POLICY)

    def test_failed_drop_collection_or_usage_stops_with_no_receipt_credit(self):
        for self.fault, stage in (("drop", "drop"), ("gc-timeout", "collect-trial-01"),
                                  ("bad-usage", "after-prepare")):
            result = self.rejected()
            self.assertEqual(result["admission"]["last_check"], stage)
            self.assertEqual(result["admission"]["usage"]["collected_inputs"], 0)
            self.assertEqual(result["model_calls"], 0)
            self.assertEqual(self.policy, POLICY)
            self.assertTrue((self.project.home / "original").is_dir())
            self.assertEqual(sum("--collect" in args for _, args in self.controls), int(self.fault == "gc-timeout"))

    def test_last_combined_regression_keeps_defaults_after_three_fresh_pairs(self):
        self.fault = "cycle"
        result = self.invoke("try_4", "confirm", budget=FLAGS)
        self.assertEqual((result["status"], result["recommendation"]), ("inconclusive", None))
        rows = [e for e in result["timeline"] if "phase" in e]
        self.assertEqual([e["strategy"] for e in rows[2:]],
                         ["try_4", "control", "control", "try_4", "try_4", "control"])
        self.assertEqual([e["meets_target"] for e in rows[2:] if e["strategy"] == "try_4"], [True, True, False])
        self.assertEqual(len({name for op, name, _ in self.operations if op == "fork"}), 8)
        self.assertIsNone(self.policy)

    def test_unknown_inventory_or_final_policy_error_withdraws_verdict(self):
        for stage, damage in (("retained", dict(objects=[])), ("final-preview", dict(candidates=[PRIVATE])),
                              ("final", dict(reserved_memory_mib=1)), ("final", dict(policy=POLICY | {"cpu": 3})),
                              ("clear", dict(enabled=True)), ("disabled", dict(active_slots=1))):
            self.change = lambda label, data: data.update(damage) if stage == label else None
            data = self.rejected("try_4", "confirm")
            self.assertEqual(data["verified_trials"], 8)
            self.assertEqual(self.controls[-1][0], stage)
            if stage not in ("clear", "disabled"):
                self.assertEqual(self.policy, POLICY)

    def test_completion_proof_headroom_and_expanding_roots(self):
        self.change = lambda k, d: d.update(observed_bytes=64*MIB) if k == "prepare-original" else None
        data = self.rejected(offline=True)
        self.assertEqual(data["admission"]["required_free_mib"], 1217)
        self.assertEqual(data["admission"]["blocked_by"], ["disk_mib"])
        self.assertFalse(self.operations)
        self.change = None
        with patch("agent_admission.object_bytes", return_value=256*MIB):
            data = self.rejected()
        self.assertEqual(data["admission"]["last_check"], "fork")
        self.assertFalse(self.engine.steps or self.posts)

    def test_cwd_timing_and_copied_logs_are_required_before_collection(self):
        for self.fault in ("control-cwd", "setup-cwd", "exec-cwd", "bad-time", "log-hash"):
            with self.subTest(fault=self.fault):
                data = self.rejected()
                self.assertFalse(self.posts)
                self.assertEqual(data["admission"]["usage"]["collected_inputs"], 0)
                self.assertFalse(any("--collect" in args or "--clear" in args for _, args in self.controls))

    def test_foreign_admission_ledger_is_never_followed(self):
        self.fault = "foreign-ledger"
        foreign = self.directory / "foreign"
        foreign.write_text(PRIVATE)
        self.rejected()
        self.assertTrue((self.run_dir / "admission.jsonl").is_symlink())
        self.assertEqual(foreign.read_text(), PRIVATE)
        self.assertFalse(self.operations or self.posts)

    def test_changed_copied_trial_log_blocks_collection(self):
        def damage(label, data):
            if label == "preview-trial-01":
                (self.project.directory / "logs/003.stdout").write_text(PRIVATE)

        self.change = damage
        self.rejected()
        self.assertEqual(len(self.inputs), 3)
        self.assertFalse(self.posts)
        self.assertFalse(any("--collect" in args for _, args in self.controls))
        self.assertEqual(self.policy, POLICY)

    def test_policy_change_during_inference_charges_the_attempt_without_dispatching_work(self):
        self.change = lambda k, d: d.update(reserved_cpu=1) if k == "after-decision" else None
        data = self.rejected("try_4")
        self.assertEqual((data["model_calls"], len(data["model_usage"]), data["verified_trials"]), (1, 1, 1))
        self.assertEqual(len(self.engine.steps), 3)
        self.assertEqual(self.policy, POLICY)

    def test_regression_switch_and_eligibility_first_with_budgets(self):
        data = self.invoke("try_2", self.switch, "confirm", budget=FLAGS)
        self.assertEqual((data["recommendation"], data["model_calls"], data["trials_left"]), ("try_fresh", 3, 0))
        self.search_ms = ((1000, 200), (700, 900), (1000, 200), (850, 200))
        data = self.invoke(offline=True, budget=FLAGS)
        self.assertEqual((data["recommendation"], data["model_calls"], data["trials_left"]), ("try_4", 0, 0))
        self.fault = "stale"
        self.assertEqual(self.rejected("try_fresh")["model_calls"], 1)

    def test_late_delivery_withdraws_success_without_a_second_attempt(self):
        class Output(io.StringIO):
            def flush(self):
                raise TimeoutError(PRIVATE)

        status, (run,) = self.dispatch("try_4", "confirm", budget=FLAGS, output=Output())
        self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "confirmed"))
        for name in ("experiment.json", "result.json"):
            result = json.loads((run / name).read_text())
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["recommendation"])

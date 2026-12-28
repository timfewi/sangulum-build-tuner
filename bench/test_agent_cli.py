"""Local agent contract: synthetic engine and gateway, optionally the installed Pi SDK."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import agent
import baseline
from engine import ROOTS
from evidence import Evidence
from pi_host import Bridge, compact, native_call
from prepare import PACKAGE_DIR, PROGRAM, commands
from self_build import SelfBuild, check_checkout, estimates
from test_agent import ENTRY, MODEL, PRIVATE, catalog
from test_tuner import suite
from tune import WORKLOAD, trial_commands
from workload import MAIN, ROOT, digest


MODULES = os.getenv("SANGULUM_TEST_PI_MODULES")
CATALOG = ENTRY | {"supported_parameters": ["max_tokens", "tools", "tool_choice"]}


def tool_call(action, index):
    return dict(type="function", id=f"call_{index}",
                function=dict(name="choose_step", arguments=compact({"action": action})))


def reply(action, index=1):
    message = dict(role="assistant", content=None, tool_calls=[tool_call(action, index)])
    return dict(model=MODEL, choices=[dict(finish_reason="tool_calls", message=message)],
                usage=dict(prompt_tokens=125, completion_tokens=12, cost=0), id=PRIVATE)


class ScriptedEngine:
    """Only the CLI boundary is synthetic; edit, oracle, accounting and cleanup run on files."""

    def __init__(self, directory, deadline, fault, search_ms):
        self.directory, self.cleanup_deadline, self.fault = directory, deadline, fault
        self.home = directory
        self.search_ms = {f"trial-{i:02}": pair for i, pair in enumerate(search_ms, 1)}
        self.objects, self.pending, self.steps = {}, {}, []
        self.elapsed_ms = 0

    def streams(self):
        return self.output, ""

    def call(self, operation, name, *, parent=None, argv=None):
        folder = self.home / name
        workspace = folder / "source"
        source = workspace / PACKAGE_DIR
        binary = source / PROGRAM
        if operation in ("prepare", "fork"):
            roots = {k: str(folder / k) for k in ROOTS}
            obj = dict(id=name, name=name, duration_ns=100, workspace_path=str(workspace),
                       env=roots, copy_mode="full")
            self.objects[name] = obj
            if parent:
                shutil.copytree(self.home / parent["name"], folder)
                if parent["name"] == "unbuilt" and self.fault == "inherited":
                    (folder / ROOTS[0] / "old").touch()
                return obj
            folder.mkdir()
            WORKLOAD.snapshot(workspace)
            for path in roots.values():
                Path(path).mkdir()
            if argv:
                shutil.copytree(self.directory / "input", source)
                binary.write_text("original")
                binary.chmod(0o700)
                (folder / ROOTS[0] / "warm").touch()
                obj["run"] = dict(run_id=PRIVATE, duration_ns=3)
                outputs = ['{"ok":true}', json.dumps(suite()), WORKLOAD.original]
                self.output = "\n".join(compact(dict(phase=k, argv=a, env=roots, cwd=str(source), exit=0, timed_out=False,
                                                     elapsed_ns=1, stdout=out, stderr=""))
                                        for (k, a), out in zip(commands().items(), outputs, strict=True))
            return obj
        if operation == "drop":
            shutil.rmtree(folder)
            return
        if operation == "inspect":
            return self.objects[name]
        assert operation == "exec"
        fresh = not (folder / ROOTS[0] / "warm").exists()
        jobs = next((j for j in (2, 4) if f"BLOOD_JOBS={j}" in argv), None)
        phase = next(k for k, a in trial_commands(jobs).items() if a == argv)
        self.steps.append((name, phase, fresh, jobs))
        assert WORKLOAD.after in (source / MAIN).read_text()
        ms = 30
        if phase == "build":
            assert fresh == (not binary.exists()) and not (fresh and jobs)
            ms = 90 if fresh else {None: 100, 2: 122, 4: 95}[jobs]
            binary.write_text("original" if fresh and self.fault == "stale" else "edited")
            binary.chmod(0o700)
            self.output = '{"ok":true}'
        elif phase == "test":
            if self.fault == "cycle" and name == "trial-07":
                ms += 20
            cached = self.fault == "cached" or (self.fault == "partial" and name == "trial-05")
            self.output = json.dumps(suite() | {"cached": int(cached)})
        else:
            self.output = WORKLOAD.original if self.fault == "probe" else WORKLOAD.edited
        if name in self.search_ms and phase in ("build", "test"):
            build, test = self.search_ms[name]
            ms = build if phase == "build" else test
        self.last_usage = dict(user_s=0.125, system_s=0.125, peak_rss_kib=8192)
        if self.fault == "timeout":
            time.sleep(ms / 1000)
        else:
            self.elapsed_ms += ms
        return dict(run=dict(duration_ns=ms * 1_000_000, run_id=PRIVATE))


class AgentCase(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch("prepare.executable", return_value=sys.executable))
        self.enterContext(patch("self_build.check_checkout"))
        self.admit = self.enterContext(patch("agent.admit", side_effect=self.experiment))
        self.discover = self.enterContext(patch("advisor.discover", return_value="/gateway"))
        self.http = self.enterContext(patch("advisor.http.client.HTTPConnection"))
        self.client = self.http.return_value
        self.client.getresponse.side_effect = self.response
        self.entry, self.posts, self.fault = CATALOG, [], None
        self.search_ms = ()

    @contextlib.contextmanager
    def scripted_runtime(self, directory, modules, advisor):
        bridge = Bridge([], advisor, "")
        with patch.object(bridge, "start"), patch.object(bridge, "exchange") as self.exchange:
            yield bridge

    def experiment(self, evidence, path, deadline, report):
        directory = evidence.path
        report["machine"] = [4, 1024, 4096]
        files = WORKLOAD.snapshot(directory / "input")
        edited = directory / "edited"
        WORKLOAD.snapshot(edited)
        WORKLOAD.edit(edited)
        self.engine = ScriptedEngine(directory, deadline, self.fault, self.search_ms)
        return SelfBuild(self.engine, dict(files_sha256=files, edited_sha256=digest(edited / MAIN)), report, evidence)

    def response(self):
        method, path, *args = self.client.request.call_args.args
        response = Mock(status=200)
        if method == "GET":
            self.assertEqual(path, "/gateway/v1/models")
            self.assertEqual(self.admit.called, bool(self.budget))
            response.read.return_value = catalog(self.entry)
        else:
            self.assertEqual((method, path), ("POST", "/gateway/v1/chat/completions"))
            self.assertNotIn(PRIVATE.encode(), args[0])
            self.posts.append(json.loads(args[0]))
            choice = self.script.pop(0)
            if callable(choice):
                choice = choice(self.posts[-1])
            data = reply(choice, len(self.posts)) if isinstance(choice, str) else choice
            response.read.return_value = data if isinstance(data, bytes) else compact(data).encode()
        return response

    def dispatch(self, *script, offline=False, real=False, seconds=75, human=False, cap=None, output=None, budget=()):
        self.budget = budget
        self.script = list(script)
        self.admit.reset_mock()
        self.posts.clear()
        self.engine = None
        existing = set(self.directory.iterdir())
        args = ["agent", "--engine", sys.executable, "--output", str(self.directory), "--seconds", str(seconds), *budget]
        if not human:
            args.append("--json")
        args.extend(["--offline"] if offline else ["--sprite-model", MODEL, "--pi-modules", MODULES or "/missing"])
        if cap is not None:
            args.extend(["--max-prompt-usd-per-token", cap, "--max-completion-usd-per-token", cap])
        out, err = output if output is not None else io.StringIO(), io.StringIO()
        runtime = contextlib.nullcontext() if real else patch("agent.runtime", side_effect=self.scripted_runtime)
        def clock():
            return time.monotonic() + (self.engine.elapsed_ms / 1000 if self.engine else 0)

        with patch.object(sys, "argv", args), runtime, patch("agent.time", monotonic=clock), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = agent.execute(agent.parse_args(), time.monotonic())
        self.stdout, self.stderr = out.getvalue(), err.getvalue()
        return status, set(self.directory.iterdir()) - existing

    def invoke(self, *script, **options):
        status, created = self.dispatch(*script, **options)
        self.run_dir, = created
        self.ledger = json.loads((self.run_dir / "experiment.json").read_text())
        data = json.loads((self.run_dir / "result.json").read_text() if options.get("human") else self.stdout)
        self.assertEqual(status, int(data["status"] == "incomplete"))
        for text in (PRIVATE, str(self.directory), MODEL, "call_", "/gateway", WORKLOAD.before):
            self.assertNotIn(text, self.stdout)
        self.assertNotIn(PRIVATE, self.stderr)
        if self.fault != "evidence":
            self.assertEqual(data, json.loads((self.run_dir / "result.json").read_text()))
        return data

    def switch(self, request):
        feedback = request["messages"][-1]
        self.assertEqual((feedback["role"], feedback["tool_call_id"]), ("tool", "call_1"))
        control, candidate = json.loads(feedback["content"])["samples"]
        self.assertEqual(candidate, [2, 122, 30, 750, 8, 1])
        return "try_fresh" if candidate[1] > control[1] else "try_4"

    def check_history(self, turn, key, arguments):
        messages = self.posts[turn]["messages"]
        self.assertEqual(messages[:-2], self.posts[turn - 1]["messages"])
        assistant, feedback = messages[-2:]
        function = dict(name="choose_step", arguments=arguments)
        call = dict(type="function", id=key, function=function)
        self.assertEqual(assistant, dict(role="assistant", content=None, tool_calls=[call]))
        self.assertEqual((feedback["role"], feedback["tool_call_id"]), ("tool", key))


class AgentTests(AgentCase):
    def test_regression_switch_and_three_new_pairs(self):
        data = self.invoke("try_2", self.switch, "confirm")
        self.assertEqual((data["status"], data["recommendation"]), ("confirmed", "try_fresh"))
        self.assertEqual((data["model_calls"], data["trials_left"], data["cost_usd"]), (3, 0, 0))
        builds = [(fresh, j) for _, phase, fresh, j in self.engine.steps if phase == "build"]
        default, fresh = (False, None), (True, None)
        self.assertEqual(builds, [default, (False, 2), default, fresh, fresh, default, default, fresh, fresh, default])
        self.assertFalse(list(self.run_dir.glob("trial-*")))
        self.check_history(1, "call_1", '{"action":"try_2"}')
        self.check_history(2, "call_2", '{"action":"try_fresh"}')
        for i, request in enumerate(self.posts):
            self.assertEqual(request["model"], MODEL)
            self.assertEqual(request["tool_choice"], "required")
            self.assertEqual(request["reasoning"], {"effort": "none"})
            self.assertEqual(request["max_tokens"], 64)
            self.assertNotIn("parallel_tool_calls", request)
            self.assertNotIn("response_format", request)
            self.assertEqual(request["provider"], dict(require_parameters=True, allow_fallbacks=False,
                             max_price=dict(prompt=0, completion=0, request=0)))
            names = [["try_2", "try_4", "try_fresh"], ["try_4", "try_fresh", "confirm", "stop"],
                     ["confirm", "stop"]][i]
            tool, = request["tools"]
            self.assertEqual((tool["type"], tool["function"]["name"]), ("function", "choose_step"))
            self.assertEqual(tool["function"]["parameters"], {
                "type": "object", "required": ["action"], "additionalProperties": False,
                "properties": {"action": {"type": "string", "enum": names}},
            })
            self.assertEqual(len(request["messages"]), 2 + i * 2)
            value = json.loads(request["messages"][-1]["content"])
            self.assertEqual(set(value), {"objective", "allowed", "samples", "left", "machine", "hint"})
            self.assertTrue(all(len(row) == 6 and all(type(n) is int for n in row) for row in value["samples"]))
            self.assertEqual(value["allowed"], names)
            self.assertEqual(value["left"][:2], [3 - i, (9, 8, 6)[i]])
            self.assertIsNone(value["hint"])

    def test_stop_after_feedback(self):
        data = self.invoke("try_4", "stop", human=True)
        self.assertEqual((data["status"], data["trials_left"], data["model_calls"]), ("inconclusive", 8, 2))
        self.assertIsNone(data["recommendation"])
        self.assertIn("keep the prepared cache and default workers", self.stdout)
        self.assertNotIn("Confirmation (", self.stdout)

    def test_passing_cycle_beats_faster_build_in_either_order_and_offline(self):
        control, two, four = (1000, 200), (700, 900), (850, 200)
        for offline, order in ((True, (2, 4)), (False, (2, 4)), (False, (4, 2))):
            with self.subTest(offline=offline, order=order):
                first, second = (two, four) if order[0] == 2 else (four, two)
                self.search_ms = (control, first, control, second)
                data = self.invoke(*(f"try_{n}" for n in order), "confirm", offline=offline)
                self.assertEqual((data["finalist"], data["recommendation"]), ("try_4", "try_4"))
                self.assertEqual(data["model_calls"], 0 if offline else 3)
                samples = self.ledger["samples"]
                self.assertEqual([s["jobs"] for s in samples], [None, order[0], None, order[1],
                                                               4, None, None, 4, 4, None])
                self.assertEqual([samples[i]["meets_target"] for i in (1, 3)], [n == 4 for n in order])

    def test_exact_threshold_tie_keeps_first_candidate_with_its_own_control(self):
        self.search_ms = ((1000, 200), (950, 250), (2000, 400), (1900, 500))
        data = self.invoke("try_fresh", "try_4", "confirm")
        self.assertEqual(data["recommendation"], "try_fresh")
        self.assertTrue(all(self.ledger["samples"][i]["meets_target"] for i in (1, 3)))

    def test_no_eligible_pair_still_explores_best_ratio_without_a_free_pass(self):
        self.search_ms = ((1000, 200), (700, 900), (1000, 200), (960, 200))
        data = self.invoke("try_2", "try_4", "confirm")
        self.assertEqual((data["finalist"], data["status"], data["trials_left"]), ("try_2", "inconclusive", 0))
        self.assertIsNone(data["recommendation"])

    def test_chronological_verified_trials_and_confirmation_outcomes(self):
        data = self.invoke("try_2", self.switch, "confirm", human=True)
        events = data["timeline"]
        rows = [e for e in events if "phase" in e]
        self.assertTrue(all(e["verified"] is True for e in rows))
        self.assertEqual([e.get("action", e.get("strategy")) for e in events], [
            "control", "try_2", "try_2", "try_fresh", "control", "try_fresh", "confirm",
            "try_fresh", "control", "control", "try_fresh", "try_fresh", "control",
        ])
        lines = self.stdout.splitlines()
        self.assertEqual(lines[0], f"Objective: incremental | total elapsed: {data['elapsed_ms']} ms")
        self.assertEqual([line.split(":")[0] for line in lines[2:15]], [
            "Trial 1 search control", "try_2", "Trial 2 search try_2", "try_fresh",
            "Trial 3 search control", "Trial 4 search try_fresh", "confirm",
            "Trial 5 confirm-1 try_fresh", "Trial 6 confirm-1 control", "Trial 7 confirm-2 control",
            "Trial 8 confirm-2 try_fresh", "Trial 9 confirm-3 try_fresh", "Trial 10 confirm-3 control",
        ])
        self.assertIn("Verified build/test/probe: 10/10 trials", lines)
        self.assertIn("trial 5 passed, trial 8 passed, trial 9 passed", self.stdout)
        self.assertIn("fresh, unbuilt cache with default workers", self.stdout)
        self.assertNotIn("Failed attempts", self.stdout)

    def test_offline_never_opens_a_transport(self):
        data = self.invoke(offline=True, real=True, human=True)
        self.assertEqual(data["recommendation"], "try_4")
        self.assertIn("BLOOD_JOBS=4 for the build only", self.stdout)
        self.assertEqual([e["action"] for e in data["timeline"] if "action" in e], ["try_2", "try_4", "confirm"])
        self.assertEqual((data["cost_usd"], data["calls_left"], data["trials_left"]), (0, 0, 0))
        self.discover.assert_not_called()
        self.http.assert_not_called()

    def test_last_combined_time_regression_blocks_confirmation(self):
        self.fault = "cycle"
        data = self.invoke("try_fresh", "confirm", human=True)
        self.assertEqual((data["status"], data["trials_left"]), ("inconclusive", 2))
        self.assertIsNone(data["recommendation"])
        self.assertIn("trial 3 passed, trial 6 passed, trial 7 missed", self.stdout)
        self.assertEqual(data["failed_trials"], 0)

    def test_partial_confirmation_keeps_completed_pair_and_counts_failed_trial(self):
        self.fault = "partial"
        data = self.invoke("try_fresh", "confirm", human=True)
        self.assertEqual((data["status"], data["verified_trials"], data["failed_trials"]), ("incomplete", 4, 1))
        self.assertEqual(data["timeline"][-1], dict(phase="confirm-2", strategy="control", verified=False))
        self.assertIn("trial 3 passed", self.stdout)
        self.assertIn("Verified build/test/probe: 4/5 trials", self.stdout)
        self.assertIn("Failed attempts: 1 (trials: 1, model calls: 0)", self.stdout)
        self.assertIn("no recommendation", self.stdout)

    def test_missing_runtime_or_connector_or_bad_catalog_prevents_measurement(self):
        with patch(f"{__name__}.MODULES", None):
            self.assertEqual(self.invoke(real=True)["stage"], "runtime")
        self.discover.assert_not_called()
        self.discover.side_effect = RuntimeError(PRIVATE)
        self.assertEqual(self.invoke()["stage"], "connector")
        self.assertIn("OpenRouter connection on the Sprite", self.stderr)
        self.discover.side_effect = None
        for self.entry in (ENTRY, CATALOG | {"id": "other/model"},
                           CATALOG | {"pricing": {"prompt": "1", "completion": "0"}}):
            self.assertEqual(self.invoke()["stage"], "connector")
            self.assertIn("native tool support and both pricing limits", self.stderr)
        self.admit.assert_not_called()
        self.assertFalse(self.posts)

    def test_missing_usage_repeated_actions_or_charge_cannot_fall_back(self):
        bad = reply("try_4")
        for choice in ("stop", "confirm", bad | {"usage": {}}, bad | {"model": "other/model"},
                       bad | {"usage": bad["usage"] | {"completion_tokens": 65}},
                       bad | {"usage": bad["usage"] | {"cost": 1}}):
            with self.subTest(choice=choice):
                data = self.invoke(choice)
                self.assertEqual((data["status"], data["model_calls"], data["trials_left"]), ("incomplete", 1, 9))
        self.assertEqual(data["cost_usd"], 1)
        self.assertEqual(self.invoke("try_2", "try_2")["trials_left"], 8)
        self.assertEqual(self.invoke("try_2", "try_4", "try_fresh")["trials_left"], 6)

    def test_constant_guidance_and_private_failure_codes(self):
        bad = reply("try_4")
        for change, code in (({"error": "private/other"}, "model_error"), ({"model": "private/other"}, "wrong_model"),
                             ({"usage": {}}, "missing_usage"),
                             ({"choices": [{"finish_reason": "length"}]}, "wrong_finish_reason"),
                             (reply("unexpected"), "invalid_action"), ({"choices": []}, "invalid_choice_count")):
            with self.subTest(code=code):
                data = self.invoke(bad | change, human=True)
                self.assertEqual(self.ledger["failure"], code)
                self.assertNotIn("failure", data)
                self.assertNotIn("private/other", self.stderr + self.stdout + compact(self.ledger))
                self.assertIn("exact model ID, native tool support and both pricing limits", self.stderr)
                self.assertEqual((data["failed_trials"], data["failed_calls"]), (0, 1))
                self.assertIn("Failed attempts: 1 (trials: 0, model calls: 1)", self.stdout)

    def test_failed_or_unverified_trial_cannot_generate_feedback(self):
        for self.fault in ("cached", "probe", "inherited", "stale"):
            data = self.invoke("try_fresh", "confirm")
            self.assertEqual(data["status"], "incomplete")
            self.assertEqual(data["model_calls"], int(self.fault in ("inherited", "stale")))
            self.assertFalse(list(self.run_dir.glob("trial-*")))

    def test_timeout_charges_attempt_without_exposing_provider_data(self):
        self.fault = "timeout"
        data = self.invoke(lambda _: time.sleep(2), seconds=1)
        self.assertEqual((data["stage"], data["status"], data["model_calls"]), ("deadline", "incomplete", 1))
        self.assertEqual((data["verified_trials"], data["failed_calls"]), (1, 1))
        self.assertEqual(self.ledger["failure"], "deadline_failed")
        self.assertIsNone(data["cost_usd"])
        self.assertLess(data["elapsed_ms"], 1000)

    def test_failed_evidence_write_withdraws_recommendation(self):
        save = Evidence.save
        self.fault = "evidence"

        def fail_result(evidence, name, data):
            if name == "result.json":
                raise OSError(PRIVATE)
            save(evidence, name, data)

        with patch.object(Evidence, "save", fail_result):
            data = self.invoke(offline=True)
        self.assertFalse((self.run_dir / "result.json").exists())
        for result in (self.ledger, data):
            self.assertEqual((result["status"], result["stage"]), ("incomplete", "evidence"))
            self.assertIsNone(result["recommendation"])

    def test_late_finalization_replaces_both_verdicts(self):
        save = Evidence.save

        def late(evidence, name, data):
            save(evidence, name, data)
            if name == target and data["status"] == "confirmed":
                raise TimeoutError(PRIVATE)

        for target in ("experiment.json", "result.json"):
            with self.subTest(target=target), patch.object(Evidence, "save", late):
                data = self.invoke(offline=True)
                self.assertEqual(self.ledger["failure"], "evidence_failed")
                for result in (data, self.ledger):
                    self.assertEqual((result["status"], result["stage"]), ("incomplete", "evidence"))
                    self.assertIsNone(result["recommendation"])
                    self.assertIsNone(result["finalist"])
                    self.assertEqual(len(result["timeline"]), 13)

    def test_move_after_confirmation_withdraws_only_the_pinned_original(self):
        save = Evidence.save
        names = ("experiment.json", "result.json", "experiment.pending", "result.pending")

        def move(evidence, name, data):
            save(evidence, name, data)
            if name == "result.json" and data["status"] == "confirmed":
                self.replacement = evidence.path
                self.original = evidence.path.rename(evidence.path.with_name(evidence.path.name + ".moved"))
                self.replacement.mkdir(mode=0o700)
                for leaf in names:
                    (self.replacement / leaf).write_text(PRIVATE)

        for offline in (True, False):
            with self.subTest(offline=offline), patch.object(Evidence, "save", move):
                status, paths = self.dispatch("try_fresh", "confirm", offline=offline)
                self.assertEqual(paths, {self.replacement, self.original})
                self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "incomplete"))
                for name in names:
                    self.assertEqual((self.replacement / name).read_text(), PRIVATE)
                for name in names[:2]:
                    result = json.loads((self.original / name).read_text())
                    self.assertEqual(result["status"], "incomplete")
                    self.assertIsNone(result["recommendation"])

    def test_foreign_result_and_pending_links_are_preserved(self):
        save = Evidence.save
        target = self.directory / "owner"
        target.write_text(PRIVATE)

        def inject(evidence, name, data):
            save(evidence, name, data)
            if name == "experiment.json" and data["status"] == "confirmed":
                (evidence.path / "result.json").symlink_to(target)
                (evidence.path / "experiment.pending").symlink_to(target)
                (evidence.path / "result.pending").write_text(PRIVATE)

        with patch.object(Evidence, "save", inject):
            status, (run,) = self.dispatch(offline=True)
        self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "incomplete"))
        self.assertEqual(json.loads((run / "experiment.json").read_text())["status"], "incomplete")
        for name in ("result.json", "experiment.pending"):
            self.assertEqual((run / name).readlink(), target)
        self.assertEqual((run / "result.pending").read_text(), PRIVATE)
        self.assertEqual(target.read_text(), PRIVATE)

    def test_partial_result_and_interrupt_during_recovery_never_restore_success(self):
        write = os.pwrite
        faults = []

        def partial(fd, data, offset):
            if os.readlink(f"/proc/self/fd/{fd}").endswith("/result.json"):
                status = json.loads(data)["status"]
                faults.append(status)
                if status == "confirmed":
                    return write(fd, data[:17], offset)
                signal.raise_signal(signal.SIGTERM)
            return write(fd, data, offset)

        with patch("os.pwrite", partial):
            data = self.invoke(offline=True)
        self.assertEqual(faults, ["confirmed", "incomplete"])
        self.assertEqual((self.ledger["status"], data["status"]), ("incomplete", "incomplete"))
        self.assertIsNone(data["recommendation"])
        self.assertEqual(len(self.stdout.splitlines()), 1)

    def test_changed_in_place_result_is_preserved_and_success_withdrawn(self):
        save = Evidence.save

        def edit(evidence, name, data):
            save(evidence, name, data)
            if name == "result.json" and data["status"] == "confirmed":
                (evidence.path / name).write_text(PRIVATE)

        with patch.object(Evidence, "save", edit):
            status, (run,) = self.dispatch(offline=True)
        self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "incomplete"))
        self.assertEqual((run / "result.json").read_text(), PRIVATE)
        self.assertEqual(json.loads((run / "experiment.json").read_text())["status"], "incomplete")

    def test_late_directory_close_and_signal_precede_the_only_json(self):
        close = os.close
        save = Evidence.save

        def watch(evidence, name, data):
            save(evidence, name, data)
            if name == "result.json" and data["status"] == "confirmed":
                self.closing = evidence.folders[""]

        def late(fd):
            close(fd)
            if fd == self.closing:
                self.closing = None
                if fault == "close":
                    raise OSError(PRIVATE)
                signal.raise_signal(signal.SIGTERM)

        for fault in ("close", "signal"):
            self.closing = None
            with self.subTest(fault=fault), patch.object(Evidence, "save", watch), patch("os.close", late):
                data = self.invoke(offline=True)
                self.assertEqual((data["status"], self.ledger["status"]), ("incomplete", "incomplete"))
                self.assertIsNone(self.closing)
                self.assertEqual(len(self.stdout.splitlines()), 1)

    def test_writer_close_error_after_move_withdraws_original_verdict(self):
        close = os.close
        moved = []

        def late(fd):
            path = Path(os.readlink(f"/proc/self/fd/{fd}"))
            close(fd)
            if not moved and path.name == "result.json":
                moved.append(path.rename(path.with_suffix(".original")))
                path.write_text(PRIVATE)
                raise OSError(PRIVATE)

        with patch("os.close", late):
            status, (run,) = self.dispatch(offline=True)
        self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "incomplete"))
        self.assertEqual(moved, [run / "result.original"])
        self.assertEqual((run / "result.json").read_text(), PRIVATE)
        for path in (run / "experiment.json", *moved):
            result = json.loads(path.read_text())
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["recommendation"])

    def test_move_during_output_with_or_without_alarm_withdraws_both_originals(self):
        test = self

        class Output(io.StringIO):
            def flush(self):
                if getattr(self, "triggered", False):
                    return
                self.triggered = True
                for name in ("experiment.json", "result.json"):
                    path = test.engine.directory / name
                    path.rename(path.with_suffix(".original"))
                    path.write_text(PRIVATE)
                if alarm:
                    test.engine.elapsed_ms += 75_000
                    signal.raise_signal(signal.SIGALRM)

        for alarm in (False, True):
            with self.subTest(alarm=alarm):
                status, (run,) = self.dispatch(offline=True, output=Output())
                self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "confirmed"))
                for name in ("experiment.json", "result.json"):
                    path = run / name
                    self.assertEqual(path.read_text(), PRIVATE)
                    original = path.with_suffix(".original").read_text()
                    if alarm:
                        self.assertEqual(original, "")
                    else:
                        result = json.loads(original)
                        self.assertEqual(result["status"], "incomplete")
                        self.assertIsNone(result["recommendation"])

    def test_terminal_alarm_alone_withdraws_success_without_a_second_write(self):
        class Output(io.StringIO):
            def write(self, text):
                super().write(text)
                signal.raise_signal(signal.SIGALRM)
                return len(text)

        status, (run,) = self.dispatch(offline=True, output=Output())
        self.assertEqual((status, json.loads(self.stdout)["status"]), (1, "confirmed"))
        for name in ("experiment.json", "result.json"):
            result = json.loads((run / name).read_text())
            self.assertEqual(result["status"], "incomplete")
            self.assertIsNone(result["recommendation"])

    def test_output_is_never_retried_after_partial_write_or_late_signal(self):
        class Output(io.StringIO):
            def write(self, text):
                if fault == "short":
                    return super().write(text[:8])
                return super().write(text)

            def flush(self):
                if getattr(self, "triggered", False):
                    return
                self.triggered = True
                if fault == "flush":
                    raise OSError(PRIVATE)
                signal.raise_signal(signal.SIGINT)

        for fault in ("short", "flush", "signal"):
            with self.subTest(fault=fault):
                status, (run,) = self.dispatch(offline=True, output=Output())
                self.assertEqual(status, int(fault != "signal"))
                if fault == "short":
                    self.assertEqual(len(self.stdout), 8)
                else:
                    self.assertEqual(len(self.stdout.splitlines()), 1)
                for name in ("experiment.json", "result.json"):
                    result = json.loads((run / name).read_text())
                    self.assertEqual(result["status"], "confirmed" if fault == "signal" else "incomplete")
                if fault == "signal":
                    self.assertEqual(json.loads(self.stdout), result)

    def test_reused_call_id_and_failed_second_attempt_are_not_terminal(self):
        data = self.invoke("try_4", reply("confirm", 1))
        self.assertEqual((data["status"], data["model_calls"], data["trials_left"]), ("incomplete", 2, 8))
        self.assertIsNone(data["recommendation"])
        self.assertEqual([e["action"] for e in data["timeline"] if "action" in e], ["try_4"])
        self.assertEqual(self.ledger["failure"], "duplicate_tool_id")

    def test_two_calls_after_fresh_charge_the_attempt_without_dispatch_or_retry(self):
        first, second = reply("try_fresh"), reply("try_2", 2)
        first["usage"]["cost"] = 0.001
        second["usage"]["cost"] = 0.002
        second["choices"][0]["message"]["tool_calls"].append(tool_call("try_4", 3))
        data = self.invoke(first, second, cap="0.001")
        self.assertEqual((data["status"], data["stage"], self.ledger["failure"]),
                         ("incomplete", "model", "invalid_tool_count"))
        self.assertEqual((len(self.posts), data["model_calls"], data["failed_calls"], data["calls_left"]),
                         (2, 2, 1, 1))
        self.assertEqual(data["model_usage"], [first["usage"], second["usage"]])
        self.assertEqual(data["cost_usd"], 0.003)
        self.assertEqual((data["verified_trials"], data["failed_trials"], data["trials_left"]), (2, 0, 8))
        self.assertEqual([e.get("action", e.get("strategy")) for e in data["timeline"]],
                         ["control", "try_fresh", "try_fresh"])
        self.assertEqual([c.args[0]["op"] for c in self.exchange.call_args_list], ["begin", "choice", "observed"])
        self.assertEqual(len(self.engine.steps), 6)
        self.assertIsNone(data["recommendation"])
        self.assertIsNone(data["finalist"])
        self.assertNotIn("invalid_tool_count", self.stdout + self.stderr)

    def test_invalid_decisions_are_charged_and_redacted_before_pi_dispatch(self):
        marker = "untrusted-value"
        for field, value, code in (
            ("name", "try_2", "invalid_action"),
            ("name", marker, "invalid_action"),
            ("arguments", compact({"action": marker}), "invalid_action"),
            ("arguments", compact({"action": "try_2", "extra": marker}), "invalid_arguments"),
            ("arguments", '{"action":"try_4","action":"try_2"}', "invalid_arguments"),
            ("arguments", r'{"action":"try_2","\u0061ction":"try_2"}', "invalid_arguments"),
        ):
            with self.subTest(field=field, value=value):
                bad = reply("try_2")
                bad["choices"][0]["message"]["tool_calls"][0]["function"][field] = value
                bad["usage"]["cost"] = 0.001
                data = self.invoke(bad, cap="0.001")
                self.assertEqual((data["status"], self.ledger["failure"]), ("incomplete", code))
                self.assertEqual((data["model_calls"], data["failed_calls"], data["cost_usd"]), (1, 1, 0.001))
                self.assertEqual(self.exchange.call_count, 1)
                self.assertNotIn(marker, self.stdout + self.stderr + compact(self.ledger))
        raw = compact(reply("try_2")).replace('"id":"call_1"', '"id":"other","id":"call_1"')
        data = self.invoke(raw.encode())
        self.assertEqual((data["status"], data["failed_calls"], data["cost_usd"]), ("incomplete", 1, None))
        self.assertEqual(self.ledger["failure"], "invalid_reply_or_usage")
        self.assertEqual(self.exchange.call_count, 1)

    def test_bad_terminal_exchange_cannot_begin_confirmation(self):
        @contextlib.contextmanager
        def broken(directory, modules, advisor):
            with self.scripted_runtime(directory, modules, advisor) as bridge:
                bridge.exchange.side_effect = [None, None, None, ValueError(PRIVATE)]
                yield bridge

        with patch("agent.runtime", broken):
            data = self.invoke("try_4", "confirm", real=True)
        self.assertEqual(self.ledger["failure"], "wrong_terminal_state")
        self.assertEqual((data["status"], data["failed_calls"], data["trials_left"]), ("incomplete", 1, 8))

    @unittest.skipUnless(MODULES, "set SANGULUM_TEST_PI_MODULES for real Pi")
    def test_optional_sdk_and_real_host_with_scripted_http(self):
        for terminal in ("stop", "confirm"):
            data = self.invoke("try_2", self.switch, terminal, real=True)
            self.assertEqual(data["status"], "confirmed" if terminal == "confirm" else "inconclusive")
            self.assertFalse(list(self.run_dir.rglob("node_modules")))
        self.assertEqual(self.invoke("try_2", "try_2", real=True)["status"], "incomplete")
        self.assertEqual(self.ledger["failure"], "invalid_action")

    @unittest.skipUnless(MODULES, "set SANGULUM_TEST_PI_MODULES for real Pi")
    def test_optional_sdk_fresh_first_rebuilds_canonical_decision_history(self):
        first = reply("try_fresh")
        call = first["choices"][0]["message"]["tool_calls"][0]
        call.update(id="opaque:step-1", index=0)
        call["function"]["arguments"] = r'{ "action" : "try_\u0066resh" }'
        for terminal in ("stop", "confirm"):
            with self.subTest(terminal=terminal):
                data = self.invoke(first, "try_4", terminal, real=True)
                self.assertEqual(data["status"], "confirmed" if terminal == "confirm" else "inconclusive")
                self.assertEqual(data["recommendation"], "try_fresh" if terminal == "confirm" else None)
                self.assertEqual([e["action"] for e in data["timeline"] if "action" in e],
                                 ["try_fresh", "try_4", terminal])
                self.assertEqual(len(self.posts), 3)
                self.check_history(1, "opaque:step-1", '{"action":"try_fresh"}')
                self.check_history(2, "call_2", '{"action":"try_4"}')
                for i, allowed in enumerate((["try_2", "try_4", "confirm", "stop"], ["confirm", "stop"]), 1):
                    request = self.posts[i]
                    value = json.loads(request["messages"][-1]["content"])
                    self.assertEqual(value["allowed"], allowed)
                    self.assertEqual(value["samples"][-1][0], (1, 4)[i - 1])
                    tool, = request["tools"]
                    self.assertEqual(tool["function"]["parameters"]["properties"]["action"]["enum"], allowed)
                self.assertNotIn("opaque:step-1", self.stdout + self.stderr + compact(self.ledger))


class CgroupTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.directory / "cgroup"
        self.membership = self.directory / "membership"
        paths = {"/sys/fs/cgroup": self.root, "/proc/self/cgroup": self.membership,
                 "/proc/cpuinfo": self.directory / "cpuinfo"}
        paths["/proc/cpuinfo"].write_text("model name: synthetic\n")
        self.enterContext(patch("baseline.Path", side_effect=lambda name: paths.get(name, Path(name))))
        self.enterContext(patch("baseline.output", return_value="{}"))
        self.enterContext(patch.dict(os.environ, BLOOD_CC="cc"))
        self.enterContext(patch("baseline.os.sched_getaffinity", return_value=set(range(8))))
        sizes = {"SC_PHYS_PAGES": 1 << 21, "SC_PAGE_SIZE": 4096}
        self.enterContext(patch("baseline.os.sysconf", side_effect=sizes.__getitem__))
        self.enterContext(patch("self_build.shutil.disk_usage", return_value=Mock(free=3000 << 20)))

    def group(self, name, limits):
        path = self.root / name
        path.mkdir(parents=True, exist_ok=True)
        for key, value in limits.items():
            (path / key).write_text(value + "\n")

    def check(self, membership, expected, effective):
        self.membership.write_text(membership)
        host = baseline.host(self.directory)
        self.assertEqual(host["cgroup_limits"], expected)
        self.assertEqual(estimates(host, self.directory)[:2], effective)

    def test_root_alone_and_above_unlimited_child(self):
        root = {"cpu.max": "100000 100000", "memory.max": "536870912"}
        child = {"cpu.max": "max 100000", "memory.max": "max"}
        self.group("", root)
        self.group("worker", child)
        self.check("0::/\n", [root], [1, 512])
        self.check("0::/worker\n", [root, child], [1, 512])

    def test_nested_limits_deduplicate_groups_not_equal_values(self):
        root = {"cpu.max": "600000 100000", "memory.max": "max"}
        parent = {"cpu.max": "max 100000", "memory.max": str(1024 << 20), "pids.max": "128"}
        child = {"cpu.max": "200000 100000", "memory.max": str(2048 << 20)}
        self.group("", root)
        self.group("a", parent)
        self.group("a/b", parent)
        self.group("a/b/c", child)
        self.check("0::/a/b/c\n0::/a\n0::/a/b/c\n", [root, parent, parent, child], [2, 1024])

    def test_missing_controls_do_not_invent_limits(self):
        self.group("worker", {})
        self.check("0::/worker\n", [{}, {}], [8, 8192])
        self.check("1:cpu:/worker\n", [], [8, 8192])

    def test_admission_rejects_a_disappearing_cgroup(self):
        self.group("", {})
        self.check("0::/missing\n", [{}], [8, 8192])
        with self.assertRaises(FileNotFoundError):
            baseline.resources(strict=True)

    def test_membership_and_control_cannot_escape_the_mount(self):
        self.group("", {})
        (self.directory / "memory.max").write_text("1")
        (self.root / "escape").symlink_to(self.directory)
        for line in ("0::/../", f"0::/{self.directory}", "0::/escape"):
            self.membership.write_text(line)
            with self.subTest(line=line), self.assertRaises((ValueError, OSError)):
                baseline.host(self.directory)
        (self.root / "memory.max").symlink_to(self.directory / "memory.max")
        self.membership.write_text("0::/")
        with self.assertRaises(OSError):
            baseline.host(self.directory)


class GuardTests(unittest.TestCase):
    def test_only_exact_worker_integers_or_default_reach_the_build(self):
        with patch("prepare.executable", return_value=sys.executable):
            default = trial_commands()
            self.assertEqual(default, trial_commands(None))
            self.assertFalse(any(arg.startswith("BLOOD_JOBS=") for step in default.values() for arg in step))
            for jobs in (2, 4):
                steps = trial_commands(jobs)
                self.assertEqual(steps["build"].pop(3), f"BLOOD_JOBS={jobs}")
                self.assertEqual(steps, default)
            for jobs in (2.0, 4.0, True, False, 1, 8, "2", "4 --other", [2], {"jobs": 2, "argv": []}):
                with self.subTest(jobs=jobs), self.assertRaises(ValueError):
                    trial_commands(jobs)
            with self.assertRaises(TypeError):
                trial_commands(2, argv=["other"])

    def test_forged_decisions_and_malformed_action_arguments(self):
        good = reply("try_2")
        msg = good["choices"][0]["message"]
        call = msg["tool_calls"][0]
        fn = call["function"]
        for change in (dict(content="stop"), dict(reasoning=PRIVATE), dict(extra=PRIVATE),
                       dict(tool_calls=[call, call]), dict(tool_calls=[call | {"extra": PRIVATE}]),
                       dict(tool_calls=[]), dict(tool_calls=[call | {"id": "../x"}]),
                       dict(tool_calls=[call | {"id": ""}]), dict(tool_calls=[call | {"index": True}]),
                       dict(tool_calls=[call | {"function": fn | {"name": "try_2", "arguments": "{}"}}]),
                       dict(tool_calls=[call | {"function": fn | {"command": PRIVATE}}])):
            bad = good | {"choices": [good["choices"][0] | {"message": msg | change}]}
            with self.assertRaises(ValueError):
                native_call(bad, MODEL, ["try_2"])
        for arguments in (None, {}, "{}", "[]", "null", '{"path":"x"}', '{"action":true}', '{"action":2}',
                          '{"action":["try_2"]}', '{"action":NaN}', '{"action":"try_2"} trailing',
                          '{"action":"try_4"}', '{"action":"try_2"}'.ljust(65)):
            fn["arguments"] = arguments
            with self.subTest(arguments=arguments), self.assertRaises(ValueError):
                native_call(good, MODEL, ["try_2"])
        fn["arguments"] = '{"action":"try_2"}'.ljust(64)
        self.assertEqual(native_call(good, MODEL, ["try_2"]), ("try_2", "call_1"))

    def test_exact_projection_and_terminal_bytes(self):
        bridge = Bridge([], Mock(deadline=time.monotonic() + 5), "")
        tool, done = [dict(op=op, action="stop") for op in ("tool", "done")]
        frames = (compact(tool) + "\n" + compact(done) + "\n").encode()
        for bad in (frames[:-1], frames.replace(b"done", b"tool"), frames + b"x", b"x" * 2049,
                    frames.replace(b"stop", b"confirm"), frames.replace(b'"op"', b'"op":"tool","op"')):
            proc = bridge.proc = Mock(stdin=io.BytesIO())
            with patch("pi_host.select.select", side_effect=[([], [proc.stdin], []), ([proc.stdout], [], []),
                                                            ([proc.stdout], [], [])]), \
                    patch("pi_host.os.read", side_effect=[bad, b""]), self.assertRaises(ValueError):
                bridge.exchange(dict(op="choice", action="stop", tokens=3), tool, done)
            self.assertFalse(bridge.done)
        proc = bridge.proc = Mock(stdin=io.BytesIO())
        model = dict(op="model", events=[dict(role="user", value=dict(hint=None))])
        forged = (compact(model).replace("null", "true") + "\n").encode()
        with patch("pi_host.select.select", side_effect=[([], [proc.stdin], []), ([proc.stdout], [], [])]), \
                patch("pi_host.os.read", return_value=forged), self.assertRaises(ValueError):
            bridge.exchange(dict(op="begin", value=dict(hint=None)), model)

    def test_no_default_mode_unbounded_budget_or_arbitrary_objective(self):
        for options in ([], ["--offline", "--sprite-model", MODEL], ["--offline", "--seconds", "76"],
                        ["--offline", "--objective", "other"], ["--sprite-model", MODEL, "--max-prompt-usd-per-token", "1"]):
            with patch.object(sys, "argv", ["agent", "--engine", sys.executable, "--output", sys.prefix, *options]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                agent.parse_args()
            self.assertEqual(caught.exception.code, 2)

    def test_dirty_and_hidden_source_mismatch(self):
        source = ROOT / MAIN
        info = dict(revision="head", dirty=False, files_sha256={MAIN: digest(source)}, runner_sha256={})
        for replies in ([os.fsencode(ROOT), b"other"], [os.fsencode(ROOT), b"head", b"?? extra"],
                        [os.fsencode(ROOT), b"head", b"", b"", b"changed"]):
            with patch("self_build.subprocess.check_output", side_effect=replies), self.assertRaises(ValueError):
                check_checkout(Mock(deadline=time.monotonic() + 1), info)

    def test_machine_estimates_use_visible_limits(self):
        host = dict(affinity=list(range(8)), memory_bytes=8192 << 20,
                    cgroup_limits=[{"cpu.max": "250000 100000"}, {"memory.max": str(512 << 20)}])
        with patch("self_build.shutil.disk_usage", return_value=Mock(free=3000 << 20)):
            self.assertEqual(estimates(host, ROOT), [2, 512, 3000])

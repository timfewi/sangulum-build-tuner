import contextlib
import hashlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import build_linux
from engine import ENGINE_ARCHIVE_SHA256, ENGINE_REVISION, Engine, ROOTS, check_result, envelope, history, object_bytes
from evidence import Evidence
from tune import search_and_confirm, trial_commands
from workload import ROOT


class ContractTests(unittest.TestCase):
    def test_linux_builder_and_public_export_share_the_engine_pin(self):
        output = io.StringIO()
        with patch.object(sys, "argv", ["build_linux.py", "--engine-revision"]), \
                contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as exit:
            build_linux.main()
        self.assertEqual(exit.exception.code, 0)
        self.assertEqual(output.getvalue().strip(), ENGINE_REVISION)
        self.assertEqual(build_linux.ENGINE_ARCHIVE_SHA256, ENGINE_ARCHIVE_SHA256)
        readme = (ROOT / "README.md").read_text()
        self.assertIn(f"Supported engine: [{ENGINE_REVISION}]", readme)
        self.assertIn(f"sangulum-engine/tree/{ENGINE_REVISION})", readme)
        self.assertIn(f"printf '%s  %s\\n' {ENGINE_ARCHIVE_SHA256} ", readme)

    def command_fixture(self, operation="exec", *, pinned=False):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        evidence = None
        if pinned:
            evidence = self.enterContext(Evidence())
            evidence.attach(root)
        engine = Engine(sys.executable, root, "revision", time.monotonic() + 10, evidence=evidence)
        paths = {key: engine.home / key for key in (*ROOTS, "workspace")}
        for path in paths.values():
            path.mkdir()
        run = dict(run_id="r", argv=["build"], result="success", exit_code=0, input_id="r",
                   started_at_ns=3, finished_at_ns=10, duration_ns=6, changes_error="", evidence_error="",
                   launch_failed=False, workspace_sha256="b" * 64, output_sha256="c" * 64)
        for key, raw in (("stdout", b"built\r\n"), ("stderr", b"warning\n")):
            path = engine.home / key
            path.write_bytes(raw)
            run[key + "_path"] = str(path)
            run[key + "_sha256"] = hashlib.sha256(raw).hexdigest()
        base = operation == "prepare"
        data = dict(schema_version=1, operation=operation, ok=True, name="sample", id="id", revision="revision",
                    state="ready", kind="base" if base else "branch", copy_mode="import" if base else "full",
                    workspace_path=str(paths["workspace"]), env={k: str(paths[k]) for k in ROOTS},
                    parent_id="" if base else "parent", duration_ns=9, runs=[run], run=run, run_ids=["r"],
                    capabilities=dict(filesystem_snapshot=True, hardware_isolation=False,
                                      memory_snapshot=False, process_resume=False))
        if not base:
            engine.objects["sample"] = data | dict(runs=[], run_ids=[], run=None)
        return engine, data

    def command_reply(self, data, code=0):
        return patch("engine.command", return_value=dict(stdout=json.dumps(data), exit=code, timed_out=False,
                                                        elapsed_ns=10, user_s=1, system_s=0, peak_rss_kib=32))

    def test_cli_log_copy_uses_the_pinned_directory_and_rejects_replaced_entries(self):
        engine, data = self.command_fixture(pinned=True)
        with self.command_reply(data):
            engine.call("exec", "sample", argv=["build"])
        self.assertEqual(engine.streams(), ("built\r\n", "warning\n"))
        logs = engine.directory / "logs"
        target = engine.directory / "owner"
        target.write_bytes(b"untouched")
        (logs / "001.stdout").rename(logs / "original")
        (logs / "001.stdout").symlink_to(target)
        with self.assertRaises(OSError):
            engine.open_log("stdout", "rb").close()
        logs.rename(engine.directory / "moved")
        logs.mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "directory moved"):
            engine.open_log("stderr", "xb").close()
        self.assertEqual(list(logs.iterdir()), [])
        self.assertEqual(target.read_bytes(), b"untouched")

    def test_unavailable_input_cannot_reproduce_an_expected_failure(self):
        engine, _ = self.command_fixture()
        engine.runs["failed"] = dict(run_id="failed", exit_code=1, argv=["build"])
        reply = dict(schema_version=1, operation="replay", ok=False,
                     error=dict(code="input_unavailable", message="Missing completion proof"))
        with self.command_reply(reply, 1), self.assertRaisesRegex(RuntimeError, "replay: input_unavailable"):
            engine.call("replay", "repair", run_id="failed", expected_exit=1)
        self.assertNotIn("repair", engine.objects)
        self.assertEqual(list(engine.runs), ["failed"])

    def test_prepare_and_exec_need_bounded_times_and_exact_copied_logs(self):
        for operation in ("prepare", "exec"):
            for field, value in (("duration_ns", 10), ("duration_ns", True), ("launch_failed", True),
                                 ("evidence_error", "missing"), ("changes_error", "error"),
                                 ("stdout_sha256", hashlib.sha256(b"built\n").hexdigest()),
                                 ("stderr_sha256", hashlib.sha256(b"").hexdigest())):
                engine, data = self.command_fixture(operation)
                data["run"][field] = value
                with self.subTest(operation=operation, field=field, value=value), self.command_reply(data), \
                        self.assertRaises(ValueError):
                    engine.call(operation, "sample", argv=["build"])
                self.assertEqual(engine.last_usage["peak_rss_kib"], 32)
                self.assertTrue((engine.directory / "operations.jsonl").is_file())
            engine, data = self.command_fixture(operation)
            with self.command_reply(data):
                engine.call(operation, "sample", argv=["build"])
            self.assertEqual(engine.streams(), ("built\r\n", "warning\n"))

    def test_operation_cannot_exceed_client_elapsed_or_use_boolean_time(self):
        for duration in (11, 0, True):
            engine, data = self.command_fixture()
            data["duration_ns"] = duration
            with self.subTest(duration=duration), self.command_reply(data), \
                    self.assertRaisesRegex(ValueError, "operation timing"):
                engine.call("exec", "sample", argv=["build"])
            self.assertEqual(engine.pending, {"sample": ["build"]})

    def test_expected_failure_and_recovery_inspection_are_not_success_measurements(self):
        engine, data = self.command_fixture()
        data["ok"] = False
        data["run"].update(result="failed", exit_code=1)
        with self.command_reply(data, 1):
            engine.call("exec", "sample", argv=["build"], expected_exit=1)
        self.assertEqual(engine.runs["r"]["exit_code"], 1)
        self.assertEqual(engine.streams()[1], "warning\n")
        engine, data = self.command_fixture("inspect")
        engine.pending["sample"] = ["build"]
        data["run"].update(result="interrupted", exit_code=None, duration_ns=0, finished_at_ns=0)
        with self.command_reply(data):
            engine.call("inspect", "sample")
        self.assertNotIn("sample", engine.pending)
        self.assertIsNone(engine.runs["r"]["exit_code"])

    def test_changed_hash_in_inspected_history_is_rejected(self):
        engine, data = self.command_fixture()
        with self.command_reply(data):
            engine.call("exec", "sample", argv=["build"])
        data.update(operation="inspect")
        data["run"]["stdout_sha256"] = "0" * 64
        with self.command_reply(data), self.assertRaisesRegex(ValueError, "Inconsistent run evidence"):
            engine.call("inspect", "sample")

    def test_error_json_takes_precedence_over_the_process_code(self):
        for operation, code in (("fork", "busy"), ("exec", "runner_lost"), ("prepare", "worker_lost")):
            error = {
                "schema_version": 1, "operation": operation, "ok": False,
                "error": {"code": code, "message": "retry later"},
            }
            with self.subTest(operation=operation), self.assertRaisesRegex(RuntimeError, f"{code}: retry later"):
                envelope(json.dumps(error), operation, 1)

    def test_interrupted_run_is_not_a_replayable_exit_137(self):
        run = {
            "run_id": "lost", "argv": ["build"], "result": "interrupted", "exit_code": None,
            "started_at_ns": 10, "finished_at_ns": 0, "duration_ns": 0,
            "stdout_path": "/logs/out", "stderr_path": "/logs/err",
        }
        reply = {"runs": [run], "run_ids": ["lost"], "run": run}
        self.assertEqual(history(reply, [], ["build"]), [run])
        source = {"run_id": "original", "exit_code": 137}
        replay = reply | {"replay_of": "original", "replay_status": "reproduced_failure"}
        with self.assertRaisesRegex(ValueError, "Command result and exit disagree"):
            check_result(replay, 137, 137, source)
        run["exit_code"] = 137
        with self.assertRaisesRegex(ValueError, "Invalid interrupted run"):
            history(reply, [], ["build"])
        run.update(result="failed", finished_at_ns=15, duration_ns=5)
        history(reply, [], ["build"])
        check_result(replay, 137, 137, source)

    def test_invalid_or_mismatched_response_is_never_success(self):
        reply = {"schema_version": 1, "operation": "exec", "ok": True, "extra": 1}
        self.assertEqual(envelope(json.dumps(reply), "exec", 0), reply)
        for change in ({"schema_version": 2}, {"schema_version": True},
                       {"operation": "drop"}, {"ok": 1}, {"ok": False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                envelope(json.dumps(reply | change), "exec", 0)
        with self.assertRaises(ValueError):
            envelope(json.dumps(reply), "exec", 1)
        with self.assertRaises(ValueError):
            envelope(json.dumps(reply) + "\n{}", "exec", 0)
        with self.assertRaises(ValueError):
            envelope('{"schema_version":2,"schema_version":1,"operation":"exec","ok":true}', "exec", 0)
        with self.assertRaises(ValueError):
            envelope(json.dumps(reply | {"extra": float("nan")}), "exec", 0)

    def test_only_the_requested_failure_can_be_reproduced(self):
        source = {"run_id": "old", "exit_code": 1}
        reply = {
            "operation": "replay", "schema_version": 1, "ok": False,
            "replay_of": "old", "replay_status": "reproduced_failure",
            "run": {"run_id": "new", "result": "failed", "exit_code": 1},
        }
        data = envelope(json.dumps(reply), "replay", 1)
        check_result(data, 1, 1, source)
        with self.assertRaises(RuntimeError):
            check_result(data, 1, 0, source)
        for change in ({"replay_of": "other"}, {"replay_status": "changed_outcome"},
                       {"replay_status": "missing_environment"}, {"run": reply["run"] | {"exit_code": 2}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_result(data | change, 1, 1, source)

    def test_replayable_commands_use_the_same_relative_output(self):
        for jobs in (None, 2, 4):
            steps = trial_commands(jobs)
            for argv in steps.values():
                self.assertEqual(argv[1:3], ["-C", "tuner-input"])
            self.assertEqual(steps["build"][-2:], ["-o", "./program"])
            self.assertEqual(steps["probe"][3:], ["./program", "--help"])
            self.assertNotIn("BLOOD_JOBS", " ".join(steps["test"]))

    def test_snapshot_retention_does_not_inflate_branch_growth(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in (*ROOTS, "workspace", "retained"):
                (root / name).mkdir()
            obj = {"workspace_path": str(root / "workspace"), "env": {k: str(root / k) for k in ROOTS}}
            initial = object_bytes(obj)
            data = os.urandom(65536)
            (root / "retained/input").write_bytes(data)
            self.assertEqual(object_bytes(obj), initial)
            (root / "BLOOD_PKG_CACHE/package").write_bytes(data)
            self.assertGreater(object_bytes(obj), initial)

    def test_prior_success_cannot_satisfy_another_command(self):
        run = {
            "run_id": "first", "argv": ["build"], "result": "success", "exit_code": 0,
            "started_at_ns": 10, "finished_at_ns": 15, "duration_ns": 5,
            "stdout_path": "/logs/out", "stderr_path": "/logs/err",
        }
        reply = {"runs": [run], "run_ids": ["first"], "run": run}
        with self.assertRaises(ValueError):
            history(reply, [run], ["build"])
        with self.assertRaises(ValueError):
            history(reply, [], ["test"])
        with self.assertRaises(ValueError):
            history(reply | {"run": run | {"run_id": "second"}}, [], ["build"])

    def test_reject_log_symlink_outside_engine_home(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = Engine(sys.executable, root, "unused", 0)
            outside = root / "unrelated"
            outside.touch()
            (engine.home / "log").symlink_to(outside)
            with self.assertRaises(ValueError):
                engine.private(str(engine.home / "log"), log=True)


class ConfirmationTests(unittest.TestCase):
    def simulate(self, changes):
        self.order = []

        def trial(phase, jobs):
            self.order.append((phase, jobs))
            return {
                "verified": True, "jobs": jobs, "phase": phase,
                "build_ns": {None: 100, 2: 90, 4: 95}[jobs], "test_ns": 100,
                **changes.get((phase, jobs), {}),
            }

        return search_and_confirm(trial)

    def test_bounded_interleaved_confirmation(self):
        result = self.simulate({})
        self.assertEqual(result["recommended_jobs"], 2)
        self.assertEqual([jobs for _, jobs in self.order], [None, 2, None, 4, 2, None, None, 2, 2, None])

    def test_exploratory_confirmation_distinguishes_ratios_that_round_to_the_same_float(self):
        times = iter((10_000_000_001, 10_000_000_000, 10_000_000_000, 9_999_999_999))

        def trial(phase, jobs):
            build = next(times) if phase == "search" else (100 if jobs is None else 95)
            return dict(verified=True, phase=phase, jobs=jobs, build_ns=build, test_ns=20)

        result = search_and_confirm(trial)
        self.assertEqual((result["finalist_jobs"], result["recommended_jobs"]), (4, 4))

    def test_one_regression_retains_default(self):
        for change in ({"build_ns": 99}, {"test_ns": 120}):
            result = self.simulate({("confirm-3", 2): change})
            self.assertEqual(result["status"], "inconclusive")
            self.assertIsNone(result["recommended_jobs"])

    def test_no_decision_after_incomplete_trial(self):
        with self.assertRaises(ValueError):
            self.simulate({("confirm-2", 2): {"verified": False}})
        self.assertNotIn(("confirm-3", None), self.order)

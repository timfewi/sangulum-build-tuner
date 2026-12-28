import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from engine import Engine, ROOTS, check_result, envelope, history, object_bytes
from tune import search_and_confirm, trial_commands


class ContractTests(unittest.TestCase):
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

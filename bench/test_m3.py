import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from measure_m3 import BUILD, compare, invoke, run, validate_group, validate_work
from workload import digest


def base(status, **changes):
    work = {
        "status": status, "reason": "synthetic", "recipe": "blood-v1", "policy": "artifact",
        "package_dir": "fixtures/tiny", "argv": BUILD, "profile": "release", "jobs": "1",
        "inputs_sha256": "a" * 64, "dependencies_sha256": "b" * 64, "toolchain_sha256": "c" * 64,
        "environment_sha256": "d" * 64, "key": "e" * 64, "artifact_sha256": "f" * 64,
        "job_id": "job", "executed": False, "exit_code": 0, "tests_run": False, "command_ns": 0,
        "artifact_bytes": 100, "cache_bytes": 100, "evicted_bytes": 0, "duplicate_count": 0,
        "import_ns": 10, "hash_ns": 5, "copy_ns": 1, "storage_ns": 2, "wait_ns": 0,
        "potential_saved_ns": 0, **changes,
    }
    return {"source_mode": "git_archive", "archive_sha256": "0" * 64,
            "work": work, "run": None, "runs": [], "run_ids": []}


class SharedBuildTests(unittest.TestCase):
    def test_rebuild_after_cache_corruption_cannot_replace_a_required_hit(self):
        cold = base("built", executed=True)
        rebuilt = base("built", executed=True, job_id="new", reason="Reuse disabled after corruption")
        with self.assertRaisesRegex(ValueError, "Unexpected artifact decisions"):
            validate_group("artifact", [cold, rebuilt], False)

    def test_hit_cannot_claim_a_run_or_a_verdict(self):
        self.assertIsNone(validate_work(base("hit"), "artifact", 1))
        for change in ({"command_ns": 1}, {"executed": True}, {"tests_run": True},
                       {"exit_code": 1}, {"status": "fresh"}, {"status": "mismatch"}):
            reply = base("hit")
            reply["work"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_work(reply, "artifact", 1)
        with self.assertRaisesRegex(ValueError, "reported a command"):
            validate_work(base("hit") | {"run": {"exit_code": 0}}, "artifact", 1)

    def test_concurrent_requests_need_the_same_job_and_only_one_execution(self):
        built = base("built", executed=True)
        validate_group("coalesce", [base("joined"), built], True)
        for wrong in (base("joined", job_id="other"), base("joined", executed=True),
                      base("joined", key="1" * 64), base("built", executed=True)):
            with self.assertRaises(ValueError):
                validate_group("coalesce", [built, wrong], True)

    def test_serial_observations_cannot_stand_in_for_parallel_work(self):
        first = base("observed") | {"run": {"started_at_ns": 1, "finished_at_ns": 2}}
        second = base("observed", job_id="other", duplicate_count=1)
        second["run"] = {"started_at_ns": 2, "finished_at_ns": 3}
        with self.assertRaisesRegex(ValueError, "overlap"):
            validate_group("observe", [first, second], True)

    def test_verification_and_invalidation_need_independent_evidence(self):
        cold = base("built")
        hit = base("hit")
        forced = base("verified", expected_sha256="f" * 64, job_id="rebuilt")
        changed = base("built", jobs="2", environment_sha256="2" * 64, key="3" * 64)
        validate_group("controls", [cold, hit, forced, changed], False)
        for pair in ((hit, changed), (base("verified", expected_sha256="0" * 64), changed),
                     (forced, cold), (forced, base("built", key="3" * 64))):
            with self.assertRaises(ValueError):
                validate_group("controls", [cold, hit, *pair], False)

    def test_net_can_be_negative_and_rejects_mismatched_inputs(self):
        left = {"archive_sha256": "0" * 64, "samples": [base("observed")], "wall_ns": 10}
        right = left | {"samples": [base("hit")], "wall_ns": 12}
        self.assertEqual(compare(left, right), -2)
        right["samples"][0]["work"]["toolchain_sha256"] = "9" * 64
        with self.assertRaisesRegex(ValueError, "Incomparable"):
            compare(left, right)

    def test_changed_executable_is_rejected_before_launch(self):
        with tempfile.TemporaryDirectory() as root, patch("measure_m3.command") as launch:
            path = Path(root) / "engine"
            path.write_bytes(b"first")
            engine = SimpleNamespace(path=path, sha256=digest(path))
            path.write_bytes(b"second")
            with self.assertRaisesRegex(ValueError, "executable changed"):
                invoke(engine, "a", "prepare")
            launch.assert_not_called()

    def test_timeout_after_baseline_preserves_evidence_without_net(self):
        args = SimpleNamespace(case="parallel", seconds=80, engine_sha256="0" * 64)
        baseline = {"mode": "observe", "wall_ns": 100}
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stderr(io.StringIO()), \
                patch("measure_m3.inputs", return_value={}), patch("measure_m3.pinned_tools", return_value=""), \
                patch("measure_m3.measure", side_effect=[baseline, TimeoutError("cleanup timed out")]):
            run(args, Path(root))
            result = json.loads((Path(root) / "result.json").read_text())
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["arms"], [baseline])
            self.assertNotIn("net_saved_ns", result)

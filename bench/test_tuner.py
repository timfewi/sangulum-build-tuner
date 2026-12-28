import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from measure_tuner import Benchmark, TUNER, check_run, check_wave, collect, digest, scope_counters, verify
from workload import MAIN, USAGE


def sample(index):
    return {"build_id": str(index), "source_sha256": f"source{index}", "binary_sha256": f"product{index}",
            "help_sha256": f"help{index}", "checked_ns": 10 + index}


def suite():
    ran = {"engine": "release", "stop": "Complete", "ran": 1}
    choices = [{"name": name, "engine": "release", "cached": False, "observation": ran} for name in TUNER.tests]
    return dict(ok=True, release=True, requested_engine="release", exit_code=0, picked=5, executed=5,
                passed=5, failed=0, skipped=0, refused=0, cached=0, omitted=0, choices=choices)


class EvidenceTests(unittest.TestCase):
    def test_native_suite_checks_individual_observations(self):
        data = suite()
        choices = data["choices"]
        ran = choices[0]["observation"]
        verify("test", json.dumps(data), "")
        for change in ({"cached": True}, {"name": choices[1]["name"]}, {"engine": "vm"},
                       {"observation": ran | {"ran": True}}, {"observation": ran | {"stop": "Timeout"}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify("test", json.dumps(data | {"choices": [choices[0] | change, *choices[1:]]}), "")
        with self.assertRaises(ValueError):
            verify("build", '{"ok":false,"ok":true}', "")

    def test_success_needs_consistent_input_and_timing(self):
        run = dict(run_id="a", input_id="a", result="success", exit_code=0, launch_failed=False,
                   changes_error="", evidence_error="", workspace_sha256="b" * 64, output_sha256="c" * 64,
                   started_at_ns=3, finished_at_ns=9, duration_ns=5)
        data = dict(operation="exec", run=run, duration_ns=8)
        check_run(data)
        for change in ({"input_id": "b"}, {"evidence_error": "missing"}, {"launch_failed": True},
                       {"duration_ns": 0}, {"duration_ns": 9}, {"finished_at_ns": 3}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_run(data | {"run": run | change})

    def test_duplicate_products_and_touching_builds_do_not_qualify(self):
        first = {"started_at_ns": 1, "finished_at_ns": 6}
        second = {"started_at_ns": 5, "finished_at_ns": 8}
        jobs = [sample(1), sample(2)]
        self.assertEqual(check_wave(jobs, [first, second]), 2)
        with self.assertRaisesRegex(ValueError, "overlap"):
            check_wave(jobs, [first, second | {"started_at_ns": 6}])
        for key in ("binary_sha256", "help_sha256", "source_sha256"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Duplicate"):
                check_wave([*jobs, sample(3) | {key: jobs[0][key]}], [second])

    def test_gc_requires_exact_preview_before_collection_and_matching_receipt(self):
        ids = ["a", "b"]
        preview = dict(dry_run=True, candidates=ids, collected=[])
        for change in ({"candidates": ids + ["failure"]}, {"candidates": ["a"]}, {"candidates": ["a", "a"]},
                       {"candidates": "ab"}, {"collected": ids}, {"dry_run": 1}):
            call = Mock(return_value=preview | change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "candidates"):
                collect(call, "batch", ids)
            self.assertEqual(call.call_count, 1)
            self.assertIn("--dry-run", call.call_args.args)
        done = dict(dry_run=False, candidates=ids[::-1], collected=ids)
        collect(Mock(side_effect=[preview, done]), "batch", ids)
        for change in ({"candidates": []}, {"collected": ["a"]}, {"dry_run": True}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "match"):
                collect(Mock(side_effect=[preview, done | change]), "batch", ids)

    def test_shared_or_missing_cgroup_has_no_metrics(self):
        with patch.object(Path, "read_text", return_value="0::/shared.slice/session.scope") as read:
            self.assertIsNone(scope_counters())
            read.assert_called_once()
        with patch.object(Path, "read_text", side_effect=["0::/run-example.scope", "1\n2\n"]) as read:
            self.assertIsNone(scope_counters())
            self.assertEqual(read.call_count, 2)
        with patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertIsNone(scope_counters())


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "home").mkdir()
        engine = self.root / "binary"
        engine.write_bytes(b"engine")
        self.args = SimpleNamespace(engine=str(engine), engine_sha256=digest(engine), source=self.root, rev="0" * 40,
                                    builds=2, concurrency=1, case="prepared", seconds=1, disposal="wave")
        self.bench = Benchmark(self.args, self.root)
        self.engine = SimpleNamespace(sha256=digest(engine), env={}, home=self.root / "state",
                                      runs={str(i): dict(started_at_ns=1, finished_at_ns=2) for i in (1, 2)})
        self.bench.engine = self.engine

    def test_wrong_revision_and_dirty_input_stop_before_launch(self):
        root = str(self.root).encode()
        for replies in ([root, b"wrong"], [root, self.args.rev.encode(), b"?? extra"]):
            with patch("measure_tuner.subprocess.check_output", side_effect=replies), self.assertRaises(ValueError):
                self.bench.inputs()
        Path(self.args.engine).write_bytes(b"changed")
        with patch("measure_tuner.command") as launch, self.assertRaisesRegex(ValueError, "executable changed"):
            self.bench.call("capabilities", "capabilities")
        launch.assert_not_called()

    def test_bad_reply_keeps_private_evidence_without_process_environment(self):
        raw = dict(stdout='{"schema_version":1,"operation":"capabilities","ok":true,"ok":true}', stderr="",
                   timed_out=False, argv=[], exit=0, cwd="excluded", env={"TOKEN": "excluded"},
                   user_s=1, system_s=2, peak_rss_kib=1)
        with patch("measure_tuner.Engine", return_value=self.engine), patch.object(self.bench, "inputs", return_value={}), \
                patch("measure_tuner.command", return_value=raw) as launch:
            self.assertEqual(self.bench.run(), "incomplete")
        launch.assert_called_once()
        record = (self.root / "capabilities.json").read_text()
        self.assertNotIn("excluded", record)
        self.assertEqual(json.loads(record)["stdout"], raw["stdout"])
        self.assertEqual(self.bench.result["cli_cpu_s"], 3)
        self.assertNotIn("first_checked_ns", self.bench.result)

    def test_trial_edits_one_file_and_checks_a_separate_help_oracle(self):
        expected = "Sanguis Build Run02" + USAGE
        for i, output in enumerate((TUNER.original, "Sanguis Build Run01" + USAGE, expected + "\n", expected)):
            folder = self.root / str(i)
            original = TUNER.snapshot(folder)
            self.bench.info = {"files_sha256": original}
            branch = dict(name="trial-2", id="branch", workspace_path=str(folder), copy_mode="full", duration_ns=1)
            replies = {"build": '{"ok":true}', "test": json.dumps(suite()), "probe": output}
            steps = [({"run": dict(duration_ns=1, run_id=k, stdout_sha256="help")}, v, "") for k, v in replies.items()]
            with patch.object(self.bench, "operation", side_effect=[*steps, None]), \
                    patch("measure_tuner.commands", return_value=dict.fromkeys(replies, [])), \
                    patch("measure_tuner.product", return_value="new"):
                if output == expected:
                    self.bench.trial(2, branch)
                else:
                    with self.assertRaisesRegex(ValueError, "incorrect output"):
                        self.bench.trial(2, branch)
            self.assertEqual([k for k, v in TUNER.hashes(folder).items() if v != original[k]], [MAIN])

    def test_unverified_history_blocks_drop_and_gc(self):
        self.engine.objects = {"branch": {"workspace_path": str(self.root), "run_ids": ["b", "t", "p", "other"]}}
        pending = [dict(branch="branch", build_id="b", test_id="t", probe_id="p")]
        with patch.object(self.bench, "call") as call, self.assertRaisesRegex(ValueError, "changed before disposal"):
            self.bench.dispose({}, pending)
        call.assert_not_called()

    def test_new_shared_build_or_wrong_archive_is_rejected(self):
        self.bench.info = {"archive_sha256": "expected"}
        obj = dict(name="original", id="id", backend="directory", vm=None, work=None,
                   source_mode="git_archive", archive_sha256="expected")
        for change in ({"work": {"status": "hit"}}, {"archive_sha256": "other"}, {"backend": "firecracker"}):
            with patch.object(self.bench, "call", return_value=obj | change), self.assertRaisesRegex(
                    ValueError, "Wrong object"):
                self.bench.prepare("original")

    def test_failed_second_wave_stops_before_disposing_unverified_work(self):
        for policy, expected in (("wave", [["1"]]), ("end", [])):
            self.args.disposal = policy
            bench = Benchmark(self.args, self.root)
            bench.engine = self.engine
            bench.prepare = Mock(return_value=({"name": "original"}, {}))
            bench.fork = Mock()
            bench.trial = Mock(side_effect=[sample(1), ValueError("bad output")])
            retired = []

            def dispose(wave, pending):
                retired.append([s["build_id"] for s in pending])
                pending.clear()

            with patch("measure_tuner.unchanged_state", return_value={}), patch.object(bench, "dispose", dispose), \
                    self.assertRaisesRegex(ValueError, "bad output"):
                bench.workload()
            self.assertEqual(retired, expected)
            self.assertEqual(bench.result["first_checked_ns"], sample(1)["checked_ns"])

    def test_budget_includes_cleanup_and_final_recheck(self):
        clock = self.bench.start

        def recheck():
            nonlocal clock
            clock += 100_000_000
            return {}

        def work():
            nonlocal clock
            clock += 800_000_000

        with patch("measure_tuner.Engine", return_value=self.engine), patch("measure_tuner.capabilities"), \
                patch.object(self.bench, "inputs", recheck), patch.object(self.bench, "call"), \
                patch.object(self.bench, "workload", work), patch("measure_tuner.time.monotonic_ns", lambda: clock):
            self.assertEqual(self.bench.run(), "incomplete")
        self.assertEqual(self.bench.result["elapsed_ns"], 10**9)
        self.assertIn("deadline", self.bench.result["error"])

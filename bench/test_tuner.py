import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from engine import ROOTS
from measure_tuner import (Benchmark, MIB, TUNER, admission_plan, check_limits, check_run, check_wave, collect,
                           digest, parse_args, scope_counters, verify)
from prepare import commands, preparation_times
from workload import MAIN, USAGE


def sample(index):
    return {"build_id": str(index), "source_sha256": f"source{index}", "binary_sha256": f"product{index}",
            "help_sha256": f"help{index}", "checked_ns": 10 + index}


def suite():
    ran = {"engine": "release", "stop": "Complete", "ran": 1}
    choices = [{"name": name, "engine": "release", "cached": False, "observation": ran} for name in TUNER.tests]
    return dict(ok=True, release=True, requested_engine="release", exit_code=0, picked=5, executed=5,
                passed=5, failed=0, skipped=0, refused=0, cached=0, omitted=0, choices=choices)


def idle(policy=None, **changes):
    return dict(enabled=policy is not None, policy=policy, active_slots=0, reserved_cpu=0,
                reserved_memory_mib=0, reserved_disk_mib=0, observed_bytes=8192,
                available_width=policy["workers"] if policy else None) | changes


class AdmissionTests(unittest.TestCase):
    def plan(self, **changes):
        args = dict(case="auto", builds=4, concurrency=4, cpu=4, memory_mib=1024, disk_mib=2560, objective="batch")
        return admission_plan(SimpleNamespace(**(args | changes)))

    def test_auto_first_and_batch_selection(self):
        for changes, expected in (
            ({"builds": 1}, ("fresh", 1)), ({"builds": 2}, ("fresh", 2)),
            ({"builds": 2, "cpu": 1}, ("prepared", 1)), ({"concurrency": 1}, ("prepared", 1)),
            ({"builds": 8}, ("prepared", 2)), ({"objective": "first"}, ("fresh", 2)),
            ({"disk_mib": 2559}, ("fresh", 2)), ({"memory_mib": 1023}, ("fresh", 2)),
            ({"disk_mib": 1279}, ("fresh", 1)), ({"memory_mib": 511}, (None, 0)),
        ):
            with self.subTest(changes=changes):
                plan = self.plan(**changes)
                self.assertEqual((plan["chosen_case"], plan["width"]), expected)

    def test_eight_edit_batch_can_trade_two_fresh_slots_for_one_prepared(self):
        for cap in ({"disk_mib": 1792}, {"memory_mib": 896}):
            for builds, objective, expected in (
                (2, "batch", ("fresh", 2, "one_parallel_wave")),
                (4, "batch", ("fresh", 2, "wider_fresh")),
                (8, "batch", ("prepared", 1, "eight_edit_crossover")),
                (8, "first", ("fresh", 2, "first_result")),
            ):
                with self.subTest(cap=cap, builds=builds, objective=objective):
                    plan = self.plan(cpu=2, concurrency=2, builds=builds, objective=objective, **cap)
                    self.assertEqual(plan["widths"], {"fresh": 2, "prepared": 1})
                    self.assertEqual((plan["chosen_case"], plan["policy"]["workers"], plan["reason"]), expected)
        for changes, expected in (
            ({"case": "fresh", "objective": None, "memory_mib": 896}, ("fresh", 2, "explicit")),
            ({"disk_mib": 1279}, ("fresh", 1, "fresh_only")),
            ({"cpu": 1}, ("prepared", 1, "amortize_setup")),
            ({}, ("prepared", 2, "amortize_setup")),
            ({"disk_mib": 895}, (None, 0, "insufficient_capacity")),
        ):
            with self.subTest(changes=changes):
                plan = self.plan(builds=8, **changes)
                self.assertEqual((plan["chosen_case"], plan["width"], plan["reason"]), expected)

    def test_explicit_mode_never_switches_at_capacity_edges(self):
        for case, width, ram, disk in (("fresh", 1, 512, 896), ("fresh", 2, 896, 1792),
                                       ("prepared", 1, 640, 1280), ("prepared", 2, 1024, 2560)):
            for dr, dd in ((0, 0), (-1, 0), (0, -1)):
                with self.subTest(case=case, ram=ram + dr, disk=disk + dd):
                    plan = self.plan(case=case, objective=None, memory_mib=ram + dr, disk_mib=disk + dd)
                    expected = width - int(bool(dr or dd))
                    self.assertEqual((plan["chosen_case"], plan["width"]), (case if expected else None, expected))
                    if not expected:
                        self.assertIsNone(plan["policy"])

    def test_optional_flags_are_atomic_canonical_and_bounded(self):
        with tempfile.TemporaryDirectory() as tmp, patch("sys.stderr"):
            common = ["--engine", sys.executable, "--engine-sha256", "0" * 64, "--source", tmp,
                      "--rev", "0" * 40, "--output", tmp]
            base = common + ["--builds", "4", "--case"]
            budget = ["--cpu", "2", "--memory-mib", "1024", "--disk-mib", "2560"]
            auto = ["auto", "--disposal", "wave"]
            self.assertEqual(parse_args(base + auto + budget).objective, "batch")
            for invalid in (auto, auto + budget[:-2], ["fresh", "--disposal", "end", *budget],
                            ["prepared", "--disposal", "wave", *budget, "--objective", "first"],
                            auto + ["--case=fresh"], auto + budget + ["--cpu=1"],
                            auto + budget[:-1] + ["1073741825"]):
                with self.subTest(args=invalid), self.assertRaises(SystemExit):
                    parse_args(base + invalid)
            for cpu in ("0", "01", "+1", "-1", "1.0", "65537"):
                with self.subTest(cpu=cpu), self.assertRaises(SystemExit):
                    parse_args(base + auto + ["--cpu", cpu] + budget[2:])
            with self.assertRaises(SystemExit):
                parse_args(common + ["--builds", "16", "--case"] + auto + budget)
            with self.assertRaises(SystemExit):
                parse_args(base + auto + budget + ["--objective", "other"])
            legacy = parse_args(base + ["fresh", "--disposal", "end", "--concurrency", "4"])
            self.assertIsNone(legacy.cpu)
            self.assertEqual(legacy.concurrency, 4)

    def test_only_clear_can_report_unknown_usage(self):
        check_limits(idle(observed_bytes=0), None, 896)
        check_limits(idle(observed_bytes=None), None, 896, clearing=True)
        for change in ({"enabled": 0}, {"available_width": 0}, {"policy": {}}, {"observed_bytes": None},
                       {"observed_bytes": False}, {"observed_bytes": -1}, {"observed_bytes": 896 * MIB + 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_limits(idle() | change, None, 896)

    def test_policy_requires_exact_integers_idle_counters_and_rounded_width(self):
        policy = self.plan()["policy"]
        data = idle(policy)
        single = self.plan(cpu=1)["policy"]
        check_limits(idle(single, observed_bytes=1), single, 2560)
        with self.assertRaisesRegex(ValueError, "observed_bytes"):
            check_limits(idle(single, observed_bytes=0), single, 2560, full=False)
        for change in ({"enabled": 1}, {"available_width": True}, {"available_width": 1.0}, {"work": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_limits(idle(single) | change, single, 2560)
        for key in ("active_slots", "reserved_cpu", "reserved_memory_mib", "reserved_disk_mib"):
            for bad in (False, 1, -1, 0.0):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    check_limits(data | {key: bad}, policy, 2560)
        for key in policy:
            for bad in (True, float(policy[key]), policy[key] + 1):
                with self.subTest(key=key, bad=bad), self.assertRaises(ValueError):
                    check_limits(idle(policy | {key: bad}), policy, 2560)
        boundary = idle(policy, observed_bytes=2048 * MIB)
        check_limits(boundary, policy, 2560)
        over = boundary | {"observed_bytes": 2048 * MIB + 1}
        with self.assertRaises(ValueError):
            check_limits(over, policy, 2560, full=False)
        with self.assertRaises(ValueError):
            check_limits(over | {"available_width": 1}, policy, 2560)
        check_limits(over | {"available_width": 1}, policy, 2560, full=False)


class EvidenceTests(unittest.TestCase):
    def test_original_steps_must_fit_the_command_and_have_exact_types(self):
        env = {key: key for key in ROOTS}
        base = dict(env=env, run=dict(duration_ns=6))
        outputs = ['{"ok":true}', json.dumps(suite()), TUNER.original]
        with patch("prepare.executable", return_value=sys.executable):
            steps = [dict(phase=k, argv=a, env=env, exit=0, timed_out=False, elapsed_ns=2,
                          stdout=text, stderr="") for (k, a), text in zip(commands().items(), outputs, strict=True)]

            def times(change):
                return preparation_times(base, "\n".join(map(json.dumps, [steps[0] | change, *steps[1:]])), "")

            self.assertEqual(times({}), dict(build_ns=2, test_ns=2, probe_ns=2))
            for change in (dict(elapsed_ns=3), dict(elapsed_ns=True), dict(elapsed_ns=0),
                           dict(exit=False), dict(timed_out=0), dict(phase="probe")):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    times(change)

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

    def test_infeasible_explicit_case_never_opens_an_engine(self):
        self.args = SimpleNamespace(**(vars(self.args) | dict(case="prepared", cpu=1, memory_mib=639,
                                                             disk_mib=1280, objective=None)))
        bench = Benchmark(self.args, self.root)
        with patch("measure_tuner.Engine") as engine:
            self.assertEqual(bench.run(), "incomplete")
        engine.assert_not_called()
        self.assertEqual(bench.result["admission"]["widths"], {"fresh": 1, "prepared": 0})
        self.assertIsNone(bench.result["verified_builds_per_second"])

    def test_policy_failure_stops_at_first_bad_receipt(self):
        args = SimpleNamespace(**(vars(self.args) | dict(case="auto", cpu=1, memory_mib=640, disk_mib=1280,
                                                        objective="batch", seconds=10)))
        for stage in ("before", "set", "ready", "final", "clear", "disabled"):
            bench = Benchmark(args, self.root)
            policy = bench.admission["policy"]
            labels = []

            def call(label, op, *options):
                labels.append(label)
                if op == "capabilities":
                    return {}
                enabled = label in ("limits-set", "limits-ready", "limits-final")
                return idle(policy if enabled else None, active_slots=int(label == "limits-" + stage))

            with self.subTest(stage=stage), patch("measure_tuner.Engine", return_value=self.engine), \
                    patch("measure_tuner.capabilities"), patch.object(bench, "inputs", return_value={}), \
                    patch.object(bench, "call", call), patch.object(bench, "workload") as work:
                self.assertEqual(bench.run(), "incomplete")
                self.assertEqual(labels[-1], "limits-" + stage)
                self.assertEqual(len(labels), len(set(labels)))
                self.assertEqual(work.called, stage in ("final", "clear", "disabled"))
                self.assertIsNone(bench.result["verified_builds_per_second"])

    def test_zero_enabled_usage_stops_before_work_on_set_or_readback(self):
        args = SimpleNamespace(**(vars(self.args) | dict(cpu=2, memory_mib=896, disk_mib=2560, objective=None)))
        for index, label in ((2, "limits-set"), (3, "limits-ready")):
            bench = Benchmark(args, self.root)
            policy = bench.admission["policy"]
            steps = [idle(observed_bytes=0), {}, idle(policy), idle(policy)]
            steps[index]["observed_bytes"] = 0
            with self.subTest(label=label), patch("measure_tuner.Engine", return_value=self.engine), \
                    patch("measure_tuner.capabilities"), patch.object(bench, "inputs", return_value={}), \
                    patch.object(bench, "call", side_effect=steps) as call, patch.object(bench, "workload") as work:
                self.assertEqual(bench.run(), "incomplete")
                work.assert_not_called()
                self.assertIn("observed_bytes", bench.result["error"])
                self.assertEqual(call.call_args.args[0], label)
                self.assertIsNone(bench.result["verified_builds_per_second"])

    def test_no_clear_or_retry_after_workload_or_input_failure(self):
        args = SimpleNamespace(**(vars(self.args) | dict(case="fresh", cpu=1, memory_mib=512,
                                                        disk_mib=896, objective=None)))
        for failure in ("resource_limit", "changed", "timeout"):
            bench = Benchmark(args, self.root)
            policy = bench.admission["policy"]
            steps = [idle(), {}, idle(policy), idle(policy)]
            inputs = [{}, {"changed": True} if failure == "changed" else {}]
            error = {"resource_limit": RuntimeError("resource_limit"), "timeout": TimeoutError("deadline")}
            with self.subTest(failure=failure), patch("measure_tuner.Engine", return_value=self.engine), \
                    patch("measure_tuner.capabilities"), patch.object(bench, "inputs", side_effect=inputs), \
                    patch.object(bench, "call", side_effect=steps) as call, \
                    patch.object(bench, "workload", side_effect=error.get(failure)) as work:
                self.assertEqual(bench.run(), "incomplete")
                work.assert_called_once()
                self.assertEqual(call.call_count, 4)
                self.assertEqual(call.call_args_list[2].args, (
                    "limits-set", "limits", "--set", "--workers", "1", "--cpu", "1", "--memory-mib", "512",
                    "--disk-mib", "896", "--job-cpu", "1", "--job-memory-mib", "384", "--job-disk-mib", "256"))

    def test_bad_wave_snapshot_blocks_disposal_and_next_wave(self):
        args = SimpleNamespace(**(vars(self.args) | dict(cpu=1, memory_mib=640, disk_mib=1280, objective=None)))
        bench = Benchmark(args, self.root)
        bench.engine = self.engine
        bench.prepare = Mock(return_value=({"name": "original"}, {}))
        bench.fork = Mock()
        bench.trial = Mock(return_value=sample(1))
        policy = bench.admission["policy"]
        bench.call = Mock(side_effect=[idle(policy), idle(policy, reserved_cpu=1)])
        with patch("measure_tuner.unchanged_state", return_value={}), patch.object(bench, "dispose") as dispose, \
                self.assertRaisesRegex(ValueError, "reserved_cpu"):
            bench.workload()
        dispose.assert_not_called()
        bench.fork.assert_called_once_with(1)
        self.assertEqual(bench.call.call_count, 2)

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
        expected = "Sangulum Build Run02" + USAGE
        for i, output in enumerate((TUNER.original, "Sangulum Build Run01" + USAGE, expected + "\n", expected)):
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

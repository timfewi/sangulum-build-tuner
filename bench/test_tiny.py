import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from measure_tiny import (
    PROBE, TCC, Trace, capabilities, check_identities, check_overlap, check_vm, digest,
    host_boot_sha256, peak_overlap, probe_output, verify_logs,
)
from metrics import sample_disk, scan_home, scope_snapshot


FLAGS = dict(filesystem_snapshot=True, memory_snapshot=True, process_resume=True, hardware_isolation=True)
AVAILABLE = dict(operation="capabilities", backend="firecracker", available=True, reason="ready", capabilities=FLAGS)
KVM = dict(AVAILABLE, backend="kvm", experimental=True, format="kvm-x86_64-linux-full-v1")
BUNDLE = {"kernel": "a" * 64, "initrd": "b" * 64}


def reply(data, code=0, timed_out=False):
    return {
        "argv": [], "cwd": "private", "env": {"PATH": "private"}, "stderr": "",
        "exit": code, "timed_out": timed_out, "elapsed_ns": 1, "user_s": 0, "system_s": 0, "peak_rss_kib": 0,
        "stdout": json.dumps({"schema_version": 1, "ok": code == 0, **data}),
    }


def snapshot(name, operation, sequence):
    return {
        "backend": "firecracker", "id": name, "operation": operation, "run_ids": [],
        "env": {"SANGULUM_INSTANCE_ID": name}, "workspace_path": "/data/workspace",
        "vm": {"format": "fc-1.19.0-v13-full-x86_64", "memory_mib": 96, "stopped": True,
               "generation": f"{name}-{sequence}", "sequence": sequence,
               "kernel_sha256": BUNDLE["kernel"], "initrd_sha256": BUNDLE["initrd"],
               "state_sha256": "c" * 64, "ram_sha256": "d" * 64, "disk_sha256": "e" * 64},
    }


def kvm_snapshot(instance, operation, sequence, generation):
    obj = snapshot(str(UUID(int=instance)), operation, sequence)
    obj["backend"] = "kvm"
    obj["vm"].update(format=KVM["format"], host_boot_sha256="f" * 64, generation=str(UUID(int=generation)))
    return obj


class TinyChecks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        binary = self.root / "engine"
        binary.write_bytes(b"synthetic")
        self.fixture = self.root / "build.sh"
        self.fixture.write_bytes(b"synthetic fixture")
        self.fixture_pin = digest(self.fixture)
        self.trace = Trace(SimpleNamespace(
            engine=str(binary), engine_sha256=digest(binary), source=self.root, rev="a" * 40,
            fixture=self.fixture, vm_dir=self.root, case="prepared", backend="firecracker",
            seconds=80, concurrency=2, builds=2, scope_counters=False, sample_disk_ms=None,
        ), self.root)

    def simulate(self, *replies):
        with patch("measure_tiny.FIXTURE", self.fixture_pin), \
                patch.object(self.trace, "bundle", return_value=BUNDLE), \
                patch.object(self.trace, "source", return_value="0" * 64), \
                patch("measure_tiny.command", side_effect=replies) as launch:
            self.trace.run()
        result = json.loads((self.trace.directory / "result.json").read_text())
        return result, [c.args[0] for c in launch.call_args_list]

    def simulate_kvm(self, *replies):
        self.trace.args.backend = "kvm"
        self.trace = Trace(self.trace.args, Path(tempfile.mkdtemp(dir=self.root)))
        return self.simulate(*replies)

    def test_unavailable_stops_at_explicit_probe(self):
        self.trace.args.sample_disk_ms = 10
        with patch("measure_tiny.scope_snapshot") as snapshot, patch("metrics.scan_home") as scan:
            result, calls = self.simulate(reply(AVAILABLE | {"available": False, "reason": "no KVM"}))
        snapshot.assert_not_called()
        scan.assert_not_called()
        self.assertEqual((result["scope_status"], result["disk"]), ("disabled", None))
        self.assertEqual((result["status"], result["reason"]), ("skipped", "no KVM"))
        self.assertEqual(calls, [[self.trace.args.engine, "capabilities", "--backend", "firecracker", "--json"]])

    def test_only_supported_kvm_unavailability_skips(self):
        unavailable = dict(KVM, available=False, reason="no device")
        with patch("measure_tiny.host_boot_sha256") as boot:
            result, calls = self.simulate_kvm(reply(unavailable))
        boot.assert_not_called()
        self.assertEqual((result["status"], result["reason"]), ("skipped", "no device"))
        self.assertEqual(calls, [[self.trace.args.engine, "capabilities", "--backend", "kvm", "--json"]])
        inputs = json.loads((self.trace.directory / "inputs.json").read_text())
        self.assertEqual(inputs["expected_guest_tcc_sha256"], TCC)
        self.assertNotIn("tcc", inputs["bundle"])
        for bad in (dict(AVAILABLE, backend="kvm", available=False), dict(unavailable, experimental=1),
                    dict(unavailable, format="fc-1.19.0-v13-full-x86_64"), dict(unavailable, reason=" "),
                    dict(unavailable, backend="firecracker"), dict(unavailable, available=0),
                    dict(unavailable, capabilities=dict(FLAGS, process_resume=False)), dict(unavailable, vm={}),
                    dict(KVM, experimental=False)):
            with self.subTest(bad=bad):
                result, calls = self.simulate_kvm(reply(bad))
                self.assertEqual((result["status"], len(calls)), ("incomplete", 1))

    def test_failed_or_cross_backend_kvm_request_never_falls_back(self):
        failure = reply({"operation": "prepare", "error": {"code": "kvm_timeout", "message": "failed"}}, 1)
        for bad in (failure, reply(dict(AVAILABLE, operation="prepare"))):
            with self.subTest(bad=bad):
                result, calls = self.simulate_kvm(reply(KVM), bad)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual([c[1] for c in calls], ["capabilities", "prepare"])
                self.assertTrue(all(c[c.index("--backend") + 1] == "kvm" for c in calls))

    def test_scope_keeps_zero_distinct_from_missing_and_rejects_children(self):
        readings = {"cgroup": "0::/user.slice/run-test.scope", "cgroup.procs": str(os.getpid()),
                    "cpu.stat": "usage_usec 123", "memory.events": "max 2\noom 1\noom_kill 0",
                    "memory.stat": "pgsteal 6"}

        def read(path):
            if path.name not in readings:
                raise FileNotFoundError
            return readings[path.name]

        with patch.object(Path, "read_text", read), patch.object(Path, "iterdir", return_value=[]):
            group, values = scope_snapshot()
            self.assertEqual(values, dict(cpu_usec=123, peak_including_cache_bytes=None, max_events=2,
                                          oom_events=1, oom_kills=0, reclaimed_pages=6))
            self.assertEqual(scope_snapshot(partial=False), (None, None))
            readings["memory.peak"] = "4096"
            self.assertEqual(scope_snapshot(group)[1]["peak_including_cache_bytes"], 4096)
            self.assertEqual(scope_snapshot(partial=False)[1], dict(cpu_usec=123, peak_including_cache_bytes=4096,
                                                                    max_events=2, oom_kills=0, reclaimed_pages=6))
            with patch.object(Path, "iterdir", return_value=[self.root]):
                self.assertEqual(scope_snapshot(), (None, None))
            readings["cgroup"] = "0::/run-other.scope"
            self.assertEqual(scope_snapshot(group), (None, None))

    def test_unavailable_scope_does_not_skip_or_retry_a_failed_build(self):
        self.trace.args.scope_counters = True
        with patch("measure_tiny.scope_snapshot", return_value=(None, None)) as snapshot:
            result, calls = self.simulate(reply(AVAILABLE), reply({}, -9, timed_out=True))
        snapshot.assert_called_once_with()
        self.assertEqual((result["status"], len(calls)), ("incomplete", 2))
        self.assertEqual((result["scope_status"], result["scope_before"], result["scope_after"]),
                         ("unavailable", None, None))

    def test_expired_scan_is_not_a_zero_byte_reading(self):
        (self.trace.home / "file").write_bytes(b"data")
        self.assertIsNone(scan_home(self.trace.home, threading.Event(), 0))
        with sample_disk(self.trace.home, 1, 0) as disk:
            pass
        self.assertEqual((disk["samples"], disk["periodic_max_bytes"]), (0, None))

    def test_scan_counts_links_once_and_does_not_follow_replaced_directory(self):
        home = self.trace.home
        (home / "file").write_bytes(b"data")
        (home / "copy").hardlink_to(home / "file")
        (home / "outside").symlink_to(self.root)
        provisional = home / ".new"
        provisional.mkdir()
        expected = sum(p.lstat().st_blocks * 512 for p in (home / "file", home / "outside", provisional))
        original = os.open

        def replace(name, *args, **kwargs):
            if name == provisional.name:
                provisional.rename(self.root / "retired")
                provisional.symlink_to(self.root)
            return original(name, *args, **kwargs)

        with patch("metrics.os.open", replace):
            self.assertEqual(scan_home(home, threading.Event(), self.trace.deadline), (expected, 1))

    def test_transient_sample_survives_disposal_without_a_sample_log(self):
        self.trace.args.sample_disk_ms = 1
        sampled = threading.Event()

        def scan(*args):
            reading = scan_home(*args)
            if reading and reading[0]:
                sampled.set()
            return reading

        def workload():
            path = self.trace.home / ".provisional"
            path.write_bytes(b"x" * 65536)
            self.assertTrue(sampled.wait(2))
            path.unlink()
            self.trace.result.update(built_bytes=0, checked_bytes=0, retained_bytes=0)

        with patch("metrics.scan_home", scan), patch.object(self.trace, "workload", workload):
            result, _ = self.simulate(reply(AVAILABLE))
        self.assertEqual(result["status"], "complete")
        disk = result["disk"]
        self.assertGreater(disk["max_bytes"], disk["final_bytes"])
        self.assertEqual(disk["max_bytes"], disk["periodic_max_bytes"])
        self.assertGreater(disk["samples"], 0)
        self.assertTrue(all(isinstance(value, int) for value in disk.values()))

    def test_observer_joins_on_cancellation_and_propagates_scan_errors(self):
        started = threading.Event()
        stopped = threading.Event()

        def scan(home, stop, deadline):
            started.set()
            if stop.wait(2):
                stopped.set()

        with patch("metrics.scan_home", scan), self.assertRaises(KeyboardInterrupt):
            with sample_disk(self.trace.home, 1000, self.trace.deadline):
                self.assertTrue(started.wait(2))
                raise KeyboardInterrupt
        self.assertTrue(stopped.is_set())
        started.clear()

        def fail(*args):
            started.set()
            raise PermissionError("unreadable")

        with patch("metrics.scan_home", fail), self.assertRaises(PermissionError):
            with sample_disk(self.trace.home, 1, self.trace.deadline):
                self.assertTrue(started.wait(2))

    def test_failed_or_malformed_probe_is_not_a_skip(self):
        unavailable = AVAILABLE | {"available": False}
        failed = reply(unavailable | {"error": {"code": "io", "message": "failed"}}, 1)
        duplicate = reply(unavailable)
        duplicate["stdout"] = duplicate["stdout"][:-1] + ', "available": false}'
        for bad in (failed, duplicate, reply(unavailable | {"schema_version": 2}), reply(unavailable | {"reason": ""})):
            with self.subTest(bad=bad):
                result, calls = self.simulate(bad)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(len(calls), 1)

    def test_trace_excludes_process_environment_and_host_inventory(self):
        self.simulate(reply(AVAILABLE | {"available": False}))
        inputs = json.loads((self.root / "inputs.json").read_text())
        self.assertEqual(set(inputs), {"rev", "archive_sha256", "engine_sha256", "bundle",
                                       "fixture_sha256", "driver_sha256"})
        stored = json.loads((self.root / "capabilities.json").read_text())
        self.assertFalse({"env", "cwd"} & stored.keys())
        self.assertNotIn("private", json.dumps(stored))

    def test_logged_hit_cannot_replace_the_fixture_run(self):
        hit = snapshot("parent", "prepare", 1) | {
            "capabilities": FLAGS, "work": {"status": "hit", "tests_run": True},
            "run": {"result": "success", "exit_code": 0},
        }
        result, calls = self.simulate(reply(AVAILABLE), reply(hit))
        self.assertEqual((result["status"], len(calls)), ("incomplete", 2))
        self.assertIn("Unexpected shared build", result["error"])
        self.assertNotIn("first_correct_ns", result)

    def test_mismatch_and_missing_isolation_are_errors(self):
        for bad in ({"backend": "directory"}, {"available": 1}, {"capabilities": FLAGS | {"process_resume": False}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                capabilities(AVAILABLE | bad, "firecracker")

    def test_boot_error_is_not_retried_or_replaced_with_directory(self):
        error = {"operation": "prepare", "error": {"code": "vmm_api", "message": "failed"}}
        result, calls = self.simulate(reply(AVAILABLE), reply(error, 1))
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("vmm_api", result["error"])
        self.assertEqual([c[1] for c in calls], ["capabilities", "prepare"])
        self.assertEqual(calls[-1][-9:], ["--backend", "firecracker", "--json", "--", "sh", "-ec",
                                        self.fixture.read_text(), "build", "41"])

    def test_timeout_keeps_interrupted_reply(self):
        result, calls = self.simulate(reply(AVAILABLE), reply({}, -9, timed_out=True))
        self.assertEqual((result["status"], len(calls)), ("incomplete", 2))
        self.assertTrue(json.loads((self.root / "prepare-parent.json").read_text())["timed_out"])
        self.assertNotIn("first_correct_ns", result)

    def test_changed_engine_is_rejected_before_probe(self):
        Path(self.trace.args.engine).write_bytes(b"changed")
        result, calls = self.simulate()
        self.assertIn("Engine executable changed", result["error"])
        self.assertEqual(calls, [])

    def test_changed_fixture_is_not_executed(self):
        self.fixture.write_bytes(b"changed")
        result, calls = self.simulate()
        self.assertIn("Unexpected build fixture", result["error"])
        self.assertEqual(calls, [])

    def test_bundle_requires_the_reference_compiler(self):
        for name in ("tcc", "kernel", "initrd", "mkfs", "setpriv", "firecracker"):
            (self.root / name).write_bytes(b"unverified")
        (self.root / "tcc").chmod(0o500)
        for backend in ("directory", "firecracker"):
            self.trace.args.backend = backend
            with self.subTest(backend=backend), self.assertRaisesRegex(ValueError, "TinyCC"):
                self.trace.bundle()

    def test_only_directory_accepts_compiler_alone_and_ignores_vm_files(self):
        compiler = self.root / "tcc"
        compiler.write_bytes(b"reference")
        compiler.chmod(0o500)
        expected = {"tcc": digest(compiler)}
        with patch("measure_tiny.TCC", expected["tcc"]):
            with self.assertRaisesRegex(ValueError, "kernel"):
                self.trace.bundle()
            self.trace.args.backend = "directory"
            self.assertEqual(self.trace.bundle(), expected)
            for name in ("kernel", "initrd", "mkfs", "setpriv", "firecracker"):
                (self.root / name).write_bytes(name.encode())
            self.assertEqual(self.trace.bundle(), expected)
            self.trace.args.backend = "firecracker"
            self.assertEqual(set(self.trace.bundle()), {"tcc", "kernel", "initrd", "mkfs", "setpriv", "firecracker"})

    def test_kvm_requires_only_the_three_boot_files(self):
        self.trace.args.backend = "kvm"
        files = ("mkfs", "kernel", "initrd")
        for name in files:
            path = self.root / name
            with self.assertRaisesRegex(ValueError, name):
                self.trace.bundle()
            path.symlink_to(self.fixture)
            with self.assertRaisesRegex(ValueError, name):
                self.trace.bundle()
            path.unlink()
            path.write_bytes(name.encode())
        with self.assertRaisesRegex(ValueError, "executable mkfs"):
            self.trace.bundle()
        (self.root / "mkfs").chmod(0o500)
        expected = {name: digest(self.root / name) for name in files}
        self.assertEqual(self.trace.bundle(), expected)
        for name in ("firecracker", "setpriv", "tcc"):
            (self.root / name).write_bytes(b"unused")
        self.assertEqual(self.trace.bundle(), expected)
        self.trace.args.backend = "firecracker"
        with self.assertRaisesRegex(ValueError, "TinyCC"):
            self.trace.bundle()

    def test_directory_rejects_missing_linked_nonexecutable_and_public_inputs(self):
        self.trace.args.backend = "directory"
        compiler = self.root / "tcc"
        with self.assertRaisesRegex(ValueError, "tcc"):
            self.trace.bundle()
        self.fixture.chmod(0o500)
        compiler.symlink_to(self.fixture)
        with patch("measure_tiny.TCC", self.fixture_pin):
            with self.assertRaisesRegex(ValueError, "tcc"):
                self.trace.bundle()
            compiler.unlink()
            compiler.write_bytes(self.fixture.read_bytes())
            compiler.chmod(0o400)
            with self.assertRaisesRegex(ValueError, "TinyCC"):
                self.trace.bundle()
            compiler.chmod(0o500)
            self.root.chmod(0o750)
            with self.assertRaisesRegex(ValueError, "private"):
                self.trace.bundle()

    def test_directory_rejects_output_that_splits_the_compiler_search_path(self):
        self.trace.args.backend = "directory"
        self.trace.directory = self.root / "output:split"
        self.trace.directory.mkdir()
        with self.assertRaisesRegex(ValueError, "output path"), self.trace.compiler_path():
            self.fail("Ambiguous compiler path exposed")

    def test_directory_stages_only_verified_bytes_and_cleans_up_on_failure(self):
        self.trace.args.backend = "directory"
        original = self.trace.env["PATH"]
        compiler = self.root / "tcc"
        compiler.write_bytes(b"reference")
        compiler.chmod(0o700)
        with patch("measure_tiny.TCC", digest(compiler)):
            with self.assertRaises(KeyboardInterrupt), self.trace.compiler_path():
                tools = Path(self.trace.env["PATH"].split(os.pathsep)[0])
                staged = tools / "tcc"
                self.assertEqual(list(tools.iterdir()), [staged])
                self.assertFalse(staged.is_symlink())
                self.assertTrue(os.access(staged, os.X_OK))
                self.assertEqual(digest(staged), digest(compiler))
                raise KeyboardInterrupt
            self.assertFalse(tools.exists())
            self.assertEqual(self.trace.env["PATH"], original)
            compiler.write_bytes(b"replaced")
            with self.assertRaisesRegex(ValueError, "staging"), self.trace.compiler_path():
                self.fail("Changed compiler exposed")

    def test_git_head_and_clean_checkout_are_both_required(self):
        root = str(self.root).encode()
        for responses in ([root, b"wrong"], [root, self.trace.args.rev.encode(), b"?? untracked"]):
            with patch("measure_tiny.subprocess.check_output", side_effect=responses), self.assertRaises(ValueError):
                self.trace.source()

    def test_fork_retains_state_and_resume_advances_once(self):
        parent = snapshot("parent", "prepare", 1)
        child = snapshot("child", "fork", 1)
        resumed = snapshot("child", "exec", 2)
        check_vm(child, BUNDLE, parent)
        check_vm(resumed, BUNDLE, child)
        for obj, change, prior in (
            (child, {"disk_sha256": "f" * 64}, parent), (child, {"stopped": False}, parent),
            (resumed, {"sequence": 3}, child), (resumed, {"initrd_sha256": "c" * 64}, child),
            (parent | {"operation": "inspect"}, {"ram_sha256": "f" * 64}, parent),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_vm(obj | {"vm": obj["vm"] | change}, BUNDLE, prior)
        with self.assertRaises(ValueError):
            check_vm(child | {"env": parent["env"]}, BUNDLE, parent)

    def test_host_boot_hash_uses_only_the_trimmed_canonical_id(self):
        boot = str(UUID(int=123)).encode()
        with patch.object(Path, "read_bytes", return_value=b" " + boot + b"\n"):
            self.assertEqual(host_boot_sha256(), hashlib.sha256(boot).hexdigest())
        with patch.object(Path, "read_bytes", return_value=b"malformed"), self.assertRaises(ValueError):
            host_boot_sha256()

    @patch("measure_tiny.host_boot_sha256", return_value="f" * 64)
    def test_kvm_snapshot_is_bound_to_the_host_and_lineage(self, boot):
        parent = kvm_snapshot(1, "prepare", 1, 10)
        child = kvm_snapshot(2, "fork", 1, 11)
        resumed = kvm_snapshot(2, "exec", 2, 12)
        for obj, prior in ((parent, None), (child, parent), (resumed, child)):
            check_vm(obj, BUNDLE, prior)
            for change in ({"format": "fc-1.19.0-v13-full-x86_64"}, {"host_boot_sha256": "0" * 64},
                           {"host_boot_sha256": None}, {"kernel_sha256": "c" * 64}, {"sequence": True},
                           {"generation": "bad"}, {"stopped": False}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    check_vm(obj | {"vm": obj["vm"] | change}, BUNDLE, prior)
        with self.assertRaisesRegex(ValueError, "generation"):
            check_vm(kvm_snapshot(2, "exec", 2, 11), BUNDLE, child)
        boot.return_value = "0" * 64
        with self.assertRaisesRegex(ValueError, "host boot"):
            check_vm(resumed | {"vm": resumed["vm"] | {"host_boot_sha256": boot.return_value}}, BUNDLE, child)

    @patch("measure_tiny.host_boot_sha256", return_value="f" * 64)
    def test_kvm_probe_verifies_guest_compiler_and_instance_without_host_tcc(self, _boot):
        self.trace.args.backend = "kvm"
        self.trace.hashes = BUNDLE | {"mkfs": "c" * 64}
        self.trace.archive = "d" * 64
        branch = kvm_snapshot(2, "fork", 1, 11) | {"parent_id": str(UUID(int=1)), "runs": []}
        obj = kvm_snapshot(2, "exec", 2, 12)
        out, err = self.trace.home / "out", self.trace.home / "err"
        err.write_bytes(b"")
        run = dict(run_id="probe", argv=["sh", "-ec", PROBE, "probe", "kvm"], result="success",
                   exit_code=0, started_at_ns=1, finished_at_ns=2, duration_ns=1, stdout_path=str(out),
                   stderr_path=str(err), stderr_sha256=digest(err))
        obj.update(name="b42", kind="branch", state="ready", source_mode="git_archive", copy_mode="full",
                   revision=self.trace.args.rev, archive_sha256=self.trace.archive, parent_id=branch["parent_id"],
                   duration_ns=2, run_ids=["probe"], runs=[run], run=run)
        expected = f"result=42\ntcc={TCC}\ninstance={obj['id']} sequence=2\n{obj['id']}\n"
        with patch.object(self.trace, "call", return_value=obj):
            out.write_text(expected)
            run["stdout_sha256"] = digest(out)
            self.trace.object("exec", "b42", branch, 42, True)
            for wrong in (expected.replace(TCC, "c" * 64), expected.replace("sequence=2", "sequence=1"),
                          expected.replace(obj["id"], branch["parent_id"])):
                out.write_text(wrong)
                run["stdout_sha256"] = digest(out)
                with self.assertRaisesRegex(ValueError, "Incorrect stdout"):
                    self.trace.object("exec", "b42", branch, 42, True)

    def test_private_identity_cannot_alias_a_sibling(self):
        first = snapshot("one", "exec", 2) | {"run_ids": ["one"]}
        second = snapshot("two", "exec", 2) | {"run_ids": ["two"]}
        check_identities([first, second])
        for field in ("id", "run_ids", "vm"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                check_identities([first, second | {field: first[field]}])

    def test_probe_rejects_stale_binary_identity_and_outside_logs(self):
        child = snapshot("child", "exec", 3)
        expected = probe_output(child, 42, "compiler")
        out = self.trace.home / "out"
        err = self.trace.home / "err"
        err.write_bytes(b"")
        run = dict(run_id="probe", stdout_path=str(out), stderr_path=str(err), stderr_sha256=digest(err))
        out.write_bytes(b"result=42\ntcc=compiler\ninstance=child sequence=3\nchild\n")
        verify_logs(self.trace.home, run | {"stdout_sha256": digest(out)}, expected, "ok")
        for wrong in (expected.replace(b"42", b"41"), expected.replace(b"child", b"other"),
                      expected.replace(b"compiler", b"another"), expected.rstrip()):
            out.write_bytes(wrong)
            with self.assertRaises(ValueError):
                verify_logs(self.trace.home, run | {"stdout_sha256": digest(out)}, expected, "bad")
        out.unlink()
        out.symlink_to(self.root / "ok.stdout")
        with self.assertRaisesRegex(ValueError, "host log"):
            verify_logs(self.trace.home, run | {"stdout_sha256": digest(out)}, expected, "escape")

    def test_concurrent_clients_do_not_prove_overlapping_siblings(self):
        result = dict(concurrency=2, case="prepared", peak_build_clients=peak_overlap([(0, 7), (1, 8)]),
                      peak_build_exchanges=peak_overlap([(1, 4), (4, 6)]))
        with self.assertRaisesRegex(ValueError, "exchanges"):
            check_overlap(result)
        check_overlap(result | {"peak_build_exchanges": peak_overlap([(1, 4), (3, 6)])})

    def test_collection_must_match_preview(self):
        preview = {"dry_run": True, "candidates": ["id", "input"], "collected": []}
        with patch.object(self.trace, "call", side_effect=[preview, {"dry_run": False, "collected": ["id"]}]), \
                self.assertRaisesRegex(ValueError, "preview"):
            self.trace.cleanup([], [{"name": "parent", "id": "id"}])

    def test_kvm_rejects_unexpected_gc_inputs_before_collecting(self):
        self.trace.args.backend = "kvm"
        preview = {"dry_run": True, "candidates": ["id", "other"], "collected": []}
        with patch.object(self.trace, "call", return_value=preview) as call, self.assertRaisesRegex(ValueError, "candidates"):
            self.trace.cleanup([], [{"name": "parent", "id": "id"}])
        call.assert_called_once()

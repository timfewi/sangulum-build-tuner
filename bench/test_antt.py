"""Exercise the directory CLI contract with synthetic objects. Never launch Cargo or an engine."""

import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import antt
import antt_case as case
import measure_antt as driver
from engine import ENGINE_REVISION, ROOTS


def sha(data):
    return hashlib.sha256(data).hexdigest()


def product(key):
    return "libantt_text-abc123.rlib" if key == "library" else key + "-abc123"


def names(name, count):
    suffix = " - compile fail" if name == "docs" else ""
    return [f"test {name}::case_{i}{suffix} ... ok" for i in range(count)]


def synthetic_tests():
    lines = []
    for name, (count, _) in antt.SUITES.items():
        lines += [f"running {count} test" + ("s" if count != 1 else ""), *reversed(names(name, count)),
                  f"test result: ok. {count} passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s"]
    return lines


def receipt(argv, cwd, env, stdout, stderr=""):
    return dict(argv=argv, cwd=str(cwd), env=env, stdout=stdout, stderr=stderr, exit=0, timed_out=False,
                elapsed_ns=100, peak_rss_kib=32, user_s=0.0, system_s=0.0)


class Directory:
    def __init__(self):
        self.objects = {}
        self.garbage = []
        self.calls = []
        self.commands = []
        self.enabled = False
        self.error = None

    def cargo(self, argv, root, env):
        self.commands.append(argv)
        if argv not in (antt.BUILD, antt.TEST):
            return receipt(argv, root, env, antt.expected(self.index))
        testing = argv == antt.TEST
        folder = Path(env["CARGO_BUILD_BUILD_DIR"])
        targets = ["library", *list(antt.SUITES)[:-1]]
        if (root / antt.PROBE).exists():
            targets.append(antt.EXAMPLE)
        messages = [dict(reason="compiler-artifact", target=dict(name=f"dependency{i}", src_path="/vendor/dep/lib.rs"),
                         filenames=[str(folder / f"lib{i}.rlib")],
                         manifest_path="/vendor/dep/Cargo.toml", executable=None, fresh=testing) for i in range(12)]
        stderr = ""
        for key in targets:
            path = folder / product(key)
            kind = "lib" if key in ("library", "antt_text") else "test"
            if key == antt.EXAMPLE:
                kind = "example"
                path = Path(env["CARGO_TARGET_DIR"]) / "debug/examples" / key
                path.parent.mkdir(parents=True, exist_ok=True)
            if not testing:
                path.write_bytes(key.encode() + (root / antt.LEXER).read_bytes())
                path.chmod(0o700)
                if key == antt.EXAMPLE:
                    os.link(path, folder / key)
            elif key in antt.SUITES:
                stderr += f"     Running {key} ({path})\n"
            manifest = root / antt.PACKAGE
            messages.append(dict(reason="compiler-artifact", manifest_path=str(manifest / "Cargo.toml"),
                                 target=dict(name="antt_text" if key == "library" else key, kind=[kind],
                                             src_path=str(manifest / antt.TARGETS[key])),
                                 package_id=f"path+file://{manifest}#0.0.0", filenames=[str(path)],
                                 executable=None if key == "library" else str(path), fresh=testing,
                                 profile=dict(test=key in antt.SUITES, opt_level="1")))
        messages.append(dict(reason="build-finished", success=True))
        lines = list(map(json.dumps, messages))
        if testing:
            lines += synthetic_tests()
            stderr += "   Doc-tests antt_text\n"
        return receipt(argv, root, env, "\n".join(lines) + "\n", stderr)

    def execute(self, obj, argv):
        root = Path(obj["workspace_path"])
        start = time.time_ns()
        stream = io.StringIO()
        with contextlib.chdir(root), patch.dict(os.environ, obj["env"]), contextlib.redirect_stdout(stream):
            with patch.object(antt, "command", self.cargo):
                antt.worker(argv[-1])
        key = f"run-{len(self.calls)}"
        run = dict(argv=argv, run_id=key, result="success", exit_code=0, started_at_ns=start,
                   finished_at_ns=time.time_ns(), duration_ns=time.time_ns() - start,
                   input_id=key if obj["kind"] == "branch" else "",
                   workspace_sha256="b" * 64, output_sha256="a" * 64, changes=[],
                   changes_error="", evidence_error="", launch_failed=False)
        for channel, text in (("stdout", stream.getvalue()), ("stderr", "")):
            path = case.WORK / "state" / (key + channel)
            path.write_text(text)
            run[channel + "_path"] = str(path)
            run[channel + "_sha256"] = sha(text.encode())
        obj["run"] = run
        obj["runs"].append(run)
        obj["run_ids"].append(key)

    def cli(self, argv, cwd, env, timeout):
        _, op, *args = argv
        self.calls.append(op)
        assert "--json" in args and 0 < timeout <= 85
        data = dict(operation=op, schema_version=1, ok=True)
        if op == "limits":
            if "--set" in args:
                self.enabled = True
            if "--clear" in args:
                self.enabled = False
            data.update(enabled=self.enabled, policy=case.POLICY if self.enabled else None,
                        active_slots=0, reserved_cpu=0, reserved_memory_mib=0, reserved_disk_mib=0,
                        observed_bytes=4096, available_width=1 if self.enabled else None)
        elif op == "capabilities":
            data.update(available=True, backend="directory", capabilities=case.CAPS)
        elif op == "list":
            data.update(objects=list(self.objects.values()))
        elif op == "gc":
            ids = self.garbage[:]
            dry = args[0] == "--dry-run"
            if "--expire" in args:
                base = args[args.index("--expire") + 1]
                ids.append(self.objects[base]["id"])
                if not dry:
                    del self.objects[base]
            data.update(candidates=ids, collected=[] if dry else ids, dry_run=dry)
            if not dry:
                self.garbage.clear()
        else:
            name = args[args.index("--name") + 1] if "--name" in args else args[0]
            directory = case.WORK / "state" / name
            if op in ("prepare", "fork"):
                base = op == "prepare"
                if base:
                    assert args[:4] == ["--source", str(antt.SOURCE), "--rev", case.REV]
                    shutil.copytree(antt.SOURCE, directory / "workspace")
                    for key in ROOTS:
                        (directory / key).mkdir()
                else:
                    shutil.copytree(directory.parent / args[0], directory)
                self.objects[name] = dict(name=name, id="id-" + name, workspace_path=str(directory / "workspace"),
                    env={key: str(directory / key) for key in ROOTS}, state="ready", kind="base" if base else "branch",
                    parent_id="" if base else self.objects[args[0]]["id"], copy_mode="import" if base else "reflink",
                    backend="directory", capabilities=case.CAPS, vm=None, work=None, revision=case.REV,
                    archive_sha256=case.ARCHIVE, source_mode="git_archive", source_id="", source_run_id="",
                    replay_status="", replay_of="", runs=[], run_ids=[], run=None)
            obj = self.objects[name]
            if "--" in args:
                self.execute(obj, args[args.index("--") + 1:])
            if op == "drop":
                del self.objects[name]
                shutil.rmtree(directory)
                self.garbage += obj["run_ids"]
                obj["state"] = "dropped"
            data.update(copy.deepcopy(obj), duration_ns=2 * 10**9)
        if self.error:
            self.error(data)
        return receipt(argv, cwd, env, json.dumps(data)) | {"elapsed_ns": 3 * 10**9}


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder).resolve()
        source = self.root / "source"
        (source / antt.LEXER.parent).mkdir(parents=True)
        original = "".join(f'Tok::{key} => "`{glyph}`".into(),\n' for key, _, glyph, _ in antt.EDITS).encode()
        (source / antt.LEXER).write_bytes(original)
        (source / "Cargo.lock").write_bytes(b"lock")
        self.work = self.root / "out/work"
        groups = {k: (n, antt.test_hash(names(k, n))) for k, (n, _) in antt.SUITES.items()}
        all_names = [s for k, (n, _) in groups.items() for s in names(k, n)]
        self.enterContext(patch.multiple(antt, SOURCE=source, LEXER_SHA=sha(original), LOCK_SHA=sha(b"lock"),
            SOURCE_SHA=antt.fingerprint(source), STATE=self.work / "state", SUITES=groups,
            TEST_SHA=antt.test_hash(all_names)))
        self.engine = Directory()
        self.tool = self.root / "tools/engine"
        self.tool.parent.mkdir()
        self.tool.write_bytes(b"synthetic engine")
        self.tool.chmod(0o700)
        self.checksum = sha(self.tool.read_bytes())
        self.input_checks = case.inputs
        inputs = dict(engine_target=ENGINE_REVISION, engine_sha256=self.checksum)
        self.enterContext(patch.multiple(case, WORK=self.work, command=self.engine.cli,
                                        inputs=lambda *_: inputs, ENGINE=self.work.parent / "bin/engine"))
        self.host_launch = driver.launch
        self.enterContext(patch.object(driver, "launch", self.launch))

    def launch(self, args, request):
        ledger = json.loads(json.dumps(request["ledger"]))
        self.engine.index = request["index"]
        metrics = dict(scope=f"scope-{len(self.engine.calls)}", exit=0, cpu_us=5, peak_bytes=7, rss_kib=32, oom=0)
        try:
            case.Case(ledger, request["deadline"]).stage(request["phase"], self.engine.index)
        except ValueError as error:
            self.failure = str(error)
            return 1, metrics | {"exit": 1}, ledger
        return 0, metrics, ledger

    def options(self, mode="fresh", count=1):
        paths = [arg for option in ("--linux", "--vendor", "--rattle")
                 for arg in (option, str(antt.SOURCE))]
        return [*paths, "--bwrap", str(Path(sys.executable).resolve()), "--bin-dir", str(self.tool.parent),
                "--output", str(self.work.parent), "--case", mode, "--builds", str(count), "--seconds", "200"]

    def measure(self, mode="fresh", count=1):
        return driver.run(driver.parse_args([*self.options(mode, count), "--engine-sha256", self.checksum]))

    def test_explicit_engine_digest_before_launch(self):
        for extra in ([], ["--engine-sha256", self.checksum[:-1]], ["--engine-sha256", "z" * 64],
                      ["--engine-sha256", self.checksum + "\n"], ["--engine-sha256", self.checksum, "--cargo", "other"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                driver.parse_args(self.options() + extra)
        with patch.object(driver, "launch") as launch:
            self.tool.write_bytes(b"unexpected build")
            with self.assertRaisesRegex(ValueError, "Engine digest"):
                self.measure()
            self.tool.unlink()
            other = self.root / "other"
            other.write_bytes(b"synthetic engine")
            other.chmod(0o700)
            self.tool.symlink_to(other)
            with self.assertRaises(ValueError):
                self.measure()
            launch.assert_not_called()
        self.assertFalse(self.work.parent.exists())

    def test_only_checked_engine_is_exposed(self):
        (self.tool.parent / "cargo").write_bytes(b"unreviewed sibling")
        self.assertEqual(self.measure()["status"], "complete")
        self.assertEqual(list(case.ENGINE.parent.iterdir()), [case.ENGINE])
        ledger = json.loads((self.work.parent / "ledger.json").read_bytes())["ledger"]
        self.assertEqual(ledger["inputs"]["engine_target"], ENGINE_REVISION)
        self.assertEqual(ledger["inputs"]["engine_sha256"], self.checksum)
        self.assertEqual(sha(case.ENGINE.read_bytes()), self.checksum)

    def test_changed_input_stops_next_scope(self):
        def replace(args, request):
            self.tool.write_bytes(b"other")
            return self.host_launch(args, request)

        with patch.object(driver, "launch", replace), patch.object(driver.subprocess, "run") as run:
            self.assertEqual(self.measure()["status"], "incomplete")
            run.assert_not_called()

    def test_engine_rechecked_between_cli_calls(self):
        def replace(data):
            case.ENGINE.chmod(0o700)
            case.ENGINE.write_bytes(b"other")

        self.engine.error = replace
        self.assertEqual(self.measure()["status"], "incomplete")
        self.assertEqual(self.failure, "Engine digest mismatch")
        self.assertEqual(self.engine.calls, ["capabilities"])

    def test_upstream_version_and_platform_binary_record(self):
        rust = self.root / "rust"
        rust.mkdir()
        for name in case.TOOLCHAIN:
            tool = rust / name
            tool.write_bytes(name.encode())
            tool.chmod(0o700)

        def versions(argv, **kwargs):
            if argv[0] == "git":
                if "archive" in argv:
                    Path(argv[-2]).write_bytes(b"archive")
                    return b""
                if "rev-parse" in argv:
                    return f"/source\nantt/\n{case.REV}\n{case.TREE}\n".encode()
                return b"\0" * 24030 if "ls-tree" in argv else b""
            path = Path(argv[0])
            self.assertEqual(path.parent, rust)
            return f"release: 1.99.0-nightly\ncommit-hash: {commits[path.name]}\n".encode()

        commits = case.TOOLCHAIN.copy()
        deadline = time.monotonic_ns() + 10**9
        with patch.multiple(case, RUST_BIN=rust, ENGINE=self.tool, WORK=self.root, ARCHIVE=sha(b"archive")), \
                patch.object(case.subprocess, "check_output", versions), patch.object(antt, "sources"), \
                patch.object(antt, "fingerprint", return_value=case.VENDOR):
            record = self.input_checks({}, deadline, self.checksum)
            self.assertEqual(record["engine_target"], ENGINE_REVISION)
            self.assertEqual(record["engine_sha256"], self.checksum)
            self.assertEqual(record["tools"], {name: sha(name.encode()) for name in commits})
            commits["cargo"] = "0" * 40
            with self.assertRaisesRegex(ValueError, "Wrong Rust toolchain"):
                self.input_checks({}, deadline, self.checksum)

    def test_prepared_prefix_with_uncached_verification(self):
        report = self.measure("prepared", 8)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["checked"], 8)
        self.assertLess(report["first_checked_ns"], report["elapsed_ns"])
        self.assertEqual(self.engine.calls.count("prepare"), 1)
        self.assertEqual(self.engine.commands[0], antt.BUILD)
        self.assertEqual(self.engine.commands[1::3], [antt.BUILD] * 8)
        self.assertEqual(self.engine.commands[2::3], [antt.TEST] * 8)
        self.assertEqual(len(set(cmd[0] for cmd in self.engine.commands[3::3])), 8)
        self.assertFalse(self.engine.objects or self.engine.garbage or self.engine.enabled)
        self.assertTrue(report["cleanup_verified"])
        self.assertNotIn(str(self.root), json.dumps(report))

    def test_fresh_independent_imports(self):
        report = self.measure("fresh", 2)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(self.engine.calls.count("prepare"), 2)
        self.assertEqual(self.engine.calls.count("drop"), 2)
        self.assertEqual(len(self.engine.commands), 6)

    def test_replay_never_qualifies_or_retires(self):
        def replay(data):
            if data["operation"] == "exec":
                data["replay_of"] = "prior"
        self.engine.error = replay
        report = self.measure()
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("Wrong object", self.failure)
        self.assertIsNone(report["first_checked_ns"])
        self.assertNotIn("drop", self.engine.calls)

    def test_interrupted_receipt_does_not_count_even_with_valid_logs(self):
        def interrupted(data):
            if data["operation"] == "exec" and len(data["runs"]) == 2:
                data["run"].update(result="interrupted", exit_code=None, duration_ns=0, finished_at_ns=0)
        self.engine.error = interrupted
        report = self.measure()
        self.assertEqual(len(self.engine.commands), 3)
        self.assertEqual(report["checked"], 0)
        self.assertNotIn("drop", self.engine.calls)
        self.assertTrue(self.engine.enabled)

    def test_missing_capture_stops_before_tests(self):
        def missing(data):
            if data["operation"] == "exec":
                data["run"]["input_id"] = ""
        self.engine.error = missing
        self.assertEqual(self.measure()["status"], "incomplete")
        self.assertEqual(self.failure, "Missing execution capture")
        self.assertEqual(self.engine.commands, [antt.BUILD])

    def test_bad_log_digest(self):
        def rewrite(data):
            if data["operation"] == "exec":
                Path(data["run"]["stdout_path"]).write_text("{}")
        self.engine.error = rewrite
        self.assertEqual(self.measure()["status"], "incomplete")
        self.assertEqual(self.failure, "Stale or corrupt log")

    def test_stale_observer_bytes(self):
        original = self.engine.cargo

        def stale(argv, *args):
            row = original(argv, *args)
            if len(argv) == 1:
                row["stdout"] = antt.expected(1)
            return row

        self.engine.cargo = stale
        self.assertEqual(self.measure()["checked"], 0)
        self.assertEqual(self.failure, "Stale diagnostic")
        self.assertNotIn("drop", self.engine.calls)

    def test_cargo_cannot_use_an_old_product_or_another_writer(self):
        root = antt.SOURCE
        cache = self.root / "writer"
        (cache / "build").mkdir(parents=True)
        antt.edit(root, 0)
        row = self.engine.cargo(antt.BUILD, root, antt.environment(cache))
        antt.normalize(cache)
        antt.artifacts(row, root, cache, "build")
        other = str(self.root / "other")
        for change in (dict(fresh=True), dict(manifest_path="/other/Cargo.toml"),
                       dict(executable=other, filenames=[other])):
            altered = list(map(json.loads, row["stdout"].splitlines()))
            altered[-2].update(change)
            with self.assertRaises(ValueError):
                antt.artifacts(row | dict(stdout="\n".join(map(json.dumps, altered))), root, cache, "build")
        altered = list(map(json.loads, row["stdout"].splitlines()))
        left, right = altered[13:15]
        for key in ("executable", "filenames"):
            left[key], right[key] = right[key], left[key]
        with self.assertRaisesRegex(ValueError, "Wrong product name"):
            antt.artifacts(row | dict(stdout="\n".join(map(json.dumps, altered))), root, cache, "build")

    def test_substitution_after_worker_before_inspect(self):
        def replace(data):
            if data["operation"] == "exec":
                (case.xdg(data) / "build" / product("two_kernels")).write_bytes(b"replacement")

        self.engine.error = replace
        self.assertEqual(self.measure()["checked"], 0)
        self.assertEqual(self.failure, "Changed worker product")
        self.assertEqual(self.engine.commands, [antt.BUILD])

    def test_replaced_observer_stops_before_verification(self):
        def replace(args, request):
            if request["phase"] == "verify":
                path = request["ledger"]["samples"][0]["products"][antt.EXAMPLE]["path"]
                Path(path).write_bytes(b"other executable")
            return self.launch(args, request)

        with patch.object(driver, "launch", replace):
            self.assertEqual(self.measure()["status"], "incomplete")
        self.assertEqual(self.failure, "Changed build product")
        self.assertEqual(self.engine.commands, [antt.BUILD])

    def test_verification_cannot_replace_the_compiled_harness(self):
        original = self.engine.cargo

        def replace(argv, root, env):
            row = original(argv, root, env)
            if argv == antt.TEST:
                (Path(env["CARGO_BUILD_BUILD_DIR"]) / product("every_list")).write_bytes(b"replacement")
            return row

        self.engine.cargo = replace
        self.assertEqual(self.measure()["checked"], 0)
        self.assertEqual(self.failure, "Tests used different artifacts")
        self.assertNotIn("drop", self.engine.calls)

    def test_missing_seed_alias_closure_blocks_publication(self):
        original = self.engine.cargo

        def linked(argv, *args):
            row = original(argv, *args)
            os.link(Path(row["env"]["CARGO_BUILD_BUILD_DIR"]) / product("library"), self.root / "outside")
            return row

        self.engine.cargo = linked
        self.assertEqual(self.measure("prepared")["status"], "incomplete")
        self.assertEqual(self.failure, "External alias")
        self.assertNotIn("fork", self.engine.calls)

    def test_bad_restore_is_not_rebuilt_silently(self):
        def damage(data):
            if data["operation"] == "fork":
                (case.xdg(data) / "build" / product("library")).unlink()
        self.engine.error = damage
        self.assertEqual(self.measure("prepared")["status"], "incomplete")
        self.assertEqual(self.failure, "Incomplete restore")
        self.assertEqual(self.engine.commands, [antt.BUILD])

    def test_scope_timeout_leaves_no_rate_or_retry(self):
        with patch.object(driver, "launch", side_effect=subprocess.TimeoutExpired("scope", 1)) as launch:
            result = self.measure()
        self.assertEqual(launch.call_count, 1)
        self.assertIsNone(result["verified_builds_per_second"])
        self.assertFalse(result["cleanup_verified"])
        self.assertEqual(result["status"], "incomplete")

    def test_cancelled_verification_keeps_pending_captures(self):
        def cancel(args, request):
            if request["phase"] == "verify":
                raise KeyboardInterrupt
            return self.launch(args, request)

        with patch.object(driver, "launch", cancel):
            report = self.measure()
        self.assertEqual(report["status"], "incomplete")
        self.assertIsNone(report["verified_builds_per_second"])
        self.assertEqual(self.engine.commands, [antt.BUILD])
        self.assertTrue(self.engine.enabled)
        self.assertNotIn("drop", self.engine.calls)

    def test_cli_timeout_rejects_success_json(self):
        def timeout(argv, *args):
            row = self.engine.cli(argv, *args)
            return row | {"timed_out": argv[1] == "exec"}

        with patch.object(case, "command", timeout):
            report = self.measure()
        self.assertEqual(report["checked"], 0)
        self.assertEqual(self.engine.commands, [antt.BUILD])
        self.assertNotIn("drop", self.engine.calls)
        self.assertTrue(self.engine.enabled)

    def test_deadline_is_clipped_to_remaining_case_time(self):
        offset = 0
        budgets = []
        clock = SimpleNamespace(monotonic_ns=lambda: time.monotonic_ns() + offset,
                                process_time_ns=time.process_time_ns, time_ns=time.time_ns)

        def delayed(args, request):
            nonlocal offset
            budgets.append(round((request["deadline"] - clock.monotonic_ns()) / 1e9))
            result = self.launch(args, request)
            offset += 70 * 10**9
            return result

        with patch.object(case, "time", clock), patch.object(driver, "time", clock), patch.object(driver, "launch", delayed):
            report = self.measure()
        self.assertEqual(budgets, [85, 85, 60])
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(self.engine.commands, [antt.BUILD])

    def test_silent_stage_reuse_cannot_advance(self):
        def unchanged(args, request):
            metrics = dict(scope="unique", exit=0, cpu_us=7, peak_bytes=7, rss_kib=32, oom=0)
            return 0, metrics, request["ledger"] | dict(index=0, phase="setup")

        with patch.object(driver, "launch", side_effect=unchanged) as launch:
            report = self.measure()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(report["status"], "incomplete")

    def test_reject_invalid_ledger_before_publishing_its_values(self):
        def invalid(args, request):
            code, metrics, update = self.launch(args, request)
            update["totals"]["stdout"] = "private data"
            return code, metrics, update

        with patch.object(driver, "launch", invalid):
            report = self.measure()
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["totals"], {})
        self.assertNotIn("private data", json.dumps(report))
        self.assertNotIn("prepare", self.engine.calls)

    def test_verify_ledger_binds_previous_build_and_input_identity(self):
        def invalid(args, request):
            code, metrics, update = self.launch(args, request)
            if request["phase"] != "verify":
                return code, metrics, update
            edits = [
                (["engine_sha256"], "0" * 64), (["inputs", "engine_target"], "wrong"),
                (["checked"], True), (["disk"], 0), (["disk"], 12289 << 20), (["first_checked_ns"], 1),
                (["used", "ids"], []), (["objects", "edit-0", "runs"], []),
                (["samples", 0, "observer_sha256"], "1" * 64),
                (["samples", 0, "products", "library", "sha256"], "2" * 64),
            ]
            for keys, value in edits:
                changed = copy.deepcopy(update)
                item = changed
                for key in keys[:-1]:
                    item = item[key]
                item[keys[-1]] = value
                with self.subTest(keys=keys), self.assertRaises(ValueError):
                    driver.check_stage(request["ledger"], changed, "verify", 0, update["start"] + 1)
            return code, metrics, changed

        with patch.object(driver, "launch", invalid):
            result = self.measure()
        self.assertEqual(result["status"], "incomplete")
        self.assertIsNone(result["first_checked_ns"])
        self.assertFalse(result["cleanup_verified"])
        self.assertIsNone(result["verified_builds_per_second"])

    def test_malformed_scope_counters_cannot_corrupt_finalization(self):
        def invalid(args, request):
            code, metrics, update = self.launch(args, request)
            return code, metrics | {"cpu_us": None}, update

        with patch.object(driver, "launch", invalid):
            self.assertEqual(self.measure()["status"], "incomplete")
        self.assertNotIn("prepare", self.engine.calls)

    def test_duplicate_keys_in_scope_reply_are_rejected(self):
        reply = SimpleNamespace(returncode=0, stdout=b'{"metrics":null,"metrics":{},"ledger":{}}')
        with patch.object(driver, "launch", self.host_launch), patch.object(driver.subprocess, "run", return_value=reply):
            self.assertEqual(self.measure()["status"], "incomplete")
        ledger = json.loads((self.work.parent / "ledger.json").read_bytes())["ledger"]
        self.assertIn("Duplicate", ledger["failure"]["detail"])

    def test_cleanup_mismatch_keeps_policy_and_stops_next_edit(self):
        def wrong_set(data):
            if data["operation"] == "gc":
                data["candidates"].append("foreign")
        self.engine.error = wrong_set
        report = self.measure("prepared", 4)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["checked"], 1)
        self.assertIsNone(report["verified_builds_per_second"])
        self.assertEqual(self.engine.calls.count("gc"), 1)
        self.assertTrue(self.engine.enabled)

    def test_suite_identity_count_and_order(self):
        rows = synthetic_tests()
        antt.verify_tests(rows)
        for index, replacement in ((0, "running 161 tests"), (3, rows[2]), (7, "test other ... ok"),
                                   (163, rows[163].replace("0 ignored", "1 ignored")), (-1, "")):
            changed = rows.copy()
            changed[index] = replacement
            with self.assertRaises(ValueError):
                antt.verify_tests(changed)
        with self.assertRaises(ValueError):
            antt.verify_tests(rows + ["test extra ... ok"])

    def test_alias_closure_before_mutation(self):
        a, b = self.root / "build", self.root / "target"
        a.mkdir()
        b.mkdir()
        (a / "one").write_bytes(b"payload")
        (a / "one").chmod(0o751)
        timestamp = 1234567890123456789
        os.utime(a / "one", ns=(timestamp, timestamp))
        for path in (a / "two", b / "three", self.root / "outside"):
            os.link(a / "one", path)
        with self.assertRaises(ValueError):
            antt.normalize(self.root)
        (self.root / "outside").unlink()
        (a / "escape").symlink_to(self.root)
        with self.assertRaises(ValueError):
            antt.normalize(self.root)
        (a / "escape").unlink()
        os.mkfifo(b / "pipe")
        with self.assertRaises(ValueError):
            antt.normalize(self.root)
        (b / "pipe").unlink()
        self.assertEqual((a / "one").stat().st_nlink, 3)
        self.assertEqual(antt.normalize(self.root)["copied_bytes"], 14)
        for path in (a / "one", a / "two", b / "three"):
            info = path.stat()
            self.assertEqual((info.st_nlink, info.st_mode & 0o7777, info.st_mtime_ns), (1, 0o751, timestamp))
            self.assertEqual(path.read_bytes(), b"payload")

    def test_alias_copy_checks_mode_nanoseconds_and_digest_before_replace(self):
        a, b = self.root / "build", self.root / "target"
        a.mkdir()
        b.mkdir()
        path = a / "one"
        path.write_bytes(b"payload")
        path.chmod(0o750)
        os.link(path, b / "two")
        copy_file = shutil.copy2

        def corrupted(src, dest, **kwargs):
            copy_file(src, dest, **kwargs)
            info = dest.stat()
            if field == "mode":
                dest.chmod(0o700)
            elif field == "mtime":
                os.utime(dest, ns=(info.st_atime_ns, info.st_mtime_ns + 1))
            else:
                dest.write_bytes(b"changed")
                os.utime(dest, ns=(info.st_atime_ns, info.st_mtime_ns))

        for field in ("mode", "mtime", "digest"):
            with self.subTest(field=field), patch.object(antt.shutil, "copy2", corrupted):
                with self.assertRaisesRegex(ValueError, "Alias copy changed"):
                    antt.normalize(self.root)
                self.assertEqual(path.stat().st_nlink, 2)
                self.assertEqual(list(b.iterdir()), [b / "two"])

    def test_expired_deadline_and_bad_limits(self):
        with self.assertRaises(TimeoutError):
            case.remaining(time.monotonic_ns() - 1)
        idle = dict(enabled=True, policy=case.POLICY, active_slots=0, reserved_cpu=0, reserved_memory_mib=0,
                    reserved_disk_mib=0, observed_bytes=4096, available_width=1)
        for bad in (dict(active_slots=1), dict(observed_bytes=0), dict(observed_bytes=11000 << 20),
                    dict(available_width=True), dict(policy=case.POLICY | {"cpu": 8})):
            with self.assertRaises(ValueError):
                case.idle(idle | bad, True)


if __name__ == "__main__":
    unittest.main()

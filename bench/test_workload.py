import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path

from baseline import engine_path
from workload import MAIN, WORKLOADS


class WorkloadTests(unittest.TestCase):
    def test_edit_is_confined_to_one_snapshot_file_and_cannot_repeat(self):
        for name, workload in WORKLOADS.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "input"
                original = workload.snapshot(source)
                workload.edit(source)
                edited = workload.hashes(source)
                self.assertEqual([key for key in original if original[key] != edited[key]], [MAIN])
                with self.assertRaises(ValueError):
                    workload.edit(source)
                self.assertEqual(workload.hashes(source), edited)

    def test_stale_binary_and_extra_output_fail_the_probe(self):
        for name, workload in WORKLOADS.items():
            with self.subTest(name=name):
                workload.verify_output(workload.edited, "", True)
                with self.assertRaises(ValueError):
                    workload.verify_output(workload.original, "", True)
                with self.assertRaises(ValueError):
                    workload.verify_output(workload.edited, "warning", True)

    def test_green_but_cached_or_substituted_tests_are_not_evidence(self):
        fixture = WORKLOADS["fixture"]
        result = {
            "ok": True, "release": True, "exit_code": 0,
            "picked": 1, "executed": 1, "passed": 1,
            "failed": 0, "skipped": 0, "refused": 0, "cached": 0, "omitted": 0,
            "choices": [{"name": fixture.tests[0]}],
        }
        fixture.verify_tests(json.dumps(result))
        for change in ({"cached": 1}, {"choices": [{"name": "other"}]}, {"release": False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture.verify_tests(json.dumps(result | change))

    def test_engine_never_resolves_by_command_name(self):
        with self.assertRaises(argparse.ArgumentTypeError):
            engine_path("sangulum")
        self.assertEqual(engine_path(sys.executable), str(Path(sys.executable).resolve()))

import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from advisor import Advisor, MAX_CALLS, MAX_CATALOG, MAX_REPLY, discover, parse_action, price_cap
from check_replay import verdict
from evidence import Evidence, write_once
from report import public_result, publish
from tune import main, run_experiment, search_and_confirm
from workload import digest


URL = "http://sprite.internal/v1/gateway/openrouter/conn_example"
PRIVATE = "/private/connector/secret"
MODEL = "provider/model"
ENTRY = {"id": MODEL, "pricing": {"prompt": "0", "completion": "0", "request": "0"},
         "supported_parameters": ["response_format", "max_tokens", "tools"]}


def discovery(**changes):
    connector = {"gateway_base_url": URL, "provider": "openrouter", **changes}
    return json.dumps({"match": "connected", "connector": connector}).encode()


def catalog(*entries):
    return json.dumps({"data": entries}).encode()


def reply(action):
    message = {"role": "assistant", "content": json.dumps({"action": action})}
    return {"model": MODEL, "choices": [{"finish_reason": "stop", "message": message}]}


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "mode": "sprite", "actions": [], "samples": [], "model_calls": 0, "model_limit": MAX_CALLS,
            "model_usage": [],
            "trial_limit": 10, "model_ns": 0, "discovery_ns": 0, "elapsed_s": 1.5, "seconds": 80,
            "status": "incomplete", "error": PRIVATE,
        }
        self.advisor = Advisor(MODEL, self.report, time.monotonic() + 80)
        self.timings = {None: (100, 20), 2: (90, 20), 4: (120, 20)}
        self.discovery = self.enterContext(patch("advisor.subprocess.run"))
        self.discovery.return_value.stdout = discovery()
        self.http = self.enterContext(patch("advisor.http.client.HTTPConnection"))
        self.catalog = Mock(status=200)
        self.catalog.read.return_value = catalog(ENTRY)
        self.response = Mock(status=200)
        client = self.http.return_value
        client.getresponse.side_effect = lambda: self.catalog if client.request.call_args.args[0] == "GET" else self.response

    def trial(self, phase, jobs):
        build, test = self.timings[jobs]
        sample = {"jobs": jobs, "verified": True, "phase": phase, "build_id": PRIVATE,
                  "build_ns": build, "test_ns": test}
        self.report["samples"].append(sample)
        return sample

    def guide(self, *actions):
        self.response.read.side_effect = [json.dumps(reply(a)).encode() for a in actions]
        self.report.update(search_and_confirm(self.trial, self.advisor))

    def test_default_search_never_discovers_or_calls_a_connector(self):
        search_and_confirm(self.trial)
        self.discovery.assert_not_called()
        self.http.assert_not_called()

    def test_default_and_reversed_advisor_search_prefer_the_passing_cycle(self):
        self.timings = {None: (1000, 200), 2: (700, 900), 4: (850, 200)}
        offline = search_and_confirm(self.trial)
        self.assertEqual(offline["recommended_jobs"], 4)
        self.assertEqual([s["jobs"] for s in self.report["samples"]], [None, 2, None, 4, 4, None, None, 4, 4, None])
        self.report["samples"].clear()
        self.guide("try_4", "try_2", "confirm")
        self.assertEqual(self.report["recommended_jobs"], 4)
        self.assertEqual([s["jobs"] for s in self.report["samples"]], [None, 4, None, 2, 4, None, None, 4, 4, None])

    def test_equal_eligible_ratios_keep_the_first_advisor_choice(self):
        self.timings = {None: (100, 20), 2: (95, 20), 4: (95, 25)}
        self.guide("try_4", "try_2", "confirm")
        self.assertEqual(self.report["recommended_jobs"], 4)

    def test_feedback_uses_only_the_discovered_gateway_and_verified_measurements(self):
        self.discovery.return_value.stdout = discovery(gateway_base_url=URL + "/", usage_snippet={"hint": PRIVATE})
        others = [ENTRY | {"id": f"provider/other-{i}", "description": "x" * 2048} for i in range(465)]
        self.catalog.read.return_value = catalog(*others, ENTRY)
        self.guide("try_4", "try_2", "confirm")
        self.discovery.assert_called_once()
        self.assertEqual(self.discovery.call_args.args[0], ["sprite-env", "connectors", "find", "openrouter"])
        self.assertEqual(self.report["recommended_jobs"], 2)
        self.assertEqual([s["jobs"] for s in self.report["samples"]], [None, 4, None, 2, 2, None, None, 2, 2, None])
        self.assertEqual(self.report["actions"], ["try_4", "try_2", "confirm"])
        requests = self.http.return_value.request.call_args_list
        self.assertEqual(len(requests), 4)
        self.assertEqual(requests[0].args, ("GET", "/v1/gateway/openrouter/conn_example/v1/models"))
        self.catalog.read.assert_called_once_with(MAX_CATALOG + 1)
        for connection in self.http.call_args_list:
            self.assertEqual(connection.args, ("sprite.internal",))
        for i, request in enumerate(requests[1:]):
            method, path, body, headers = request.args
            self.assertEqual((method, path), ("POST", "/v1/gateway/openrouter/conn_example/v1/chat/completions"))
            self.assertEqual(headers, {"Content-Type": "application/json"})
            self.assertNotIn(PRIVATE.encode(), body)
            payload = json.loads(body)
            self.assertEqual(payload["model"], MODEL)
            self.assertEqual(payload["max_tokens"], 64)
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertNotIn("tools", payload)
            self.assertNotIn("models", payload)
            self.assertEqual(payload["provider"], {
                "max_price": {"prompt": 0, "completion": 0, "request": 0},
                "require_parameters": True, "allow_fallbacks": False,
            })
            state = json.loads(payload["messages"][1]["content"])
            count = [1, 2, 4][i]
            self.assertEqual(state["trials_left"], 10 - count)
            self.assertEqual(state["calls_left"], 3 - i)
            self.assertEqual(state["measurements"], [
                {key: s[key] for key in ("jobs", "build_ns", "test_ns")}
                for s in self.report["samples"][:count]
            ])
        with self.assertRaisesRegex(ValueError, "call budget"):
            self.advisor.choose(["stop"], [], 0)
        self.assertEqual(self.http.call_count, 4)

    def test_exact_capable_free_model_required_before_first_post(self):
        for entries in ([], [ENTRY, ENTRY], [ENTRY | {"id": MODEL + ":free"}],
                        [ENTRY | {"supported_parameters": ["max_tokens"]}],
                        [ENTRY | {"supported_parameters": ["response_format"]}],
                        [ENTRY | {"supported_parameters": "max_tokens,response_format"}],
                        [ENTRY | {"top_provider": {"max_completion_tokens": 63}}],
                        [ENTRY | {"pricing": {}}]):
            self.catalog.read.return_value = catalog(*entries)
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                self.guide("stop")
        for key in ("prompt", "completion", "request", "internal_reasoning", "input_cache_write"):
            for value in ("0.00000000001", "-1", "NaN", "Infinity", "", True, 0):
                self.catalog.read.return_value = catalog(ENTRY | {"pricing": ENTRY["pricing"] | {key: value}})
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_calls"], 0)
        self.assertTrue(all(call.args[0] == "GET" for call in self.http.return_value.request.call_args_list))

    def test_paid_caps_are_exact_per_token_and_sent_per_million(self):
        self.advisor = Advisor(MODEL, self.report, time.monotonic() + 80,
                               prompt_cap=price_cap("0.0000012"), completion_cap=price_cap("4e-6"))
        rates = {"prompt": "1.2e-6", "completion": "0.000004"}
        for key in rates:
            higher = {"prompt": "0.0000012000000000000001", "completion": "0.0000040000000000000001"}
            self.catalog.read.return_value = catalog(ENTRY | {"pricing": rates | {key: higher[key]}})
            with self.assertRaisesRegex(ValueError, "price cap"):
                self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_calls"], 0)
        self.catalog.read.return_value = catalog(ENTRY | {"pricing": rates})
        self.guide("stop")
        payload = json.loads(self.http.return_value.request.call_args.args[2])
        self.assertEqual(payload["provider"]["max_price"], {"prompt": 1.2, "completion": 4, "request": 0})

    def test_invalid_cli_caps_do_not_start_work(self):
        prompt = "--max-prompt-usd-per-token"
        completion = "--max-completion-usd-per-token"
        model = ["--sprite-model", MODEL]
        for options in ([prompt, "0", completion, "0"], [*model, prompt, "1"],
                        ["--offline", *model], [*model, prompt, "Infinity", completion, "1"],
                        [*model, prompt, "-1", completion, "0"], [*model, prompt, "1e999", completion, "0"]):
            with patch.object(sys, "argv", ["tune", "--engine", sys.executable, *options]), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                main()
            self.assertEqual(caught.exception.code, 2)
        self.discovery.assert_not_called()
        self.http.assert_not_called()

    def test_malformed_content_retains_only_reported_numeric_usage(self):
        self.advisor = Advisor(MODEL, self.report, time.monotonic() + 80,
                               prompt_cap=price_cap("1e-6"), completion_cap=price_cap("2e-6"))
        invalid = reply("stop")
        invalid["choices"][0]["message"]["content"] = PRIVATE
        usage = {"prompt_tokens": 25, "completion_tokens": 5, "cost": 0.000035}
        invalid.update(id=PRIVATE, usage=usage | {"debug": PRIVATE})
        self.response.read.return_value = json.dumps(invalid).encode()
        with self.assertRaisesRegex(ValueError, "Invalid connector JSON"):
            self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_usage"], [usage])
        self.assertEqual(self.report["actions"], [])
        self.assertEqual(self.report["model_calls"], 1)
        self.assertNotIn(PRIVATE, json.dumps(public_result(self.report)))

    def test_wrong_or_missing_response_model_is_metered_before_rejection(self):
        usage = {"prompt_tokens": 25, "completion_tokens": 5, "cost": 0.000035}
        self.advisor = Advisor(MODEL, self.report, time.monotonic() + 80,
                               prompt_cap=price_cap("1e-6"), completion_cap=price_cap("2e-6"))
        for count, model in enumerate((PRIVATE, MODEL + ":free", None), 1):
            data = reply("try_4") | {"usage": usage}
            if model is None:
                del data["model"]
            else:
                data["model"] = model
            self.response.read.return_value = json.dumps(data).encode()
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "response model"):
                search_and_confirm(self.trial, self.advisor)
            self.assertEqual(self.report["model_calls"], count)
            self.assertEqual(self.report["model_usage"], [usage] * count)
            self.assertGreater(self.report["model_ns"], 0)
            self.assertEqual(self.report["actions"], [])
            self.assertEqual(len(self.report["samples"]), count)
            self.assertNotIn(PRIVATE, json.dumps(public_result(self.report)))

    def test_missing_and_invalid_usage_never_looks_like_zero(self):
        for data in ({}, {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0},
                     {"prompt_tokens": True, "completion_tokens": -1, "cost": PRIVATE}):
            self.response.read.return_value = json.dumps(reply("stop") | {"usage": data}).encode()
            self.advisor.choose(["stop"], [], 1)
        missing = {"prompt_tokens": None, "completion_tokens": None, "cost": None}
        self.assertEqual(self.report["model_usage"], [
            missing, {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0}, missing,
        ])
        with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
            publish(Path(root), self.report)
            page = (Path(root) / "public/index.html").read_text()
            self.assertIn("Not reported", page)
            self.assertIn("<td>0</td><td>0</td><td>0</td>", page)
            self.assertNotIn(PRIVATE, page)

    def test_usage_overruns_stop_before_any_further_trials_or_calls(self):
        for data in ({"completion_tokens": 65}, {"cost": 0.000001}):
            self.response.read.return_value = json.dumps(reply("try_4") | {"usage": data}).encode()
            with self.assertRaisesRegex(ValueError, "Reported"):
                self.advisor.choose(["try_4"], [], 9)
        self.advisor = Advisor(MODEL, self.report, time.monotonic() + 80,
                               prompt_cap=price_cap("1e-6"), completion_cap=price_cap("2e-6"))
        usage = {"prompt_tokens": 10, "completion_tokens": 4, "cost": 0.000019}
        self.response.read.return_value = json.dumps(reply("try_4") | {"usage": usage}).encode()
        with self.assertRaisesRegex(ValueError, "Reported charge"):
            search_and_confirm(self.trial, self.advisor)
        self.assertEqual(self.report["model_usage"][-1], usage)
        self.assertEqual(self.report["actions"], [])
        self.assertEqual(len(self.report["samples"]), 1)

    def test_catalog_failure_and_elapsed_deadline_prevent_charges(self):
        self.catalog.status = 403
        with self.assertRaisesRegex(RuntimeError, "403"):
            self.advisor.choose(["stop"], [], 1)
        self.catalog.status = 200
        with patch("advisor.time.monotonic", side_effect=[1, 2, 4]):
            self.advisor.deadline = 3
            with self.assertRaisesRegex(ValueError, "Elapsed budget"):
                self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_calls"], 0)
        self.response.read.assert_not_called()

    def test_early_confirmation_still_needs_three_pairs_and_cannot_force_a_gain(self):
        self.guide("try_4", "confirm")
        self.assertEqual(len(self.report["samples"]), 8)
        self.assertIsNone(self.report["recommended_jobs"])
        self.assertEqual(self.report["status"], "inconclusive")

    def test_stop_and_repeated_choices_cannot_schedule_extra_work(self):
        self.guide("stop")
        self.assertEqual(len(self.report["samples"]), 1)
        self.assertIsNone(self.report["recommended_jobs"])
        with self.assertRaisesRegex(ValueError, "Disallowed"):
            self.guide("try_2", "try_2")
        self.assertEqual(len(self.report["samples"]), 3)

    def test_rejects_non_actions_and_incomplete_messages(self):
        sample = reply("stop")
        message = sample["choices"][0]["message"]
        for content in ('{"action":"stop","command":"anything"}', '{"action":"try_8"}',
                        '{"action":"stop","action":"stop"}', '{"action":"confirm"}',
                        '["stop"]', 'not json', '{"action":null}'):
            with self.subTest(content=content), self.assertRaises(ValueError):
                message["content"] = content
                parse_action(sample, ["stop"])
        for change in ({"tool_calls": [{}]}, {"function_call": {}}, {"role": "user"}, {"refusal": "no"}):
            sample = reply("stop")
            sample["choices"][0]["message"].update(change)
            with self.assertRaises(ValueError):
                parse_action(sample, ["stop"])
        sample = reply("stop")
        sample["choices"][0]["finish_reason"] = "length"
        with self.assertRaises(ValueError):
            parse_action(sample, ["stop"])

    def test_discovery_fails_closed_before_any_post(self):
        for value in (b"{}", b"bad", b"[]" * MAX_REPLY, discovery(provider="other"),
                      discovery(gateway_base_url=URL + "/../other"), discovery(gateway_base_url=URL + "?key=x"),
                      discovery(gateway_base_url=URL.replace("sprite.internal", "outside.invalid")),
                      *(json.dumps({"match": match}).encode() for match in ("none", "restricted", "available"))):
            self.discovery.return_value.stdout = value
            with self.assertRaises((RuntimeError, ValueError)):
                self.advisor.choose(["stop"], [], 1)
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("sprite-env", 5)):
            self.discovery.side_effect = failure
            with self.assertRaises(RuntimeError):
                discover(5)
        self.http.assert_not_called()
        self.assertEqual(self.report["model_calls"], 0)

    def test_no_retry_or_fallback_on_redirect_denial_or_timeout(self):
        self.response.read.return_value = json.dumps({"error": PRIVATE, "usage": {"cost": 0}}).encode()
        for status in (302, 403):
            self.response.status = status
            with self.assertRaisesRegex(RuntimeError, str(status)):
                self.advisor.choose(["stop"], [], 1)
        self.response.status = 200
        self.response.read.side_effect = TimeoutError(PRIVATE)
        with self.assertRaisesRegex(RuntimeError, "timed out") as caught:
            self.advisor.choose(["stop"], [], 1)
        self.assertNotIn(PRIVATE, str(caught.exception))
        self.assertEqual(self.report["model_calls"], 3)
        self.assertEqual(self.http.call_count, 4)
        self.assertEqual(self.report["actions"], [])
        self.assertEqual([u["cost"] for u in self.report["model_usage"]], [0, 0, None])

    def test_gateway_size_and_deadline_limits(self):
        self.response.read.return_value = b" " * MAX_REPLY + b"{}"
        self.catalog.read.return_value = b" " * MAX_CATALOG + b"{}"
        with self.assertRaisesRegex(ValueError, "Oversized"):
            self.advisor.choose(["stop"], [], 1)
        self.catalog.read.return_value = catalog(ENTRY)
        with self.assertRaisesRegex(ValueError, "Oversized"):
            self.advisor.choose(["stop"], [], 1)
        self.response.read.assert_called_once_with(MAX_REPLY + 1)
        self.advisor.deadline = 0
        with self.assertRaisesRegex(ValueError, "Elapsed budget"):
            self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_calls"], 1)
        self.assertEqual(self.http.call_count, 3)

    def test_trial_budget_blocks_partial_confirmation(self):
        with patch("tune.MAX_TRIALS", 9), self.assertRaisesRegex(ValueError, "Trial budget"):
            search_and_confirm(self.trial)
        self.assertEqual(len(self.report["samples"]), 9)

    def test_public_directory_contains_only_a_read_only_allowlisted_page(self):
        self.guide("try_4", "try_2", "confirm")
        for status in ("confirmed", "incomplete"):
            with tempfile.TemporaryDirectory() as root, contextlib.redirect_stdout(io.StringIO()):
                directory = Path(root) / "public"
                publish(Path(root), self.report | {"status": status})
                self.assertEqual(list(directory.iterdir()), [directory / "index.html"])
                path = directory / "index.html"
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
                page = path.read_text()
                for unwanted in (PRIVATE, "<script", "<form", URL, root, MODEL, "try_2"):
                    self.assertNotIn(unwanted, page)
                self.assertEqual("BLOOD_JOBS=2" in page, status == "confirmed")
                self.assertEqual("No recommendation" in page, status == "incomplete")
                self.assertIn("missed target", page)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.umask, os.umask(0o077))
        self.enterContext(patch("tune.inputs", return_value=dict(
            revision="head", files_sha256={}, edited_sha256="edit", runner_sha256={})))
        engine = self.enterContext(patch("tune.Engine")).return_value
        engine.sha256 = digest(Path(sys.executable))
        self.enterContext(patch("tune.Experiment.prepare"))

        def trial(experiment, phase, jobs):
            sample = dict(phase=phase, jobs=jobs, verified=True, build_ns=90 if jobs == 2 else 100, test_ns=10)
            experiment.report["samples"].append(sample)
            experiment.checkpoint()
            return sample

        self.enterContext(patch("tune.Experiment.trial", trial))

    def invoke(self, output=None):
        output = io.StringIO() if output is None else output
        argv = ["tune", "--offline", "--json", "--engine", sys.executable, "--output", str(self.root)]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            code = main()
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        return code, json.loads(output.getvalue())

    def test_move_after_html_publication_preserves_all_replacements(self):
        page = Evidence.page

        def move(evidence, text):
            page(evidence, text)
            if "BLOOD_JOBS=2" in text:
                self.original = evidence.path.rename(self.root / "moved")
                self.target = self.root / "owner"
                (self.target / "public").mkdir(parents=True)
                for name in ("experiment.json", "experiment.pending", "public/index.html"):
                    (self.target / name).write_text(PRIVATE)
                evidence.path.symlink_to(self.target, target_is_directory=True)

        with patch.object(Evidence, "page", move):
            code, result = self.invoke()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertNotIn("recommended_jobs", result)
        for name in ("experiment.json", "experiment.pending", "public/index.html"):
            self.assertEqual((self.target / name).read_text(), PRIVATE)
        self.assertIn("No recommendation", (self.original / "public/index.html").read_text())
        self.assertEqual(json.loads((self.original / "experiment.json").read_text())["status"], "incomplete")

    def test_replaced_ledger_is_not_overwritten_on_interruption(self):
        save = Evidence.save

        def replace(evidence, name, data):
            save(evidence, name, data)
            if name == "experiment.json" and data["status"] == "confirmed":
                ledger = evidence.path / name
                ledger.rename(evidence.path / "original")
                ledger.write_text(PRIVATE)
                signal.raise_signal(signal.SIGINT)

        with patch.object(Evidence, "save", replace):
            code, result = self.invoke()
        run, = self.root.iterdir()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual((run / "experiment.json").read_text(), PRIVATE)
        self.assertEqual(json.loads((run / "original").read_text())["status"], "incomplete")
        self.assertFalse((run / "public/index.html").exists())

    def test_failed_flush_withdraws_both_tune_reports_without_reprinting(self):
        class Output(io.StringIO):
            def flush(self):
                raise BrokenPipeError()

        code, attempted = self.invoke(Output())
        self.assertEqual((code, attempted["status"]), (1, "confirmed"))
        run, = self.root.iterdir()
        self.assertEqual(json.loads((run / "experiment.json").read_text())["status"], "incomplete")
        self.assertIn("No recommendation", (run / "public/index.html").read_text())

    def test_expired_delivery_clock_withdraws_tune_success_even_without_an_alarm(self):
        class Output(io.StringIO):
            def flush(self):
                clock.monotonic.return_value = 12

        with patch("evidence.time") as clock:
            clock.monotonic.return_value = 10
            code, attempted = self.invoke(Output())
        self.assertEqual((code, attempted["status"]), (1, "confirmed"))
        run, = self.root.iterdir()
        self.assertEqual(json.loads((run / "experiment.json").read_text())["status"], "incomplete")
        self.assertIn("No recommendation", (run / "public/index.html").read_text())

    def test_short_cli_write_leaves_no_buffered_verdict_to_retry(self):
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output, \
                patch.object(sys, "__stdout__", output), patch("os.write", return_value=2) as write:
            with self.assertRaisesRegex(ValueError, "Short terminal write"):
                write_once(output, "confirmed\n")
            write.assert_called_once_with(output.fileno(), b"confirmed\n")
            output.flush()
            self.assertEqual(output.tell(), 0)

    def failed_replay_output(self, output):
        argv = ["check-replay", "--engine", sys.executable, "--output", str(self.root)]
        evaluate = Mock(return_value=dict(status="passed", failed_run="example"))
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(io.StringIO()):
            result = run_experiment("replay", "Replay", evaluate, verdict=verdict)
        self.assertIsNone(result)
        run, = self.root.iterdir()
        self.assertEqual(json.loads((run / "experiment.json").read_text())["status"], "incomplete")
        self.assertFalse((run / "public").exists())
        return output.getvalue()

    def test_replay_handoff_write_failure_withdraws_passed_status(self):
        class Output(io.StringIO):
            def write(self, text):
                length = super().write(text)
                if text.startswith("Passed:"):
                    raise BrokenPipeError()
                return length

        self.assertEqual(self.failed_replay_output(Output()).count("Passed:"), 1)

    def test_replay_retention_output_timeout_prevents_passed_verdict(self):
        test = self

        class Output(io.StringIO):
            def write(self, text):
                length = super().write(text)
                if text.startswith("Retained evidence:"):
                    test.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 0)
                    signal.raise_signal(signal.SIGALRM)
                return length

        text = self.failed_replay_output(Output())
        self.assertIn("Retained evidence:", text)
        self.assertNotIn("Passed:", text)

    def test_operation_ledger_replacement_stops_append(self):
        with Evidence() as evidence:
            run = evidence.create(self.root)
            evidence.operation(b"first\n")
            ledger = run / "operations.jsonl"
            original = ledger.rename(run / "original")
            ledger.write_text(PRIVATE)
            with self.assertRaises(ValueError):
                evidence.operation(b"second\n")
            self.assertEqual(ledger.read_text(), PRIVATE)
            self.assertEqual(original.read_bytes(), b"first\n")

    def test_preexisting_public_symlink_is_never_followed(self):
        owner = self.root / "owner"
        owner.mkdir()
        (self.root / "public").symlink_to(owner, target_is_directory=True)
        with self.assertRaises(FileExistsError):
            publish(self.root, dict(status="incomplete", samples=[], mode="offline", trial_limit=10,
                                    elapsed_s=0, seconds=1, model_calls=0, model_limit=0, model_usage=[],
                                    model_ns=0, discovery_ns=0))
        self.assertEqual(list(owner.iterdir()), [])

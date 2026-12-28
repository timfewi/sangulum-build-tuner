import contextlib
import io
import json
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from advisor import Advisor, MAX_CALLS, MAX_CATALOG, MAX_REPLY, discover, parse_action, price_cap
from report import public_result, publish
from tune import main, search_and_confirm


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
    return {"choices": [{"finish_reason": "stop", "message": message}]}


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
        invalid.update(id=PRIVATE, model=PRIVATE, usage=usage | {"debug": PRIVATE})
        self.response.read.return_value = json.dumps(invalid).encode()
        with self.assertRaisesRegex(ValueError, "Invalid connector JSON"):
            self.advisor.choose(["stop"], [], 1)
        self.assertEqual(self.report["model_usage"], [usage])
        self.assertEqual(self.report["actions"], [])
        self.assertEqual(self.report["model_calls"], 1)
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

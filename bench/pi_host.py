"""Opt-in native tool transport. Only the local experiment can schedule a build."""

import contextlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from advisor import Advisor, CONFIRM_RULE, MAX_TOKENS, decode
from baseline import executable
from engine import integer, require
from workload import ROOT, digest


ADAPTER = ROOT / "bench/pi_agent.mjs"
ADAPTER_SHA256 = "b25126c8f2af3a2eb5ed146decae5af7d4b6d4d93bfccb5b61265053b4f4c925"
SDK = {
    "pi-agent-core": "4a551a8b128525e90f3da827f5c459a6f6ba39796c63b2ba73d0f0bfb7be9e72",
    "pi-ai": "25554deede6f6a5955a008b81c95a1b0ed13ba10bebb1cd5790869eb39d80374",
}
STEP = "choose_step"
LEGEND = (
    f"Call {STEP} exactly once with one allowed action. Wait for measured feedback. "
    "No text, plans or parallel choices. Minimize incremental release build time. "
    "Verified rows: strategy, build/test/CLI CPU ms, peak RSS/disk MiB. "
    "0 prepared default control; 2/4 try_2/try_4 prepared workers; 1 try_fresh unbuilt cache, default workers. "
    "Machine: CPU slots, RAM/disk MiB. Left: calls, trials, ms. "
    f"{CONFIRM_RULE}"
)


def compact(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


class ReplyError(ValueError):
    """Only locally defined reason codes may enter the private ledger."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def expect(condition, code):
    if not condition:
        raise ReplyError(code)


def native_call(reply, model, allowed):
    expect(isinstance(reply, dict), "invalid_reply")
    expect(reply.get("error") is None, "model_error")
    expect(reply.get("model") == model, "wrong_model")
    choices = reply.get("choices")
    expect(isinstance(choices, list) and len(choices) == 1, "invalid_choice_count")
    choice = choices[0]
    expect(isinstance(choice, dict) and choice.get("finish_reason") == "tool_calls"
           and choice.get("error") is None, "wrong_finish_reason")
    msg = choice.get("message")
    expect(isinstance(msg, dict) and msg.get("role") == "assistant"
           and set(msg) <= {"role", "content", "refusal", "function_call", "reasoning", "reasoning_details",
                            "audio", "images", "annotations", "tool_calls"}
           and all(msg.get(k) is None for k in ("refusal", "function_call", "audio"))
           and all(msg.get(k) in (None, "") for k in ("content", "reasoning"))
           and all(msg.get(k) in (None, []) for k in ("reasoning_details", "images", "annotations")),
           "unexpected_content")
    calls = msg.get("tool_calls")
    expect(isinstance(calls, list) and len(calls) == 1, "invalid_tool_count")
    call = calls[0]
    expect(isinstance(call, dict) and set(call) <= {"type", "id", "function", "index"}
           and integer(call.get("index", 0)) and call.get("index", 0) == 0
           and call.get("type") == "function" and isinstance(call.get("id"), str)
           and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", call["id"]), "invalid_tool_identity")
    fn = call.get("function")
    expect(isinstance(fn, dict) and set(fn) == {"name", "arguments"} and fn["name"] == STEP, "invalid_action")
    expect(isinstance(fn["arguments"], str), "invalid_arguments")
    try:
        args = decode(fn["arguments"], 64)
    except ValueError:
        raise ReplyError("invalid_arguments") from None
    expect(set(args) == {"action"} and isinstance(args["action"], str), "invalid_arguments")
    expect(args["action"] in allowed, "invalid_action")
    return args["action"], call["id"]


class NativeAdvisor(Advisor):
    before_request = None

    def decide(self, messages, allowed):
        tools = [{"type": "function", "function": {
            "name": STEP, "description": "Choose only the next step.",
            "parameters": {
                "type": "object", "required": ["action"], "additionalProperties": False,
                "properties": {"action": {"type": "string", "enum": allowed}},
            },
        }}]
        if "admission" in self.report:
            require(self.before_request is not None, "Missing admission check")
            self.before_request()
        try:
            reply, usage = self.complete(messages, tools=tools, tool_choice="required", reasoning={"effort": "none"})
        except ValueError:
            raise ReplyError("invalid_reply_or_usage") from None
        action, key = native_call(reply, self.model, allowed)
        tokens = usage["completion_tokens"]
        expect(usage["cost"] is not None and integer(usage["prompt_tokens"]) and usage["prompt_tokens"] > 0
               and integer(tokens) and 1 <= tokens <= MAX_TOKENS, "missing_usage")
        return action, key, tokens


def check_sdk(modules):
    require(modules and modules.is_absolute(), "Expected absolute Pi modules path")
    root = modules.resolve(strict=True)
    require(root.name == "node_modules" and not root.is_relative_to(ROOT)
            and not ROOT.is_relative_to(root), "Expected external modules")
    for package, expected in SDK.items():
        name = f"@earendil-works/{package}"
        folder = root / name
        entry = folder / "dist/index.js"
        manifest = folder / "package.json"
        require(manifest.resolve() == manifest and entry.resolve() == entry and digest(entry) == expected,
                "Unexpected Pi entry")
        data = decode(manifest.read_bytes())
        require(data["name"] == name and data["version"] == "0.99.2", "Unexpected Pi version")
    return root


@contextlib.contextmanager
def runtime(directory, modules, advisor):
    root = check_sdk(modules)
    node = Path(executable("node")).resolve(strict=True)
    identity = digest(node)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        entry, link = Path(tmp) / ADAPTER.name, Path(tmp) / "node_modules"
        shutil.copyfile(ADAPTER, entry)
        link.symlink_to(root, target_is_directory=True)
        reads = (entry, link, root)
        require(digest(entry) == ADAPTER_SHA256 and all(not set(str(p)) & set("*,\r\n") for p in reads),
                "Invalid Pi staging")
        advisor.report["runtime"] = dict(node_sha256=identity, adapter_sha256=ADAPTER_SHA256, sdk_sha256=SDK)
        command = [node, "--permission", "--no-addons", "--disable-proto=throw",
                   *(f"--allow-fs-read={path}" for path in reads), entry]
        bridge = Bridge(command, advisor, identity)
        try:
            yield bridge
            expect(bridge.done, "wrong_terminal_state")
            require(digest(node) == identity and digest(entry) == ADAPTER_SHA256
                    and check_sdk(link) == root, "Unverified Pi session")
        finally:
            bridge.close()


class Bridge:
    def __init__(self, command, advisor, identity):
        self.command, self.advisor, self.identity = command, advisor, identity
        self.events = []
        legend = LEGEND
        if isinstance(advisor.report, dict) and "admission" in advisor.report:
            legend += " Machine values are capped project budgets, not measured usage."
        self.messages = [{"role": "system", "content": legend}]
        self.ids = []
        self.proc = None
        self.done = False

    def close(self):
        proc = self.proc
        if proc is not None:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=1)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                pipe.close()

    def start(self):
        node, entry = self.command[0], self.command[-1]
        require(digest(node) == self.identity and digest(entry) == ADAPTER_SHA256, "Runtime changed")
        self.proc = subprocess.Popen(self.command, cwd=entry.parent, env={}, start_new_session=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     bufsize=0)
        require(Path(f"/proc/{self.proc.pid}/exe").samefile(node), "Unexpected runtime executable")

    def exchange(self, frame, *expected):
        """Match canonical bytes, including every projected value and the final LF."""
        proc = self.proc
        data = (compact(frame) + "\n").encode("ascii")
        lines = [(compact(item) + "\n").encode("ascii") for item in expected]
        require(len(data) <= 1024 and all(len(line) <= 2048 for line in lines), "Oversized Pi frame")
        end = min(self.advisor.deadline, time.monotonic() + 5)
        readers = [proc.stdout, proc.stderr]
        ready, writable, _ = select.select(readers, [proc.stdin], [], max(0, end - time.monotonic()))
        require(not ready and writable and proc.stdin.write(data) == len(data), "Unexpected Pi output")
        pending = b"".join(lines)
        while pending:
            ready = select.select(readers, [], [], max(0, end - time.monotonic()))[0]
            require(proc.stdout in ready and (len(lines) == 2 or proc.stderr not in ready),
                    "Pi timeout or diagnostic")
            chunk = os.read(proc.stdout.fileno(), len(pending) + 1)
            require(chunk and pending.startswith(chunk), "Unexpected Pi event")
            pending = pending[len(chunk):]
        if len(lines) == 1:
            require(not select.select(readers, [], [], 0)[0], "Unsolicited Pi event")
        else:
            require(proc.wait(timeout=max(0, end - time.monotonic())) == 0
                    and not proc.stdout.read(1) and not proc.stderr.read(1), "Invalid Pi completion")
            self.done = True

    def choose(self, value):
        report = self.advisor.report
        require(not self.done and report["model_calls"] == len(self.ids), "Unexpected turn")
        report["stage"] = "runtime"
        if self.proc is None:
            self.start()
        role = "tool" if self.ids else "user"
        self.events.append(dict(role=role, value=value))
        self.exchange(dict(op="observed" if self.ids else "begin", value=value),
                      dict(op="model", events=self.events))
        message = dict(role=role, content=compact(value))
        if self.ids:
            message["tool_call_id"] = self.ids[-1]
        self.messages.append(message)
        report["stage"] = "model"
        action, key, tokens = self.advisor.decide(self.messages, value["allowed"])
        expect(key not in self.ids, "duplicate_tool_id")
        self.ids.append(key)
        report["stage"] = "runtime"
        replies = [dict(op="tool", action=action)]
        if action in ("confirm", "stop"):
            replies.append(dict(op="done", action=action))
        try:
            self.exchange(dict(op="choice", action=action, tokens=tokens), *replies)
        except TimeoutError:
            raise
        except (ValueError, OSError, subprocess.TimeoutExpired):
            raise ReplyError("wrong_terminal_state" if len(replies) == 2 else "wrong_tool_state") from None
        self.events.append(dict(role="assistant", action=action))
        function = dict(name=STEP, arguments=compact({"action": action}))
        self.messages.append(dict(role="assistant", content=None, tool_calls=[
            dict(type="function", id=key, function=function)]))
        return action

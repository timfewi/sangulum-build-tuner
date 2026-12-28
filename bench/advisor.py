"""Opt-in Sprites 2 OpenRouter advisor. Only the local policy can schedule work."""

import http.client
import json
import math
import re
import subprocess
import time
from decimal import Decimal

from engine import invalid_number, require, unique_fields


MAX_CALLS = 3
MAX_TOKENS = 64
MAX_REPLY = 65536
MAX_CATALOG = 8 * 1024 * 1024
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}/[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
GATEWAY = re.compile(r"http://sprite\.internal(/v1/gateway/openrouter/[A-Za-z0-9_-][A-Za-z0-9._-]*)/?")
MODELS = "/v1/models"
CHAT = "/v1/chat/completions"
CONFIRM_RULE = (
    "Pass: cut build time by at least 5% vs paired control without increasing build+test time. "
    "confirm picks the lowest exact candidate/control build ratio among passing pairs, "
    "or all pairs if none pass. Ties favor first tried. All 3 new pairs must pass. stop keeps defaults."
)


def decode(raw, limit=MAX_REPLY):
    require(len(raw) <= limit, "Oversized connector response")
    try:
        data = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=invalid_number)
    except (ValueError, RecursionError):
        raise ValueError("Invalid connector JSON") from None
    require(isinstance(data, dict), "Expected a connector JSON object")
    return data


def discover(timeout):
    try:
        result = subprocess.run(
            ["sprite-env", "connectors", "find", "openrouter"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=min(5, timeout), check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("OpenRouter discovery failed; check sprite-env inside the Sprite") from None
    data = decode(result.stdout)
    match = data.get("match")
    if match in ("restricted", "available", "none"):
        raise RuntimeError(f"OpenRouter connector is not connected ({match})")
    connector = data.get("connector")
    require(match == "connected" and isinstance(connector, dict), "Invalid connector discovery result")
    url = connector.get("gateway_base_url")
    gateway = GATEWAY.fullmatch(url) if isinstance(url, str) else None
    require(gateway and connector.get("provider", "openrouter") == "openrouter",
            "Expected the Sprites 2 OpenRouter gateway")
    return gateway[1]


def price(value):
    require(isinstance(value, str) and len(value) <= 64
            and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]{1,3})?", value),
            "Expected a nonnegative decimal token price")
    return Decimal(value)


def price_cap(value):
    """Reject caps that would change when sent as JSON numbers per million tokens."""
    amount = price(value)
    per_million = float(amount * 1_000_000)
    require(math.isfinite(per_million) and Decimal(str(per_million)) / 1_000_000 == amount,
            "Unrepresentable token price cap")
    return amount


def verify_model(catalog, model, caps, required=("response_format", "max_tokens")):
    entries = catalog.get("data")
    require(isinstance(entries, list), "Missing model catalog")
    matches = [item for item in entries if isinstance(item, dict) and item.get("id") == model]
    require(len(matches) == 1, "Expected exactly one matching catalog model")
    entry = matches[0]
    params = entry.get("supported_parameters")
    require(isinstance(params, list) and all(key in params for key in required),
            "Model must support " + ", ".join(required))
    provider = entry.get("top_provider")
    if isinstance(provider, dict) and provider.get("max_completion_tokens") is not None:
        limit = provider["max_completion_tokens"]
        require(type(limit) is int and limit >= MAX_TOKENS, "Model completion limit is too low")
    rates = entry.get("pricing")
    require(isinstance(rates, dict), "Missing model pricing")
    for key in ("prompt", "completion"):
        require(price(rates.get(key)) <= caps[key], f"Model exceeds {key} price cap")
    require(price(rates.get("request", "0")) == 0, "Per-request charges are not supported")
    for key, cap in (("internal_reasoning", "completion"), ("input_cache_read", "prompt"),
                     ("input_cache_write", "prompt")):
        if rates.get(key) is not None:
            require(price(rates[key]) <= caps[cap], f"Model exceeds {cap} price cap")


def numeric_usage(data):
    data = data if isinstance(data, dict) else {}
    usage = {}
    for key in ("prompt_tokens", "completion_tokens"):
        value = data.get(key)
        usage[key] = value if type(value) is int and value >= 0 else None
    cost = data.get("cost")
    valid = type(cost) is int or (type(cost) is float and math.isfinite(cost))
    usage["cost"] = cost if valid and cost >= 0 else None
    return usage


def check_usage(usage, caps):
    prompt, completion, cost = usage["prompt_tokens"], usage["completion_tokens"], usage["cost"]
    require(completion is None or completion <= MAX_TOKENS, "Reported completion exceeded the token limit")
    if cost is None or cost == 0:
        return
    require(any(caps.values()), "Reported charge with zero price caps")
    if prompt is not None and completion is not None:
        ceiling = prompt * caps["prompt"] + completion * caps["completion"]
        require(Decimal(str(cost)) <= ceiling, "Reported charge exceeded the token price caps")


def request(gateway, timeout, *, payload=None, usage=None):
    connection = http.client.HTTPConnection("sprite.internal", timeout=min(timeout, 10))
    try:
        if payload is None:
            connection.request("GET", gateway + MODELS)
            limit = MAX_CATALOG
        else:
            connection.request("POST", gateway + CHAT, json.dumps(payload).encode(), {"Content-Type": "application/json"})
            limit = MAX_REPLY
        response = connection.getresponse()
        try:
            reply = decode(response.read(limit + 1), limit)
            if usage is not None:
                usage.update(numeric_usage(reply.get("usage")))
        except ValueError:
            if response.status == 200:
                raise
        if response.status == 200:
            return reply
        raise RuntimeError(f"OpenRouter gateway returned HTTP {response.status}")
    except (OSError, http.client.HTTPException):
        raise RuntimeError("OpenRouter gateway unavailable or timed out") from None
    finally:
        connection.close()


def parse_action(reply, allowed):
    choices = reply.get("choices")
    require(reply.get("error") is None and isinstance(choices, list) and len(choices) == 1,
            "Expected one model choice")
    choice = choices[0]
    require(isinstance(choice, dict) and choice.get("finish_reason") == "stop" and choice.get("error") is None,
            "Incomplete model response")
    message = choice.get("message")
    require(isinstance(message, dict) and message.get("role") == "assistant"
            and message.get("tool_calls") in (None, []) and message.get("function_call") is None
            and message.get("refusal") is None
            and isinstance(message.get("content"), str), "Expected an action without tools")
    decision = decode(message["content"])
    require(set(decision) == {"action"} and isinstance(decision["action"], str)
            and decision["action"] in allowed, "Disallowed model action")
    return decision["action"]


class Advisor:
    def __init__(self, model, report, deadline, *, prompt_cap=Decimal(0), completion_cap=Decimal(0)):
        require(MODEL.fullmatch(model), "Expected a provider/model slug")
        require(not model.startswith("openrouter/"), "Choose a specific model, not an automatic router")
        self.model = model
        self.caps = {"prompt": prompt_cap, "completion": completion_cap}
        self.report = report
        self.deadline = deadline
        self.gateway = None

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        require(seconds > 0, "Elapsed budget exhausted")
        return seconds

    def connect(self, required=("response_format", "max_tokens")):
        report = self.report
        require(report["model_calls"] < MAX_CALLS, "Model call budget exhausted")
        if self.gateway is None:
            start = time.monotonic_ns()
            try:
                gateway = discover(self.remaining())
                verify_model(request(gateway, self.remaining()), self.model, self.caps, required)
                self.gateway = gateway
            finally:
                report["discovery_ns"] = time.monotonic_ns() - start

    def complete(self, messages, **options):
        report = self.report
        require(self.gateway and report["model_calls"] < MAX_CALLS, "No verified route or call budget")
        payload = {
            **options, "messages": messages,
            "model": self.model, "max_tokens": MAX_TOKENS, "stream": False,
            "provider": {
                "allow_fallbacks": False, "require_parameters": True,
                "max_price": {"request": 0, **{k: float(v * 1_000_000) for k, v in self.caps.items()}},
            },
        }
        timeout = self.remaining()
        report["model_calls"] += 1
        usage = numeric_usage(None)
        report["model_usage"].append(usage)
        start = time.monotonic_ns()
        try:
            reply = request(self.gateway, timeout, payload=payload, usage=usage)
            check_usage(usage, self.caps)
            self.remaining()
            return reply, usage
        finally:
            report["model_ns"] += time.monotonic_ns() - start

    def choose(self, allowed, measurements, trials_left):
        self.connect()
        state = {
            "allowed": allowed, "trials_left": trials_left, "measurements": measurements,
            "seconds_left": round(self.remaining(), 2), "calls_left": MAX_CALLS - self.report["model_calls"],
        }
        messages = [
            {"role": "system", "content": (
                'Choose one allowed step. Return only {"action":"VALUE"} and wait for measured feedback. '
                "Minimize incremental release build time. "
                "All samples verified. Null workers means default. try_N tests N workers against default. "
                f"Prefer testing both alternatives. {CONFIRM_RULE}"
            )},
            {"role": "user", "content": json.dumps(state)},
        ]
        reply, _ = self.complete(messages, response_format={"type": "json_object"})
        require(reply.get("model") == self.model, "Unexpected response model")
        action = parse_action(reply, allowed)
        self.report["actions"].append(action)
        return action

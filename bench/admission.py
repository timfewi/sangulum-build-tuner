"""Release estimates and CLI v1 checks shared by the agent and release benchmark."""

import argparse
import re

from engine import integer, require


MIB = 1 << 20
JOB = {"job_cpu": 1, "job_memory_mib": 384, "job_disk_mib": 256}
RESERVATIONS = ("active_slots", "reserved_cpu", "reserved_memory_mib", "reserved_disk_mib")


def budget_number(value):
    if not re.fullmatch("[1-9][0-9]{0,9}", value):
        raise argparse.ArgumentTypeError("expected a positive decimal integer without leading zeros")
    return int(value)


def add_budgets(parser):
    group = parser.add_argument_group("optional project admission (supply all three once)")
    group.add_argument("--cpu", type=budget_number, help="project CPU units")
    group.add_argument("--memory-mib", type=budget_number, help="project memory budget in MiB")
    group.add_argument("--disk-mib", type=budget_number, help="project disk budget in MiB")


def budgets(parser, args, argv):
    caps = {k: getattr(args, k) for k in ("cpu", "memory_mib", "disk_mib")}
    if all(value is None for value in caps.values()):
        return None
    flags = [arg.partition("=")[0] for arg in argv if arg.startswith("--")]
    if len(set(flags)) != len(flags):
        parser.error("Do not repeat options for budgeted runs")
    if not all(caps.values()):
        parser.error("Supply --cpu, --memory-mib and --disk-mib together")
    if args.cpu > 65536 or max(args.memory_mib, args.disk_mib) > 1 << 30:
        parser.error("Maximum budget: 65536 CPU units and 1073741824 MiB each of memory and disk")
    return caps


def release_need(mode, width):
    overhead, disk = {"fresh": (128, 896), "prepared": (256, 1280)}[mode]
    return {"cpu": width * JOB["job_cpu"], "memory_mib": overhead + width * JOB["job_memory_mib"],
            "disk_mib": width * disk}


def policy_options(policy):
    options = ["--set"]
    for key, value in policy.items():
        options.extend(["--" + key.replace("_", "-"), str(value)])
    return options


def check_limits(data, policy, disk_mib, *, clearing=False, full=True):
    """Validate an idle v1 snapshot. Only the clear receipt may lack a measurement."""
    require(all(data.get(k) is None for k in ("run", "work", "vm")), "Unexpected work in limits reply")
    require(data["enabled"] is (policy is not None), "Unexpected limits state")
    for key in RESERVATIONS:
        require(integer(data[key]) and data[key] == 0, f"Expected idle limits: {key}")
    used = data["observed_bytes"]
    require((clearing and policy is None and used is None) or (integer(used) and used <= disk_mib * MIB),
            "Invalid or over-budget observed_bytes")
    width = data["available_width"]
    if policy is None:
        require(data["policy"] is None and width is None, "Invalid disabled limits")
        return
    require(used > 0, "Enabled limits require positive observed_bytes")
    actual = data["policy"]
    require(isinstance(actual, dict) and actual.keys() == policy.keys()
            and all(integer(actual[k]) and actual[k] == v for k, v in policy.items()), "Wrong limits policy")
    remaining = disk_mib - (used + MIB - 1) // MIB
    expected = min(policy["workers"], policy["cpu"] // policy["job_cpu"],
                   policy["memory_mib"] // policy["job_memory_mib"], remaining // policy["job_disk_mib"])
    require(integer(width) and width == expected and (not full or width == policy["workers"]),
            "Inconsistent or insufficient available_width")


def collect(call, label, expected, *options, before_collect=None):
    """Use only on an exclusive home: v1 collection is global and the preview takes no lock."""
    keys = list(expected)
    require(keys and all(isinstance(k, str) and k.strip() for k in keys) and len(keys) == len(set(keys)),
            "Invalid disposal set")

    def matches(values):
        return (isinstance(values, list) and len(values) == len(keys)
                and all(isinstance(v, str) for v in values) and set(values) == set(keys))

    def preview(stage):
        reply = call(stage + label, "gc", "--dry-run", *options)
        require(reply["dry_run"] is True and reply["collected"] == [] and matches(reply["candidates"]),
                "Unexpected GC candidates")

    preview("preview-")
    if before_collect is not None:
        before_collect()
        preview("recheck-")
    done = call("collect-" + label, "gc", "--collect", *options)
    require(done["dry_run"] is False and matches(done["candidates"]) and matches(done["collected"]),
            "Collection did not match preview")

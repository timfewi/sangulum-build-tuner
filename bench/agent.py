"""Choose and verify an incremental release strategy for this clean tuner checkout."""

import time

START = time.monotonic()

import argparse
import contextlib
import io
import os
from pathlib import Path
import signal
import sys

from admission import MIB, add_budgets, budgets
from advisor import MAX_CALLS, MAX_TOKENS, MODEL, price_cap
from agent_admission import AgentAdmission, plan
from baseline import engine_path
from engine import ENGINE_REVISION, integer, require
from evidence import Evidence, output_parent
from pi_host import NativeAdvisor, ReplyError, compact, runtime
from self_build import admit
from tune import MAX_TRIALS, confirm, rank_candidate
from workload import ROOT


SECONDS = 75
CODES = {None: 0, "try_2": 2, "try_4": 4, "try_fresh": 1}
JOBS = {None: None, "try_2": 2, "try_4": 4, "try_fresh": None}
MODEL_HELP = ("Check the OpenRouter connection on the Sprite, the exact model ID, "
              "native tool support and both pricing limits.")
GUIDANCE = {
    "admission": "Check the three budgets, visible resources and private Engine v1 limits and GC receipts.",
    "connector": MODEL_HELP,
    "model": MODEL_HELP,
    "runtime": "Check Node, --pi-modules and the pinned Pi installation.",
    "checkout": "Check the toolchain and use a clean tuner checkout at HEAD.",
}


def remaining_ms(deadline):
    return max(0, int((deadline - time.monotonic()) * 1000))


def sample_row(sample, phase, strategy):
    require(sample["verified"] is True and sample["phase"] == phase
            and sample.get("fresh", False) is (strategy == "try_fresh")
            and sample["jobs"] == JOBS[strategy] and type(sample["jobs"]) is type(JOBS[strategy]),
            "Unverified or mismatched trial")
    durations = [sample[key] for key in ("build_ns", "test_ns", "probe_ns")]
    rss, disk = sample["peak_rss_kib"], sample["allocated_bytes"]
    require(all(integer(n) and n > 0 for n in [*durations, rss, disk])
            and type(sample["cpu_s"]) in (int, float) and 0 <= sample["cpu_s"] <= 19_200,
            "Missing measured resources")
    build, test = (max(1, n // 1_000_000) for n in durations[:2])
    rss, disk = (rss + 1023) // 1024, (disk + MIB - 1) // MIB
    require(build + test <= SECONDS * 1000 and max(rss, disk) <= MIB, "Measurement outside limits")
    return [CODES[strategy], build, test, int(sample["cpu_s"] * 1000), rss, disk]


class Search:
    def __init__(self, experiment, deadline):
        self.experiment = experiment
        self.report = experiment.report
        self.deadline = deadline
        self.rows = []

    def trial(self, phase, strategy):
        report = self.report
        report["stage"] = "measurement"
        count = len(report["samples"])
        require(count == len(self.rows) < MAX_TRIALS and remaining_ms(self.deadline), "Trial budget exhausted")
        event = dict(phase=phase, strategy=strategy or "control", verified=False)
        report["timeline"].append(event)
        sample = self.experiment.trial(phase, JOBS[strategy], fresh=strategy == "try_fresh", progress=False)
        require(len(report["samples"]) == count + 1 and report["samples"][-1] is sample,
                "Unexpected trial history")
        row = sample_row(sample, phase, strategy)
        self.rows.append(row)
        event.update(verified=True, build_ms=row[1], test_ms=row[2], cli_cpu_ms=row[3],
                     rss_mib=row[4], disk_mib=row[5])
        if "admission" in report:
            self.experiment.engine.admission.retire(sample)
        return sample

    def search(self, bridge):
        report = self.report
        available = [key for key in JOBS if key]
        ranks = {}
        previous, count = self.report["seconds"] * 1000, 0
        control = self.trial("search", None)
        for turn in range(MAX_CALLS):
            allowed = (available if turn < 2 else []) + (["confirm", "stop"] if turn else [])
            left = [MAX_CALLS - turn, MAX_TRIALS - len(self.rows), remaining_ms(self.deadline)]
            spent = sum(row[1] + row[2] for row in self.rows[count:])
            require(left[2] and len(self.rows) == (1, 2, 4)[turn] and report["objective"] == "incremental"
                    and left[2] + spent <= previous and report["model_calls"] == (turn if bridge else 0),
                    "Invalid decision state")
            previous, count = left[2], len(self.rows)
            machine = report["admission"]["feedback"] if "admission" in report else report["machine"]
            value = dict(objective="incremental", allowed=allowed, samples=self.rows.copy(),
                         left=left, machine=machine, hint=None)
            if not bridge and "admission" in report:
                self.experiment.engine.admission.decision()
            action = bridge.choose(value) if bridge else allowed[0]
            if bridge and "admission" in report:
                self.experiment.engine.admission.check("after-decision", 4)
            require(action in allowed and remaining_ms(self.deadline)
                    and report["model_calls"] == (turn + 1 if bridge else 0), "Invalid decision")
            report["timeline"].append(dict(action=action, trials_left=left[1], ms_left=remaining_ms(self.deadline),
                                           decisions_left=MAX_CALLS - turn - 1))
            if action == "stop":
                return None
            if action == "confirm":
                return min(ranks, key=ranks.get)
            available.remove(action)
            if turn:
                control = self.trial("search", None)
            candidate = self.trial("search", action)
            ranks[action] = rank_candidate(control, candidate)
        raise ValueError("Missing terminal action")


def compare(args, evidence, report, deadline):
    evidence.check()
    if "admission" not in report:
        return evaluate(args, evidence, report, deadline)
    admission = AgentAdmission(evidence, report)
    admission.preflight()
    report["stage"] = "checkout"
    experiment = admit(evidence, args.engine, deadline, report)
    report["stage"] = "admission"
    with admission.session(experiment.engine):
        return evaluate(args, evidence, report, deadline, experiment=experiment)


def evaluate(args, evidence, report, deadline, *, experiment=None):
    admission = experiment.engine.admission if experiment is not None else None
    with contextlib.ExitStack() as stack:
        bridge = None
        if args.sprite_model:
            report["stage"] = "model"
            advisor = NativeAdvisor(args.sprite_model, report, deadline, **args.caps)
            if admission:
                advisor.before_request = admission.decision
            report["stage"] = "runtime"
            bridge = stack.enter_context(runtime(evidence.path, args.pi_modules, advisor))
            report["stage"] = "connector"
            advisor.connect(("tools", "tool_choice", "max_tokens"))
        if experiment is None:
            report["stage"] = "checkout"
            evidence.check()
            experiment = admit(evidence, args.engine, deadline, report)
        report["stage"] = "preparation"
        experiment.prepare()
        search = Search(experiment, deadline)
        finalist = search.search(bridge)
        report["stage"] = "runtime"
    confirmed = finalist is not None and confirm(search.trial, finalist)
    report["stage"] = "verification"
    experiment.finish()
    if admission:
        admission.finish(experiment)
    require(remaining_ms(deadline), "Comparison timed out")
    return dict(status="confirmed" if confirmed else "inconclusive", finalist=finalist,
                recommendation=finalist if confirmed else None)


def result(report, start, deadline):
    costs = [item["cost"] for item in report["model_usage"]]
    trials = [event for event in report["timeline"] if "phase" in event]
    verified = sum(event["verified"] for event in trials)
    decisions = len(report["timeline"]) - len(trials)
    data = {key: report[key] for key in (
        "status", "stage", "mode", "objective", "machine", "timeline", "model_usage", "model_calls",
        "seconds", "recommendation", "finalist",
    )} | dict(elapsed_ms=int((time.monotonic() - start) * 1000), ms_left=remaining_ms(deadline),
             trials_left=MAX_TRIALS - len(trials), verified_trials=verified, failed_trials=len(trials) - verified,
             failed_calls=report["model_calls"] - decisions if report["mode"] == "sprite" else 0,
             calls_left=(MAX_CALLS if report["mode"] == "sprite" else 0) - report["model_calls"],
             max_tokens=MAX_TOKENS, cost_usd=None if None in costs else sum(costs))
    if "admission" in report:
        data["admission"] = report["admission"]
    return data


def display_admission(admission):
    print("Requested: {cpu} CPU units, {memory_mib} MiB RAM, {disk_mib} MiB project disk".format(
        **admission["requested"]))
    if admission["visible"]:
        print("Latest visible: {cpu} CPU slots, {memory_mib} MiB RAM, {disk_mib} MiB free disk".format(
            **admission["visible"]))
    print("Proposed per-command reservation: {job_cpu} CPU unit, {job_memory_mib} MiB RAM, "
          "{job_disk_mib} MiB writes (estimates, not hard limits)".format(**admission["policy"]))
    if admission["reservations"] is not None:
        print("Latest Engine reservations: {active_slots} slots, {reserved_cpu} CPU units, "
              "{reserved_memory_mib} MiB RAM, {reserved_disk_mib} MiB disk".format(**admission["reservations"]))
    else:
        print("Latest Engine reservations: unknown")
    print("Admission: {decision} at {last_check}, policy {policy_state}".format(**admission))
    if admission["blocked_by"]:
        print("Blocked by: " + ", ".join(admission["blocked_by"]))
    usage = {k: "unknown" if v is None else v for k, v in admission["usage"].items()}
    print("Prepare/fork/exec CLI: {cli_cpu_ms} ms CPU, {peak_rss_kib} KiB peak RSS".format(**usage))
    print("Engine disk: {observed_bytes} bytes last, {max_observed_bytes} bytes max sampled; "
          "{collected_inputs} inputs collected".format(**usage))


def display(data):
    print("Objective: {objective} | total elapsed: {elapsed_ms} ms".format(**data))
    if data["machine"]:
        cpu, ram, disk = data["machine"]
        print(f"Estimates: {cpu} CPU slots, {ram} MiB RAM, {disk} MiB free disk")
    if "admission" in data:
        display_admission(data["admission"])
    trial = 0
    checks = []
    for event in data["timeline"]:
        if "action" in event:
            print("{action}: {decisions_left} decisions, {trials_left} trials, {ms_left} ms left".format(**event))
            continue
        trial += 1
        label = f"Trial {trial} {event['phase']} {event['strategy']}"
        if not event["verified"]:
            print(f"{label}: not verified")
            continue
        print(f"{label}: verified; " + "build {build_ms} ms, tests {test_ms} ms, CLI CPU {cli_cpu_ms} ms, "
              "peak RSS {rss_mib} MiB, disk {disk_mib} MiB".format(**event))
        if event["phase"].startswith("confirm-") and "meets_target" in event:
            checks.append(f"trial {trial} {'passed' if event['meets_target'] else 'missed'}")
    print(f"Verified build/test/probe: {data['verified_trials']}/{trial} trials")
    failed = data["failed_trials"] + data["failed_calls"]
    if failed:
        print(f"Failed attempts: {failed} (trials: {data['failed_trials']}, model calls: {data['failed_calls']})")
    if checks:
        print("Confirmation (build time down at least 5%, build + test no slower): " + ", ".join(checks))
    cost = data["cost_usd"]
    print(f"Calls: {data['model_calls']}, cost: {'unknown' if cost is None else f'USD {cost}'}, "
          f"remaining: {data['calls_left']} calls, {data['trials_left']} trials, {data['ms_left']} ms")
    recommendation = data["recommendation"]
    verdict = "no recommendation" if data["status"] == "incomplete" else "keep the prepared cache and default workers"
    if recommendation == "try_fresh":
        verdict = "use a fresh, unbuilt cache with default workers"
    elif recommendation:
        verdict = f"use the prepared cache with BLOOD_JOBS={JOBS[recommendation]} for the build only"
    settings = "No build settings changed." if "admission" in data else "No settings changed."
    print(f"{data['status']}: {verdict}. {settings}")


def terminal(data, as_json):
    if as_json:
        return compact(data) + "\n"
    with contextlib.redirect_stdout(io.StringIO()) as text:
        display(data)
    return text.getvalue()


def execute(args, start):
    end = start + args.seconds
    deadline = end - min(2, args.seconds / 5)
    finalize_by = end - min(0.25, args.seconds / 20)
    report = dict(status="incomplete", stage="setup", objective=args.objective, machine=None,
                  seconds=args.seconds, mode="sprite" if args.sprite_model else "offline",
                  engine_target=ENGINE_REVISION, timeline=[], samples=[], model_calls=0,
                  model_usage=[], discovery_ns=0, model_ns=0, recommendation=None, finalist=None)
    if args.budget:
        report["admission"] = plan(args.budget)
    with Evidence() as evidence:
        signal.setitimer(signal.ITIMER_REAL, max(0.001, deadline - time.monotonic()))
        try:
            require(remaining_ms(deadline), "No work budget")
            run = evidence.create(args.output)
            print(f"Private evidence: {run}", file=sys.stderr, flush=True)
            evidence.save("experiment.json", report)
            decision = compare(args, evidence, report, deadline)
            report.update(decision, stage="complete")
        except (Exception, KeyboardInterrupt) as error:
            if evidence.interrupted or isinstance(error, KeyboardInterrupt):
                report["stage"] = "deadline" if evidence.interrupted == signal.SIGALRM else "interrupted"
            reason = error.code if isinstance(error, ReplyError) else report["stage"] + "_failed"
            report.update(status="incomplete", failure=reason, recommendation=None, finalist=None)
        finally:
            evidence.working = False

        def publish():
            trials = (event for event in report["timeline"] if "phase" in event)
            for event, sample in zip(trials, report["samples"]):
                if event["verified"] and "meets_target" in sample:
                    event["meets_target"] = sample["meets_target"]
            data = result(report, start, deadline)
            evidence.save("experiment.json", report)
            evidence.save("result.json", data)
            return terminal(data, args.json)

        def recover():
            report.update(status="incomplete", stage="evidence", recommendation=None, finalist=None)
            report.setdefault("failure", "evidence_failed")
            data = result(report, start, deadline)
            for name, record in (("experiment.json", report), ("result.json", data)):
                if not remaining_ms(end):
                    break
                try:
                    evidence.save(name, record)
                except (OSError, ValueError):
                    print(f"Could not finalize {name}.", file=sys.stderr)
            return terminal(data, args.json)

        if report["status"] == "incomplete":
            evidence.interrupted = None
        evidence.finish(publish, recover, sys.stdout, lambda: remaining_ms(finalize_by), deadline=end)
    if report["status"] == "incomplete":
        print(f"Incomplete at {report['stage']}; no recommendation.", file=sys.stderr)
        if report["stage"] in GUIDANCE:
            print(GUIDANCE[report["stage"]], file=sys.stderr)
        return 1
    return 0


def parse_args():
    parser = argparse.ArgumentParser(prog="sangulum agent", description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sprite-model", metavar="PROVIDER/MODEL", help="use Pi and the connected model")
    mode.add_argument("--offline", action="store_true", help="try 2, then 4, then confirm locally")
    parser.add_argument("--pi-modules", type=Path, help="absolute external node_modules or SANGULUM_PI_MODULES")
    parser.add_argument("--engine", type=engine_path, default=os.getenv("SANGULUM_ENGINE"),
                        help="absolute engine executable or SANGULUM_ENGINE")
    parser.add_argument("--objective", choices=["incremental"], default="incremental")
    parser.add_argument("--seconds", type=int, default=SECONDS, help="total budget in seconds (1–75)")
    parser.add_argument("--output", type=Path, default=Path.home() / "scratch", help="existing evidence parent")
    parser.add_argument("--json", action="store_true", help="write one redacted result to stdout")
    add_budgets(parser)
    for kind in ("prompt", "completion"):
        parser.add_argument(f"--max-{kind}-usd-per-token", type=price_cap, metavar="USD", help="default zero")
    args = parser.parse_args()
    args.budget = budgets(parser, args, sys.argv[1:])
    args.output = output_parent(args.output, ROOT, parser)
    if not args.engine or not 1 <= args.seconds <= SECONDS:
        parser.error("Provide an engine executable and a budget of 1–75 seconds")
    if args.sprite_model is not None and not MODEL.fullmatch(args.sprite_model):
        parser.error("Provide a provider/model slug")
    if args.offline and args.pi_modules:
        parser.error("--pi-modules requires --sprite-model")
    if args.sprite_model and not args.pi_modules and os.getenv("SANGULUM_PI_MODULES"):
        args.pi_modules = Path(os.environ["SANGULUM_PI_MODULES"])
    args.caps = {}
    prompt, completion = args.max_prompt_usd_per_token, args.max_completion_usd_per_token
    if prompt is not None or completion is not None:
        if args.offline or prompt is None or completion is None:
            parser.error("Price caps require --sprite-model and both token limits")
        args.caps = dict(prompt_cap=prompt, completion_cap=completion)
    return args


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(execute(parse_args(), START))

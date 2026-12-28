"""Render only public measurements. Never interpolate logs, paths or model text."""

from statistics import median

from advisor import numeric_usage
from evidence import Evidence
from workload import BUILD, TEST, WORKLOADS


PHASES = {"search": "Search", **{f"confirm-{n}": f"Pair {n}" for n in (1, 2, 3)}}
WORKERS = {None: "Default", 2: "2", 4: "4"}
TIMINGS = ("fork_ns", "edit_ns", "build_ns", "test_ns", "probe_ns", "cleanup_ns")


def milliseconds(ns):
    return f"{ns / 1e6:,.2f}" if type(ns) is int else "—"


def row(sample):
    phase = PHASES[sample["phase"]]
    jobs = WORKERS[sample["jobs"]]
    timings = "".join(f"<td>{milliseconds(sample.get(key))}</td>" for key in TIMINGS)
    if not sample["verified"]:
        result = "Incomplete"
    elif "meets_target" in sample:
        result = "Passed · met target" if sample["meets_target"] else "Passed · missed target"
    else:
        result = "Passed"
    return f"<tr><th>{phase}</th><td>{jobs}</td>{timings}<td>{result}</td></tr>"


def summary(report):
    status = report["status"]
    if status == "incomplete":
        return "Incomplete", "No recommendation. Only verified rows are comparable."
    if report.get("stopped"):
        return "Keep the default", "Inconclusive · stopped before confirmation."
    finalist = report["finalist_jobs"]
    title = "Keep the default" if status == "inconclusive" else f"Use {WORKERS[finalist]} workers"
    samples = [s for s in report["samples"] if s["phase"] != "search"]
    before, after = (median(s["build_ns"] for s in samples if s["jobs"] == jobs)
                     for jobs in (None, finalist))
    passed = sum(s.get("meets_target", False) for s in samples)
    outcome = "Confirmed" if status == "confirmed" else "Inconclusive"
    return title, (f"{outcome} · {passed}/3 pairs met the target. Median confirmation build: "
                   f"{milliseconds(before)} ms default vs {milliseconds(after)} ms "
                   f"with {WORKERS[finalist]} workers.")


def public_result(report):
    fields = ("mode", "status", "elapsed_s", "seconds", "model_calls", "model_limit", "model_ns",
              "discovery_ns", "trial_limit", "finalist_jobs", "recommended_jobs", "stopped")
    result = {key: report[key] for key in fields if key in report}
    result["model_usage"] = [numeric_usage(item) for item in report["model_usage"]]
    fields = ("phase", "jobs", "verified", "meets_target", *TIMINGS)
    result["samples"] = [{key: s[key] for key in fields if key in s} for s in report["samples"]]
    return result


def usage_table(records):
    if not records:
        return ""
    rows = []
    for index, record in enumerate(records, 1):
        cells = "".join(f"<td>{value if value is not None else 'Not reported'}</td>"
                        for value in numeric_usage(record).values())
        rows.append(f"<tr><th>{index}</th>{cells}</tr>")
    return ("<h2>Reported model usage</h2><div><table><thead><tr><th>Attempt</th>"
            "<th>Prompt tokens</th><th>Completion tokens</th><th>Cost (USD)</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>")


def render(report):
    title, detail = summary(report)
    samples = report["samples"]
    mode = "Sprite connector" if report["mode"] == "sprite" else "Offline"
    setup = report.get("setup", {})
    recipe = ""
    if report["status"] != "incomplete":
        jobs = report["recommended_jobs"]
        prefix = "env -u BLOOD_JOBS" if jobs is None else f"BLOOD_JOBS={WORKERS[jobs]}"
        recipe = (f"<h2>Selected build and checks</h2><pre>{prefix} blood {' '.join(BUILD)} ./program\n"
                  f"env -u BLOOD_JOBS BLOOD_NO_VERDICT_CACHE=1 blood {' '.join(TEST)}\n./program --help</pre>")
    return f"""<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>{title} · Sangulum Build Tuner</title>
<style>
body{{margin:3rem auto;padding:0 1rem;max-width:66rem;color:#17333d;background:#f6faf9;font:1rem/1.6 system-ui}}
h1,h2{{line-height:1.2}}h1{{font-size:clamp(2rem,6vw,4rem);margin:.4em 0}}h2{{margin:2em 0 .4em}}
strong{{color:#006952}}div,pre{{overflow:auto;background:white;border:1px solid #cdddda;border-radius:.5rem}}
table{{border-collapse:collapse;white-space:nowrap;width:100%;font-size:.9rem;font-variant-numeric:tabular-nums}}
th,td{{padding:.5rem;text-align:right;border-bottom:1px solid #e1ece9}}th:first-child,td:last-child{{text-align:left}}
thead,pre{{background:#17333d;color:white}}pre{{padding:1rem}}code{{overflow-wrap:anywhere}}
</style>
<main><strong>Sangulum Build Tuner · {mode}</strong>
<h1>{title}</h1><p>{detail}</p>
<p>{len(samples)}/{report["trial_limit"]} trials started · {report["elapsed_s"]:.2f}/{report["seconds"]} s elapsed ·
{report["model_calls"]}/{report["model_limit"]} model requests<br>
Discovery and catalog {milliseconds(report["discovery_ns"])} ms · model {milliseconds(report["model_ns"])} ms</p>
{usage_table(report["model_usage"])}
<h2>One edit, fresh forks</h2>
<p>Each fork starts from the same prepared build. The help title changes from Tuner to Probe.
Passing requires a fresh binary, all {len(WORKLOADS["tuner"].tests)} uncached native release tests
and exact output. Each confirmation pair must cut build time by at least 5% without increasing build + test time.</p>
<p>Preparation: {milliseconds(setup.get("duration_ns"))} ms total, including
{milliseconds(setup.get("build_ns"))} ms build and {milliseconds(setup.get("test_ns"))} ms tests.</p>
<div><table><thead><tr><th>Round</th><th>Workers</th><th>Fork</th><th>Edit</th><th>Build</th>
<th>Tests</th><th>Probe</th><th>Drop</th><th>Checks · target</th></tr></thead>
<tbody>{''.join(row(s) for s in samples)}</tbody></table></div>
<p>All times in milliseconds, in execution order. Search pairs select the lowest build ratio.
Only the three new confirmation pairs decide the recommendation.</p>
{recipe}
<h2>Repeat offline</h2><p>From the configured checkout, with both executables built:</p>
<pre>"$TUNER" tune --offline --engine "$SANGULUM_ENGINE" --output "$RESULTS"</pre>
</main></html>
"""


def publish(run, report):
    with Evidence() as evidence:
        evidence.attach(run)
        evidence.page(render(report))
    print(f"Read-only report: {run / 'public/index.html'}", flush=True)

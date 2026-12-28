# Engine integration

`ENGINE_REVISION` in the [CLI client](../bench/engine.py) owns the supported
M4 commit. Keep the [setup links](../README.md#build-from-clean-clones)
and this [CLI reference](https://github.com/timfewi/sanguis-engine/blob/5b0e771d31a53952ea3382fe671799e7ce18bee9/docs/cli-v1.md)
aligned with it. [Tuning](../bench/tune.py) records it as `engine_target`;
the [M3 driver](../bench/measure_m3.py) records it as `reference`. These
are targets, not provenance claims about an arbitrary executable.

## Portable build

The [Linux builder](../bench/build_linux.py) prints the pin with
`--engine-revision`. It archives the commit with replacement objects disabled
and checks the tar commit ID before extraction. It reports the archive and
binary SHA-256 digests. Both release builds use the same tools with separate
[private compiler state](../bench/baseline.py). Ordinary tuning uses literal
commands, never a named recipe. Only the M3 benchmark requires the
engine's pinned shell and `SANGUIS_BLOOD_V1_PATH`.

## Replay and retention

The [integration check](../bench/check_replay.py) exercises the replay
contract introduced in M2. It creates a syntax error, drops the branch and
replays the failed run by ID. It checks exit, diagnostics, lineage, argv and
the pre-command package-cache marker, then repairs and tests the new branch.
It checks reported child roots and watches the source branch for writes during
build replay. Probe replay must also work after drop. Use compact Blood
diagnostics: variable `peak_rss_bytes` in measurement JSON would change the
log hash. The engine always receives `--json`. Any changed outcome fails.

The [terminal handoff](../README.md#hand-off-a-failed-build) uses the same
private home, engine and failed run ID. Repair only the workspace returned
by `inspect`. Dropping a branch retains replay inputs. Tuning and replay
never collect automatically. Review `list` and `gc --dry-run` in that home
before `gc --collect`. Named bases require `--expire`; see the
[retention procedure](../README.md#preview-and-clean-expired-data).

## Optional M3 measurement

The [driver](../bench/measure_m3.py) uses the
[published recipe](https://github.com/timfewi/sanguis-engine/blob/5b0e771d31a53952ea3382fe671799e7ce18bee9/docs/cli-v1.md#optional-shared-builds)
on committed [tiny](../fixtures/tiny/src/main.blood). Check the supplied
engine digest throughout. Compare two observed executions with either a
concurrent build and join or a cold build and hit. The parallel baseline
must overlap. Controls verify a warm key by rebuilding and change only
the worker count to force a miss. Every delivery needs a writable fork,
exact output and its own [uncached release test](../bench/workload.py).

Measure each arm in a fresh home from setup through drops, GC preview,
collection and a final disk scan. Cache payloads may remain. Compare wall
times only for complete matching pairs; command and wait times overlap.
The [guards](../bench/test_m3.py) cover shared jobs, invalidation, negative
net results and timeouts. Keep [benchmark evidence](../README.md#optional-m3-shared-builds)
private.

## TinyCC backend traces

The [opt-in driver](../bench/measure_tiny.py) takes the M4 executable and
its expected digest explicitly. See [setup](../README.md#optional-tinycc-backend-traces)
and the [M4 bundle contract](https://github.com/timfewi/sanguis-engine/blob/5b0e771d31a53952ea3382fe671799e7ce18bee9/docs/firecracker.md).
Check the executable before every CLI call. Require the clean declared Git
root, commit and archive digest, fixed fixture bytes and reference compiler.
Record bundle hashes and recheck inputs after cleanup. Use only a new private
engine home. Only a valid, successful capabilities response reporting
unavailability skips the case. Its reason can describe hardware or setup.
Failed requests and malformed replies stop as incomplete. Never switch
backends or replay a request after [interruption](../README.md#inspect-an-interrupted-trace).

Pass the same fixture as literal `sh -ec` argv. Fresh targets build during
independent imports. Prepared targets start from one base built for 41;
fork all branches before the first build wave. Check [CLI v1](../bench/engine.py)
envelopes, lineage, history, exit and exact host logs. Reject shared build
records, including hits, in place of a literal run. Guest workspace paths
are opaque. Check stopped snapshots, generation, inherited digests and
sequence. Require distinct build disks and rerun each product after all
writes, on the same branch or a checking fork of a fresh base. Match the
compiler hash and, in guests, hostname, ID and sequence. Inspect the prepared
parent and check 41 again on a late fork. Copy logs before dropping branches;
match GC previews to collection and require empty inventory and candidates.

`batch_first_correct_ns` and `batch_ns` start after preflight and any
parent build. They stop at the first and last checked target logs. Separate
probes and teardown count toward `elapsed_ns`, which excludes final report
writing. Concurrent clients must overlap. Prepared siblings also need at
least two overlapping engine-reported command intervals when running in
parallel. `copy_mode` describes the build operation; `fork_copy_mode` is
the separate fork, before a prepared build or after a fresh one.
VM intervals include serial exchange, mount, sync and unmount;
overlap does not prove simultaneous compiler execution.

The [process helper](../bench/baseline.py) uses Linux `wait4`. Sum CLI
user and system CPU, including waited children, separately from controller
CPU. Peak RSS is the largest individual command value. The controller's
own high-water mark uses `VmHWM`. Neither measures aggregate memory or guest
utilization. Allocated engine-home blocks after builds, after checks and
after cleanup exclude copied traces and may double-count shared extents.
`retained_bytes` is the final sample, not a disk high-water mark. Keep
command replies and logs private; do not capture the controller environment
or machine inventory.
Each run is one observation. The [synthetic guards](../bench/test_tiny.py)
exercise these boundaries without starting a backend.

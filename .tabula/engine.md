# Engine integration

`ENGINE_REVISION` in the [CLI client](../bench/engine.py) owns the supported
engine commit. Keep the [setup links](../README.md#build-from-clean-clones)
and this [CLI reference](https://github.com/timfewi/sanguis-engine/blob/8902c49533b8faa894a311d3dc7e90c2dd3a06f5/docs/cli-v1.md)
aligned with it. [Tuning](../bench/tune.py) records it as `engine_target`;
the [M3 driver](../bench/measure_m3.py) records it as `reference`. These
are targets, not provenance claims about an arbitrary executable.

## Portable build

The [Linux builder](../bench/build_linux.py) prints the pin with
`--engine-revision`. It archives the commit with replacement objects disabled
and checks the tar commit ID before extraction. It reports the archive and
binary SHA-256 digests. Both release builds use the same tools with separate
[private compiler state](../bench/baseline.py). Ordinary tuning uses literal
commands, never a named recipe. Only the optional benchmark requires the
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
[published recipe](https://github.com/timfewi/sanguis-engine/blob/8902c49533b8faa894a311d3dc7e90c2dd3a06f5/docs/cli-v1.md#optional-shared-builds)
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

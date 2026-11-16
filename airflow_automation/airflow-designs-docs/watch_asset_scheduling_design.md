# The AssetWatcher (all-static-asset) DAG scheduling design

This documents `airflow_automation/airflow_dags/ngt_dags_watch.py` (with the two new triggers in
`airflow_automation/airflow_dags/triggers.py` and the shared `airflow_automation/airflow_dags/_process_tasks.py`): an
event-driven way to schedule the `ngt_calibration_loop` processing logic. What each step does stays in that
Airflow-free library, and the fake OMS/EOS/CMSSW toolchain the original loops' live demo uses exercises the design end
to end, with the scripted scenarios in `scenario-player/scenarios/`.

Its governing principle: **every asset declared statically, driven by `AssetWatcher`s, zero
cron/polling DAGs, no dynamically-named assets.** §1 below introduces the Airflow-3 Asset
machinery it is built out of; §6 covers why the dynamically-named alternative is not on the
table.

For a hands-on walkthrough, run
`./airflow_automation/airflow_demo/airflow_demo.sh play scenario-player/scenarios/basic_ecal_pedestals.yaml --interactive --monitor`.

## 1. Intro: Airflow assets overview

An **`Asset`** in Airflow 3 is a named piece of data or state — "the list of current runs",
"this calibration's new lumisection files". DAGs *produce* assets (a task declares
`outlets=[asset]`) and DAGs *consume* them (`schedule=[asset]` in place of a cron expression).
Every production records an **`AssetEvent`**, and an event on a consumed asset is what makes
Airflow create the consumer's DagRun. That is Airflow's native event-driven alternative to
time-based scheduling: nothing runs on a clock, things run because something changed. (This is
the Airflow-2 `Dataset` under its new name; Airflow 3.0 renamed it and added the machinery
below.)

Airflow 3 additionally lets the *producer* be something other than a task. An **`AssetWatcher`**
attaches a deferrable trigger to an Asset: the trigger runs continuously in the **triggerer**
process, and each `TriggerEvent` it yields becomes an `AssetEvent` on that Asset. External state
(OMS, EOS, a file on disk) can therefore update an asset directly — no DAG, no task and no
DagRun are involved in the watching itself. This design is built entirely out of that: four
static Assets, four watchers, and DAGs that exist only to do work once a watcher says there is
work.

The pieces it uses, verified against the installed Airflow 3.3.1:

| Piece | Import | What it is |
|---|---|---|
| `Asset` | `airflow.sdk.Asset` | A named, **statically declared** (parse-time) unit of data/state. `Asset(name, watchers=[...])`. Four here: `ngt://runs` and `ngt://files/<cal>` ×3. |
| `AssetWatcher` | `airflow.sdk.AssetWatcher` | `AssetWatcher(name: str, trigger: BaseEventTrigger)` — attaches a custom trigger to an Asset. |
| `BaseEventTrigger` | `airflow.triggers.base.BaseEventTrigger` | A `BaseTrigger` subclass marking a trigger as watcher-compatible. Same `async def run() -> AsyncIterator[TriggerEvent]` contract as a normal deferred-task trigger — `RunWatcherTrigger` and `LumisectionFileWatcherTrigger` (§3) are both this. |
| `AssetStateStore` | injected as `self.asset_state_store` on a watcher's trigger | Per-Asset key/value store (AIP-103, Airflow 3.3) writable from a trigger that has no task instance. This design keeps each watcher's record of what it has already emitted there — see §4. |
| Shared-stream triggers | `BaseEventTrigger.shared_stream_key`/`open_shared_stream`/`filter_shared_stream` | Multiple trigger instances (e.g. one per calibration) whose `shared_stream_key()` compares equal share **one** underlying poll loop in the triggerer; each still gets its own filtered `TriggerEvent`s. Not used yet — see §5. |
| `AssetAlias` | `airflow.sdk.definitions.asset.AssetAlias` | Lets a *task* dynamically resolve which concrete asset it just produced, at execution time (via `outlets`). **Not** a watcher mechanism, and the reason per-run assets are not an option — see §6. Unused here. |
| `AssetAny` / `AssetAll` | `airflow.sdk.AssetAny/AssetAll` | Boolean combinators for `schedule=[...]` (OR/AND across several assets). Unused here — each DAG consumes exactly one Asset. |
| `@asset` decorator | `airflow.sdk.asset` | Decorates a materialization function into an Asset plus an auto-generated tiny DAG; also accepts `watchers=`. A convenience layer over the same `Asset(...)`/`AssetWatcher(...)` primitives — unused here, since we want the watcher *without* an auto-materializer DAG. |

The whole pattern, in Airflow's own canonical example
(`airflow/example_dags/example_asset_with_watchers.py`):

```python
single_file_trigger = FileDeleteTrigger(filepath="/tmp/test")
single_file_asset = Asset("example_asset", watchers=[AssetWatcher(name="test_asset_watcher", trigger=single_file_trigger)])

with DAG(dag_id="example_asset_with_watchers", schedule=[single_file_asset, ...], catchup=False):
    ...
```

Three properties of that machinery are what the rest of this document builds on:

- **Watchers are infrastructure, not task state.** They are registered in the metadata DB during
  DAG *parsing* (`AssetWatcherModel`, tied to the same `Trigger` table deferred tasks use) and
  run continuously in the triggerer — **not** tied to any DagRun's lifecycle. This is what lets
  the design avoid a self-retriggering watch loop entirely: the alternative shape, where a
  detector DagRun must trigger a fresh copy of itself to keep watching after each cycle, needs
  per-cycle DAG-run bookkeeping (a cycle counter in the `run_id`, an unbounded chain of DagRuns,
  and a silent stall if any link in it fails). A watcher's trigger is instead simply restarted by
  the triggerer after it yields, with no DAG-run-level bookkeeping at all. Its flip sides are two
  of §5's caveats: that restart is also a re-yield window, and a watcher only runs while its
  consuming DAG is unpaused.
- **A trigger's payload reaches the consumer verbatim.** `Trigger.submit_event`
  (`airflow/models/trigger.py`) calls `AssetManager.register_asset_change(extra={"from_trigger":
  True, "payload": event.payload}, ...)`, so whatever dict a watcher's `TriggerEvent(...)`
  carries becomes `AssetEvent.extra["payload"]` unchanged. That is how `{"run_number": N,
  "file": f}` gets from `LumisectionFileWatcherTrigger` to `ngt_watch_process_<cal>` without any
  serialization of our own.
- **Consumers read it from the task context.** `Context.triggering_asset_events:
  Mapping[str, Collection[AssetEvent]]` — a task in a DAG scheduled on `schedule=[some_asset]`
  reads `context["triggering_asset_events"]` for the `AssetEvent`(s) that fired it, each
  carrying `.extra["payload"]`. Live, that mapping is keyed by the `Asset` object rather than by
  a bare string despite the type hint, which is why
  `_process_tasks.run_and_file_from_context` iterates its *values* instead of looking a key up.

```mermaid
sequenceDiagram
    participant OMS as OMS (fake)
    participant TRG as triggerer<br/>(a watcher's trigger, e.g. RunWatcherTrigger)
    participant AST as Asset (static)
    participant DAG as consumer DAG<br/>(schedule=[asset])

    Note over TRG: registered at DAG-parse time,<br/>runs continuously -- no DagRun needed
    loop poll
        TRG->>OMS: check for a new run
    end
    TRG-->>AST: TriggerEvent({"run_number": ...}) -> AssetEvent(extra={"payload": {...}})
    AST->>DAG: trigger DagRun
    DAG->>DAG: read context["triggering_asset_events"][asset][0].extra["payload"]
    Note over TRG: trigger returns; triggerer restarts it<br/>and it keeps watching
```

## 2. At a glance

| | `ngt_dags_watch.py` |
|---|---|
| Run discovery | `AssetWatcher` on `Asset("ngt://runs")` — a `BaseEventTrigger` in the triggerer, **no cron DAG** |
| File discovery | `AssetWatcher` on `Asset("ngt://files/<cal>")` ×3 — **no DagRun exists while idle** |
| Assets | **4, all static**, all with watchers: `ngt://runs`, `ngt://files/{sistripbad,ecalpedestals,beamspot}` |
| Hand-offs | **Asset events only** — no `trigger_dag_run`, no REST call from task code |
| DAG count | **4** (1 primer + 3 process) |
| Cron DAGs | **0** |
| Dedup state | **`AssetStateStore`** watermark on each Asset (+ `step2`'s `allLSProcessed.log`) |
| Extra process | `triggerer` (hosts the watchers) |

## 3. The four DAGs + four watchers

```mermaid
flowchart TB
    OMS[("OMS (fake)")]
    subgraph TRG["airflow triggerer  (runs the 4 watchers while ngt_watch_* is unpaused)"]
      RW["RunWatcherTrigger\n(BaseEventTrigger)"]
      FW1["LumisectionFileWatcherTrigger\nSiStripBad"]
      FW2["LumisectionFileWatcherTrigger\nEcalPedestals"]
      FW3["LumisectionFileWatcherTrigger\nBeamSpot"]
    end
    RUNS(["Asset  ngt://runs\n(static, watchers=[RunWatcher])"])
    F2(["Asset  ngt://files/ecalpedestals\n(static, watchers=[FileWatcher])"])

    OMS -- poll --> RW
    RW -- "new run N\n(one event per run)" --> RUNS
    RUNS -- "schedule=[ngt://runs]" --> PRIMER["ngt_watch_run_primer\ntask: step2.prime_run(cal, N) x3\n-> DATA/<cal>/run<N>/runStart.log"]
    PRIMER -. "disk state:\nactive run dir per calibration" .-> FW2
    OMS -- poll --> FW2
    FW2 -- "new file\n(one event PER file)" --> F2
    F2 -- "schedule=[ngt://files/ecalpedestals]" --> P2["ngt_watch_process_ecalpedestals\nstep2_express >> step3_alca >> step4_harvest >> step4_upload"]
```

(`ngt://files/sistripbad` / `ngt://files/beamspot` and `ngt_watch_process_{sistripbad,beamspot}`
are identical, each wired to their own calibration's file asset.)

### `Asset("ngt://runs")` + `RunWatcherTrigger`

Registered on `ngt_watch_run_primer`'s `schedule=[Asset("ngt://runs", watchers=[AssetWatcher(...)])]`.
While that DAG is unpaused, the triggerer runs `RunWatcherTrigger.run()` continuously:

- polls `oms.find_new_run(...)` — **calibration-agnostic**: `filltype: "PROTONS"` and
  `l1hltmode: "collisions2026"` are identical across all three calibration YAMLs, so one query
  (using the first calibration's config, with the lowest `minLsToProcess` of the three) covers
  every calibration. It is `oms.find_new_run` (pure query, **no side effects**): latching is the
  primer's job.
- on a genuinely-new run it yields `TriggerEvent({"run_number": N, "run_start_time": ..., "ended":
  ..., "last_ls": ...})`, everything the primer needs, which updates `Asset("ngt://runs")` and
  triggers `ngt_watch_run_primer`. It then `return`s; the triggerer auto-restarts it (§1;
  confirmed live against Airflow 3.3.1).
- **dedup**: already-yielded run numbers are held in this Asset's `AssetStateStore` under
  `seen_runs` (see §4), and the search passes over them (`oms.find_new_run(skip=...)`) as it does
  a run the first calibration has a working dir for. It has to: the first calibration may not
  latch a run another takes, and the search would otherwise return that run on every poll.
- **OMS outages**: `oms.find_new_run` raises on a connection error, timeout or HTTP error (unlike
  the other OMS helpers, which fall back to a safe default), and `run()` catches that rather than
  letting the trigger die: it logs the first failed poll with its traceback, keeps polling at
  `poll_interval`, and logs how many polls failed once OMS answers again. A trigger that raises is
  restarted by the triggerer straight away (confirmed live against Airflow 3.3.1), so without the
  guard an outage was a restart loop querying OMS every couple of seconds, with two error lines
  ("Trigger ID 2 exited with error ...", "... Dependent tasks will be failed") per attempt.

### `ngt_watch_run_primer` — `schedule=[Asset("ngt://runs")]`

One task, `prime_run`: latches each of the three calibrations onto the run the event names
(`step2.prime_run`, idempotent), which creates `DATA_BASE_PATH/<cal>/run<N>/` + `runStart.log`,
unless the run had already ended with fewer lumisections than that calibration's
`minLsToProcess`. It asks OMS nothing, so an OMS outage can't lose the run between the watcher
announcing it and the primer latching it. It is still retried (`_process_tasks.PRIME_RETRY_KWARGS`:
5 retries, 30 s doubling): the watcher has marked the run seen and won't announce it again.

This is the answer to "a run-asset update *starts* per-calibration file watching": an
`AssetWatcher` cannot be spawned by an event — it is registered at DAG-parse time and runs from
then on. The file watchers are therefore **always running**; they are just *idle* until a run
directory appears on disk for them to act on. `prime_run` creating those directories is what
sets them to work. (Disk is the shared signal because that is already `step2`'s model —
`build_run_context` reads `runStart.log`, `runEnd.log` is the run-end sentinel — and because a
file watcher's `AssetStateStore` is scoped to `ngt://files/<cal>`, so it cannot read
`ngt://runs`'s state anyway.)

### `Asset("ngt://files/<cal>")` + `LumisectionFileWatcherTrigger` (×3)

Registered on each `ngt_watch_process_<cal>`'s `schedule=`. `run()` loops:

1. **find the active run**: newest `DATA_BASE_PATH/<cal>/run*/` with `runStart.log` and no
   `runEnd.log`. If none → sleep, loop (this is the "idle until primed" state).
2. `step2.check_ls_for_processing(step2.build_run_context(<cal>, N))`.
3. `action in ("batch", "final")` → of the files in `ls_to_process` not already processed
   (`step2.load_already_processed`) and not already handed out (`AssetStateStore` `emitted_run<N>`),
   **exactly one** — the lexicographically first — is added to the watermark and yielded as
   `TriggerEvent({"run_number": N, "file": f, "lumisections": [...]})`, then `run()` returns (the
   lumisections are for the UI: a real file's name doesn't say). The triggerer auto-restarts
   the watcher and the next scan (one `poll_interval` later) hands out the next file. Yielding
   several at once is wrong: Airflow **coalesces asset events a watcher emits in the same instant
   into a single triggered DagRun**, so all but one file would be lost (found live). On `final` with nothing
   left to hand out it writes `runEnd.log` (`step2.finalize_cycle`, `job_spec=None`), drops the
   `emitted_run<N>` watermark, and returns → restarts → step 1 finds no active run → idle.
4. run OMS-ended for `run_end_grace_seconds` with nothing new (this trigger's own check, same as
   grace period) → write `runEnd.log`, return, idle.
5. otherwise sleep, loop.

### `ngt_watch_process_<cal>` — `schedule=[Asset("ngt://files/<cal>")]` (×3)

`step2_express >> step3_alca >> step4_harvest >> step4_upload`, one input file end to end;
Step 4 harvests/uploads every ALCARECO file accumulated for the run so far (`step4.py`'s own
behaviour). What each task does is one step of the library's `ngt_calibration_loop/run_step.py`,
called through `_process_tasks.make_step_callable`, which reads `(run_number, file)` via
`_process_tasks.run_and_file_from_context(context)` — from the triggering Asset event's `extra`,
or from `dag_run.conf` for a deliberate manual re-run. `step2_express` additionally skips a file
already in `allLSProcessed.log` (an Asset-triggered DagRun has no deterministic `run_id` for
Airflow to reject a duplicate of — see §5). A step hands the next its result through a file in the run's
working directory (`.ngt-results/`), not XCom, so a step can also run outside Airflow. "Nothing to do"
there becomes the task's skip.

Where the deployment gives a pod template (`NGT_STEP_POD_TEMPLATE`, the multi-pod chart's
`values-step-pods.yaml`), steps 2 and 3 and the harvest each run in a pod of their own, built from
it by a `KubernetesPodOperator`: `python3 -m ngt_calibration_loop.run_step <step> ...`, in another
image if the template names one, such as a CMSSW one. Its exit code 99, nothing to do, is the
task's skip. The upload stays a Python task. Harvests run one at a time per calibration
(`max_active_tis_per_dag=1`): two over the same Step 3 outputs share a job directory.

## 4. `AssetStateStore` — what the watchers remember between restarts

A watcher's trigger has no task instance, so the per-task memory Airflow normally offers — XCom,
task state — is not available to it, and it is restarted every time it yields an event (§1).
Without somewhere outside itself to record what it has already handed out, it would re-emit the
same run, or the same file, after every restart.

`AssetStateStore` (AIP-103, Airflow 3.3) is a key/value store **scoped to an Asset identity**
(table `asset_state_store`, `(asset_id, key) → JSON`). It is the sanctioned replacement for
"keep a watermark in an Airflow Variable", and its model docstring explicitly supports writes
from watchers (`BaseEventTrigger`) that have no task instance. It survives triggerer restarts
and DAG-run cleanup, and is removed with the Asset via `ON DELETE CASCADE`. Public REST API
`/api/v2/assets/{id}/state-store`; no CLI.

This design uses it for exactly the two things the watchers need to remember across restarts:

| Asset | key | value |
|---|---|---|
| `ngt://runs` | `seen_runs` | list of run numbers `RunWatcherTrigger` has already emitted |
| `ngt://files/<cal>` | `emitted_run<N>` | list of file paths that calibration's file watcher has already emitted for run `N` (deleted when the run finalizes) |

Keeping the watermarks **on the static assets themselves** matches the "everything static"
spirit of the design, and `./airflow_automation/airflow_demo/airflow_demo.sh reset-watch` deleting the Asset rows clears the
watermarks for free (CASCADE). The triggerer injects `self.asset_state_store`
(`triggerer_job_runner.py`) scoped to the trigger's watched assets; the triggers access it with
`self.asset_state_store[Asset(name=…, uri=…)].get/set/delete(…)`.

**Fallback.** If `self.asset_state_store` is not injected (older Airflow, or a name mismatch),
the triggers fall back to a plain on-disk log — `DATA_BASE_PATH/_ngt_watch_runs_seen.log` for
the run watcher, `<working_dir>/_ngt_watch_emitted.log` for a file watcher — same semantics.

## 5. Costs / caveats

- **One event per `run()` invocation (mandatory).** Airflow coalesces asset events a watcher
  emits in the same instant into a single triggered DagRun, so `LumisectionFileWatcherTrigger`
  yields at most one file then returns (§3). Consequence: back-to-back files are handed out one
  `poll_interval` apart, not instantly. Found live — before the fix, a poll that saw two new
  files at once processed one and permanently lost the other (and then looped forever on it,
  never writing `runEnd.log`).
- **The process DAGs never reach `max_active_runs` (mandatory: 1000).** At its limit an
  asset-triggered DAG is deferred, and when it's next due Airflow 3.3.1 creates one run for the
  events up to its queue entry's time, then deletes the entry: events that came during the deferral
  are never consumed. Found live on daq-dev (2026-11-15): 14 real files, one per lumisection, kept
  10 runs open (their harvests run one at a time), and the last 3 files got no run. The scheduler's
  `parallelism` and each DAG's `max_active_tasks` bound what runs at once instead.
- **Triggerer-restart re-yield window.** A watcher trigger restarts after each yield (or on
  triggerer restart). Between a file being yielded and `ngt_watch_process_<cal>`'s `step2_express`
  appending it to `allLSProcessed.log`, a restarted file watcher could re-yield it — and
  an Asset-triggered DagRun has no deterministic `run_id`, so Airflow would create a second
  `asset_triggered__…` DagRun. Two guards: the `AssetStateStore` `emitted_run<N>` watermark
  (persisted immediately, before the yield) and `step2_express`'s skip-if-already-processed.
- **`runEnd.log` written by a trigger.** The file watcher calls `step2.finalize_cycle` as a side
  effect (like std-lib `FileDeleteTrigger` `unlink`s its file). Per-calibration.
- **One run-discovery path at a time.** The original loops latch runs through the same on-disk
  `DATA/<cal>/run<N>/` working-dir dedup, so they and this design, against one
  `$NGT_DEV_HOME`, race. The
  same dedup is why replaying a scenario needs `reset-scenario` first -- a run's working dir, or
  its number in `seen_runs`, makes the watchers skip it; `airflow_demo.sh play` warns when it
  finds either -- or `--auto-numbering`, which plays it as runs this `$NGT_DEV_HOME` hasn't seen.
- **Watchers only run while their consuming DAG is unpaused** (`dag_processing/collection.py`).
  Pausing `ngt_watch_*` stops all four watchers — which is also how you "leave it paused".
- **Cold start.** A `schedule=[Asset(…)]` DAG is not schedulable until the asset first has an
  event; the run watcher produces the first `ngt://runs` event itself once unpaused, so a normal
  deploy just works.
- **No `shared_stream_key` fan-out** yet — the three file watchers + run watcher each run their
  own OMS/EOS poll loop. `BaseEventTrigger.shared_stream_key` / `open_shared_stream` /
  `filter_shared_stream` could collapse them to one shared poll; noted as a follow-up.

## 6. Comment on alternative designs: why per-run Assets aren't a viable approach

An alternative design allowing for better tracking of the state of a given LHC run in the UI
could be "one Asset per run" — `Asset(f"ngt://run/{N}")`, watched by a trigger that knows only
about run `N`, consumed by a process DAG scheduled on exactly that run. It is not expressible in
Airflow 3, and that constraint is what gives this design its shape. Each single run is better
expressed as an `AssetEvent`, with its number stored in the `payload`, rather than as an `Asset`
named with the run.

- **Assets must be declared statically, at DAG-parse time.** `AssetWatcher` takes one concrete
  `Asset` object, not a dynamically-named one, and a DAG's `schedule=[...]` list is likewise
  fixed when the file is parsed. Run numbers are unbounded and not known ahead of time, so "one
  Asset per run" is not representable the way "one Asset per calibration" is — even if a run
  asset could somehow be minted mid-flight, no DAG would be scheduled on it. ("One Asset per
  file instance" fails the same way, more so.)
- **`AssetAlias` is not the escape hatch it looks like.** It advertises dynamic resolution, but
  its docstring is explicit about the direction: it lets a *task* declare, at execution time,
  which concrete asset it just produced via `outlets`. It is a producer-side naming mechanism —
  it cannot attach a watcher trigger to a dynamically-named thing, and it only resolves from
  inside a running task, which is precisely what this design deliberately does not have while
  idle.

So the constraint is on per-run **watching**, not on per-run **work**: dispatching one DagRun per
`(run, file)` is fine, and `ngt_watch_process_<cal>` does exactly that, one asset event at a
time. Everything
per-run in this design is therefore carried *around* the asset identity rather than in it:

- **Calibration is the asset key** — fixed, small, parse-time-known — and there are exactly four
  assets forever, whatever the LHC does.
- **`run_number` and `file` travel as event payload**, not as identity:
  `TriggerEvent({"run_number": N, "file": f, "lumisections": [...]})` → `AssetEvent.extra["payload"]`
  (§1), read back by `_process_tasks.run_and_file_from_context`, and shown with each DAG run's
  triggering event in the UI.
- **Per-run state is a per-run *key* in a static Asset's `AssetStateStore`** (`emitted_run<N>`,
  §4), deleted when the run finalizes — instead of a per-run asset that would have to be
  garbage-collected.
- **The on-disk run directory is what tells a file watcher which run is active** (`prime_run`,
  §3). A watcher cannot be handed a run number by an event, because it is not *started* by one —
  it was already running before the run existed.

The cost of routing run identity through payload and disk rather than asset identity is §5's
re-yield window: with no per-run asset and no deterministic `run_id`, nothing at
the Airflow level rejects a duplicate, so the `emitted_run<N>` watermark and `step2_express`'s
skip-if-already-processed carry that weight instead.

## 7. Testing

`tests/airflow-ngt/test_dags_watch.py` — DagBag wiring (every DAG parses; each watch DAG is
`AssetTriggeredTimetable`, no cron), and the
triggers' async `run()` driven to completion with an in-memory fake `AssetStateStore` —
`RunWatcherTrigger` yields for a new run / skips a seen run / falls back to disk with no store /
keeps polling through an OMS outage and announces the run once OMS answers again;
`LumisectionFileWatcherTrigger` yields one event per new file, skips emitted files, finalizes on
`check_ls_for_processing` `final` or the OMS run-end grace, stays idle with no run dir. Plus
`prime_run` (latches all three from the event alone, idempotent, leaves out a calibration an ended
run is too short for) and `run_and_file_from_context` (conf and Asset-event shapes). Run:
`pytest tests/airflow-ngt/test_dags_watch.py`.

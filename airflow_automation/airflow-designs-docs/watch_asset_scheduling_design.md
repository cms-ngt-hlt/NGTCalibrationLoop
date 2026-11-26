# The AssetWatcher (all-static-asset) DAG scheduling design

This documents `airflow_automation/airflow_dags/ngt_dags_watch.py` (with the three triggers in
`airflow_automation/airflow_dags/triggers.py` and the shared `airflow_automation/airflow_dags/_process_tasks.py`): an
event-driven way to schedule the `ngt_calibration_loop` processing logic. What each step does stays in that
Airflow-free library, and so does what Step 4 harvests when (`harvest_plan.py`, §4). The fake OMS/EOS/CMSSW toolchain
the original loops' live demo uses exercises the design end to end, with the scripted scenarios in
`scenario-player/scenarios/`.

Its governing principle: **every asset declared statically, driven by `AssetWatcher`s, zero
cron/polling DAGs, no dynamically-named assets.** §1 below introduces the Airflow-3 Asset
machinery it is built out of; §7 covers why the dynamically-named alternative is not on the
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
DagRun are involved in the watching itself. This design is built entirely out of that: 13
static Assets, 7 of them with watchers, and DAGs that exist only to do work once a watcher, or
another DAG's task, says there is work.

The pieces it uses, verified against Airflow 3.4.0, which this repo targets, and 3.3.1, which the DAGs
also run on, without 3.4's batching and rate limit (§4):

| Piece | Import | What it is |
|---|---|---|
| `Asset` | `airflow.sdk.Asset` | A named, **statically declared** (parse-time) unit of data/state. `Asset(name, watchers=[...])`. 13 here: `ngt://runs`, and per calibration `ngt://files/<cal>`, `ngt://alcaprompt/<cal>`, `ngt://run-ends/<cal>` and `ngt://payloads/<cal>`. |
| `AssetWatcher` | `airflow.sdk.AssetWatcher` | `AssetWatcher(name: str, trigger: BaseEventTrigger)` — attaches a custom trigger to an Asset. |
| `BaseEventTrigger` | `airflow.triggers.base.BaseEventTrigger` | A `BaseTrigger` subclass marking a trigger as watcher-compatible. Same `async def run() -> AsyncIterator[TriggerEvent]` contract as a normal deferred-task trigger — `RunWatcherTrigger`, `LumisectionFileWatcherTrigger` and `RunEndWatcherTrigger` (§3) are all this. |
| `AssetStateStore` | injected as `self.asset_state_store` on a watcher's trigger | Per-Asset key/value store (AIP-103, Airflow 3.3) writable from a trigger that has no task instance. This design keeps each watcher's record of what it has already emitted there — see §5. |
| Shared-stream triggers | `BaseEventTrigger.shared_stream_key`/`open_shared_stream`/`filter_shared_stream` | Multiple trigger instances (e.g. one per calibration) whose `shared_stream_key()` compares equal share **one** underlying poll loop in the triggerer; each still gets its own filtered `TriggerEvent`s. Not used yet — see §6. |
| `AssetAlias` | `airflow.sdk.definitions.asset.AssetAlias` | Lets a *task* dynamically resolve which concrete asset it just produced, at execution time (via `outlets`). **Not** a watcher mechanism, and the reason per-run assets are not an option — see §7. Unused here. |
| `AssetAny` / `AssetAll` | `airflow.sdk.AssetAny/AssetAll` | Boolean combinators for `schedule=[...]` (OR/AND across several assets). The harvest DAGs' schedule is an `AssetAny`: a run when either of its two Assets has an event (§3). |
| `outlet_events` | the task context's `outlet_events[asset].extra` | What a task puts in the `extra` of the event its outlet Asset gets when it succeeds; a skipped task records no event. The process DAGs' `announce` and the harvest DAGs' `harvest` (§3). |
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
  of §6's caveats: that restart is also a re-yield window, and a watcher only runs while its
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
| Run ends | `AssetWatcher` on `Asset("ngt://run-ends/<cal>")` ×3, one event per run's `runEnd.log` |
| Assets | **13, all static**: 7 with watchers (`ngt://runs`, `ngt://files/<cal>` ×3, `ngt://run-ends/<cal>` ×3), 6 fed by tasks (`ngt://alcaprompt/<cal>` ×3, `ngt://payloads/<cal>` ×3) |
| Hand-offs | **Asset events only**, from watchers and tasks' outlets — no `trigger_dag_run`, no REST call from task code |
| DAG count | **10** (1 primer + 3 process + 3 harvest + 3 upload) |
| Harvests | Per calibration, windows of lumisections planned from what's on disk (§4), `harvest.max_parallel_harvest_plans` harvest DAG runs at once (1 by default) |
| Uploads | Per calibration, an upload DAG woken by each harvest as it ends, deciding per IOV (§4) |
| Cron DAGs | **0**: the harvest and upload DAGs also wake on a timer, to retry what an earlier run left (§4) |
| Dedup state | **`AssetStateStore`** watermark on each watched Asset (+ `step2`'s `allLSProcessed.log`); the harvest planner's records beside each harvest |
| Extra process | `triggerer` (hosts the watchers) |

## 3. The ten DAGs + seven watchers

```mermaid
flowchart TB
    OMS[("OMS (fake)")]
    subgraph TRG["airflow triggerer  (runs the 7 watchers while ngt_watch_* is unpaused)"]
      RW["RunWatcherTrigger\n(BaseEventTrigger)"]
      FW2["LumisectionFileWatcherTrigger\nEcalPedestals (one per calibration)"]
      EW2["RunEndWatcherTrigger\nEcalPedestals (one per calibration)"]
    end
    RUNS(["Asset  ngt://runs\n(static, watchers=[RunWatcher])"])
    F2(["Asset  ngt://files/ecalpedestals\n(static, watchers=[FileWatcher])"])
    A2(["Asset  ngt://alcaprompt/ecalpedestals\n(static, from announce)"])
    E2(["Asset  ngt://run-ends/ecalpedestals\n(static, watchers=[RunEndWatcher])"])
    PL2(["Asset  ngt://payloads/ecalpedestals\n(static, from each harvest)"])

    OMS -- poll --> RW
    RW -- "new run N\n(one event per run)" --> RUNS
    RUNS -- "schedule=[ngt://runs]" --> PRIMER["ngt_watch_run_primer\ntask: step2.prime_run(cal, N) x3\n-> DATA/<cal>/run<N>/runStart.log"]
    PRIMER -. "disk state:\nactive run dir per calibration" .-> FW2
    OMS -- poll --> FW2
    FW2 -- "new file\n(one event PER file)" --> F2
    F2 -- "schedule=[ngt://files/ecalpedestals]" --> P2["ngt_watch_process_ecalpedestals\nstep2_express >> step3_alca >> announce"]
    P2 -- "announce: the file's pass is over" --> A2
    FW2 -. "disk state:\nrunEnd.log, saying why" .-> EW2
    EW2 -- "run N ended\n(one event per run)" --> E2
    A2 -- "AssetAny (+ a timer)" --> H2["ngt_watch_harvest_ecalpedestals (harvest.max_parallel_harvest_plans at once)\nplan_harvests >> harvest (mapped) >> close_runs"]
    E2 -- "AssetAny (+ a timer)" --> H2
    H2 -- "each harvest, once done" --> PL2
    PL2 -- "schedule (+ a timer)" --> U2["ngt_watch_upload_ecalpedestals (one run at a time)\nplan_uploads >> upload (mapped) >> close_runs"]
```

(The SiStripBad and BeamSpot watchers, Assets and DAGs are identical, each wired to their own
calibration's.)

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
  `seen_runs` (see §5), and the search passes over them (`oms.find_new_run(skip=...)`) as it does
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
   **exactly one** — the lexicographically first — is noted in the run's handed-out log
   (`harvest_plan.record_handed_out`, for the harvest planner, §4), added to the watermark and yielded as
   `TriggerEvent({"run_number": N, "file": f, "lumisections": [...]})`, then `run()` returns (the
   lumisections are for the UI: a real file's name doesn't say). The triggerer auto-restarts
   the watcher and the next scan (one `poll_interval` later) hands out the next file. Yielding
   several at once is wrong: Airflow **coalesces asset events a watcher emits in the same instant
   into a single triggered DagRun**, so all but one file would be lost (found live). On `final` with nothing
   left to hand out it writes `runEnd.log` (`step2.mark_run_ended`, reason `files_caught_up`, or
   `latch_time_expired` once `maxLatchTimeHours` is up), drops the `emitted_run<N>` watermark, and
   returns → restarts → step 1 finds no active run → idle.
4. run OMS-ended for `run_end_grace_seconds` with nothing new (this trigger's own check, same as
   grace period) → write `runEnd.log` (reason `end_grace_expired`), return, idle.
5. otherwise sleep, loop.

`runEnd.log` is one JSON object: the reason, when, and what's known of the run's end without asking
OMS again — how many files were handed out, and OMS's end time and last LS where the decision asked
OMS. The harvest planner takes OMS's last LS as the run's, or else the highest LS handed out;
everything else only tests that the file exists.

### `ngt_watch_process_<cal>` — `schedule=[Asset("ngt://files/<cal>")]` (×3)

`step2_express >> step3_alca >> announce`, one input file through Steps 2 and 3. What each step task
does is one step of the library's `ngt_calibration_loop/run_step.py`,
called through `_process_tasks.make_step_callable`, which reads `(run_number, file)` via
`_process_tasks.run_and_file_from_context(context)` — from the triggering Asset event's `extra`,
or from `dag_run.conf` for a deliberate manual re-run. `step2_express` additionally skips a file
already in `allLSProcessed.log` (an Asset-triggered DagRun has no deterministic `run_id` for
Airflow to reject a duplicate of — see §6). A step hands the next its result through a file in the run's
working directory (`.ngt-results/`), not XCom, so a step can also run outside Airflow. "Nothing to do"
there becomes the task's skip.

`announce` runs whatever Steps 2 and 3 did (`trigger_rule="all_done"`). It marks the file's pass over
(`run_step.mark_file_done`), as `ok`, `skipped` or `failed` after Step 3's state, which it asks
through the Task SDK's `get_task_states` (task code can't query the database). Until then the harvest
planner counts the file in flight, and its run as not over. Its outlet event on
`ngt://alcaprompt/<cal>`, `{run, file, status, lumisections}`, wakes the calibration's harvest DAG.

Where the deployment gives a pod template (`NGT_STEP_POD_TEMPLATE`, the multi-pod chart's
`values-step-pods.yaml`), steps 2 and 3 each run in a pod of their own, and so do the harvest DAG's
harvests, built from it by a `KubernetesPodOperator`: `python3 -m ngt_calibration_loop.run_step
<step> ...`, in another image if the template names one, such as a CMSSW one. Its exit code 99,
nothing to do, is the task's skip. `announce`, the harvest DAG's other tasks and the upload DAG's
stay Python tasks.

### `Asset("ngt://run-ends/<cal>")` + `RunEndWatcherTrigger` (×3)

Registered on each `ngt_watch_harvest_<cal>`'s `schedule=`. It polls
`DATA_BASE_PATH/<cal>/run*/runEnd.log` and, for one run it hasn't announced yet, yields
`TriggerEvent({"run_number": N, **what runEnd.log says})` (`{"run_number": N}` for an empty one), then
returns, like the file watcher. The runs announced are in its Asset's `AssetStateStore`
(`announced_runs`, §5).

It is the harvest DAG's wake-up for a run's end, which no file event may follow. A trigger of its own,
rather than one more event from the file watcher, because **a watcher's event goes to every Asset its
trigger is attached to** (`Trigger.submit_event`): the file watcher can't send its run's end to a
second Asset. Announcing a run again, after its watermark was reset, is harmless: the planner reads
the disk, and a closed run plans nothing.

### `ngt_watch_harvest_<cal>` — `schedule=AssetAny(ngt://alcaprompt/<cal>, ngt://run-ends/<cal>)`, and a timer (×3)

`plan_harvests >> harvest >> close_runs`, `harvest.max_parallel_harvest_plans` runs at once (1 by default):
Step 4's harvests for the calibration's runs, each announced on `ngt://payloads/<cal>` as soon as it
ends. §4.

### `ngt_watch_upload_<cal>` — `schedule=Asset(ngt://payloads/<cal>)`, and a timer (×3)

`plan_uploads >> upload >> close_runs`, one run at a time: the calibration's uploads, decided per
IOV over every payload still to upload. §4.

## 4. Harvest windows and uploads

A harvest DAG run plans from what's on disk, never from the events that woke it, and so does an
upload DAG run: the events are only the wake-up. All of the rules are the library's,
`ngt_calibration_loop/harvest_plan.py`, whose module docstring has them in full; each task is a thin
wrapper.

**The policy** is the calibration's YAML, `step_4_config.harvest` and `step_4_config.upload`. The
harvest defaults, which BeamSpot's YAML spells out, keep the per-file Step 4's intent: the whole run
so far, whenever something new is there, never the same files twice, and once more at the run's
end. Each payload is uploaded by default at the last LS it holds; BeamSpot, whose harvester writes
its own IOVs, says `iov: run`. EcalPedestals and SiStripBad harvest the whole run every 10 LS
instead, and upload it at the last LS harvested minus 5.

| Key | What it says |
|---|---|
| `harvest.window_range` | What a window covers: `from_run_start`, the whole run so far; `{last_ls: N}`, its last N LS |
| `harvest.harvest_interval` | How far each window's end moves on, in `unit`s (`ls`, or `processed_ls`: LS with data): rolling, a backlog in full tiles of `max`, and the rest, if it's at least `min`, in one more window ending at the newest LS, else waiting; with no `max`, one window to the newest LS once it's `min` on. `grid: true`: windows on a fixed grid every `min` LS from the run's first |
| `harvest.min_available_percent` | Thresholds: each entry harvests a window again once that share of its LS is available |
| `harvest.run_end_window` | Once the run is over, a last window ending at its last LS, whatever the grid or interval |
| `harvest.trigger_hook` | A `module:function` that can veto a window the rules say is due (`harvest_hooks.py`): the one place for a calibration's own logic |
| `harvest.max_parallel_harvest_jobs` | Harvests at once, across the DAG's runs: the mapped `harvest`'s `max_active_tis_per_dag`, read when the DAG is parsed |
| `harvest.max_parallel_harvest_plans` | Harvest DAG runs at once, 1 by default: above 1, a run plans and harvests while an earlier one still harvests (below) |
| `harvest.min_period_seconds` | At most one harvest DAG run per period, with Airflow 3.4, in place of its timer (below) |
| `upload.iov`, `upload.since_offset` | `last_harvested_ls`, the default: since = `run << 32` \| the last LS its files hold minus `since_offset`, and sinces only move forward; `first_harvested_ls`: one per window start, since = `run << 32` \| its first LS minus `since_offset`; `run`: one IOV per run, since = the run (BeamSpot's) |
| `upload.min_period_seconds` | At most one upload DAG run per period, with Airflow 3.4, in place of its timer (below) |

**The harvest DAG's tasks:**
- `plan_harvests` plans each open run of the calibration and records each batch's `batch.json` in its
  harvest job directory, named after its files, with the DAG run that planned it. A backlog becomes
  several batches at once. It returns the mapped `harvest`'s arguments, `[]` if there's nothing to
  harvest. Plans are one at a time (`max_active_tis_per_dag=1`), however many runs are going.
- `harvest` runs `run_step.harvest_batch` per batch, up to `max_parallel_harvest_jobs` at once, each in its own
  job directory. Its `result.json` says what it made: a payload, or none if the harvester found too
  little, which is an outcome, not a failure. As soon as it's done, its outlet's event on
  `ngt://payloads/<cal>`, `{run, window, job_dir, lumisections, sha256, payload}` (without the extra
  from a pod), wakes the upload DAG: an upload never waits for the run's other harvests.
- `close_runs` (`all_done`) closes the runs that are over for good, so that no later run plans them:
  here a run with nothing to upload, in the upload DAG the others.
- `report_failures` (`one_failed`), beside it, runs only once a harvest failed, and fails, so that the
  DAG run shows failed: a DAG run's state is its leaves', and `close_runs` runs whatever came before
  (Airflow's "watcher" pattern). Otherwise it's skipped.

**The upload DAG's tasks**, one run at a time:
- `plan_uploads` goes through every payload of the calibration's open runs still to upload, by the
  rule below, and returns one `upload` per IOV that has one to go, in ascending order of IOV: the
  payloads whose events woke the run, those before them, and one whose upload failed in an earlier
  run.
- `upload` runs `run_step.upload_batch` per payload, one at a time, in that order, with
  `UPLOAD_RETRY_KWARGS`.
- `close_runs` and `report_failures`, as in the harvest DAG.

**The upload rule** (`plan_uploads`, in full in `harvest_plan.py`'s docstring). A run's payloads
still to upload are walked by IOV, oldest first, and one is skipped if it's behind the payload of the
closest IOV at or before its own (marked, or uploaded): fewer LS, or a window ending earlier. So an
80% harvest that finishes after the 100% one goes nowhere, and a partial window after a complete one
waits for its complete harvest. `upload_batch` asks again just before the upload command, so a
retried upload that a newer payload overtook uploads nothing. Each harvest records `result.json`, and
each upload `uploaded.json`, in its job directory, and once there they're returned rather than run
again, so a retry after its pod finished does nothing twice.

**Several harvest DAG runs at once** (`harvest.max_parallel_harvest_plans` above 1). A run plans and harvests
while an earlier one still harvests, so a harvest that fails or hangs holds back only its own DAG run.
Plans stay one at a time, each from what the last one left, and a batch still without its result is
left to the run that planned it while that run is going: `plan_harvests` asks Airflow, through the
Task SDK's `get_dagrun_state`. Once that run is over, the batch's harvest failed, or never started.
It's planned again, the same batch, until `MAX_ATTEMPTS` (8) harvests of it have started
(`started.json`): a batch planned but never started isn't charged for it.

**The timer.** The harvest and upload DAGs also wake every `RETRY_MINUTES` (30, `NGT_RETRY_MINUTES`;
0: none), to retry what an earlier run of theirs left: a harvest or an upload that failed, or a run
whose files in flight timed out, which makes it final without an event. After a run's end, no event
may come for hours. A run with nothing to do plans nothing, in seconds. No DAG runs on a timer
alone, and a calibration with `min_period_seconds` has none (below).

**Why the disk, not the events.** A file's Step 3 output and its done marker are on disk before its
`announce` event, a run's `runEnd.log` before its run-end event, and a harvest's `result.json` before
its payload event, so a planner that starts after an event sees what it announced, and more. On 3.4
the events that come during a run all go to the next one; on 3.3.1 they wake at most one more run,
and some wake none (§6), which loses nothing here either. A harvest is also cumulative, needing every
output of the window, which the events since the last harvest aren't.

**An outage of the conditions DB** holds only the upload DAG, in its upload's retries (5, from a
minute, doubling: 31-62 minutes in all), while the harvests go on; when it's back, each IOV's newest
payload is there already. Once the upload task gives up, the next upload DAG run tries again, one a
payload's event wakes or the timer. Each failed upload is counted (`upload_failures.json`), a hung one
too, and after `MAX_UPLOAD_FAILURES`
(10, two upload DAG runs' worth) the payload is given up, with a warning, so that one the conditions
DB keeps refusing holds neither every later upload DAG run up nor its run open. Given up, it's
neither uploaded nor anyone's reference: the best of the others goes instead.

**With Airflow 3.4** (`_asset_schedule` and `_retrying_schedule`, which turn on by what the SDK has, not
by version; the tests read it back from the DAGs' serialized form, as the scheduler does):
- `batch_asset_events=True` on the harvest and upload DAGs: a run takes every event queued while the
  last one was going, and its consumed events in the UI are exactly what woke it. The primer and the
  process DAGs get a run per event (`False`).
- `harvest.min_period_seconds` above 0 makes the harvest DAG's schedule an `AssetAndTimeSchedule`: at
  most one run per period, and only once an event came. It needs `catchup=False`, which the DAGs
  have, and even so the first two runs after a quiet spell can come close together. On 3.3.1 it's
  ignored, with a warning in the dag-processor's log. `upload.min_period_seconds` does the same for
  the upload DAG. Either replaces its DAG's timer, as a schedule is one timetable: there, what an
  earlier run left waits for the next event.

## 5. `AssetStateStore` — what the watchers remember between restarts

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

This design uses it for exactly the three things the watchers need to remember across restarts:

| Asset | key | value |
|---|---|---|
| `ngt://runs` | `seen_runs` | list of run numbers `RunWatcherTrigger` has already emitted |
| `ngt://files/<cal>` | `emitted_run<N>` | list of file paths that calibration's file watcher has already emitted for run `N` (deleted when the run finalizes) |
| `ngt://run-ends/<cal>` | `announced_runs` | list of run numbers whose end that calibration's run-end watcher has already announced |

Keeping the watermarks **on the static assets themselves** matches the "everything static"
spirit of the design, and `./airflow_automation/airflow_demo/airflow_demo.sh reset-watch` deleting the Asset rows clears the
watermarks for free (CASCADE). The triggerer injects `self.asset_state_store`
(`triggerer_job_runner.py`) scoped to the trigger's watched assets; the triggers access it with
`self.asset_state_store[Asset(name=…, uri=…)].get/set/delete(…)`.

**Fallback.** If `self.asset_state_store` is not injected (older Airflow, or a name mismatch),
the triggers fall back to a plain on-disk log — `DATA_BASE_PATH/_ngt_watch_runs_seen.log` for
the run watcher, `<working_dir>/_ngt_watch_emitted.log` for a file watcher,
`DATA_BASE_PATH/<cal>/_ngt_run_ends_announced.log` for a run-end watcher — same semantics.

## 6. Costs / caveats

- **One event per `run()` invocation (mandatory).** Airflow coalesces asset events a watcher
  emits in the same instant into a single triggered DagRun, so `LumisectionFileWatcherTrigger`
  yields at most one file then returns (§3), and `RunEndWatcherTrigger` one run's end. Consequence:
  back-to-back files are handed out one `poll_interval` apart, not instantly. Found live — before the
  fix, a poll that saw two new files at once processed one and permanently lost the other (and then
  looped forever on it, never writing `runEnd.log`).
- **On 3.3.1, the process DAGs must never reach `max_active_runs` (1000 there; 32 on 3.4).** At its
  limit an asset-triggered DAG is deferred, and when it's next due Airflow 3.3.1 creates one run for
  the events up to its queue entry's time, then deletes the entry: events that came during the
  deferral are never consumed. Found live on daq-dev (2026-11-15): 14 real files, one per
  lumisection, kept 10 runs open (their harvests, per file then, ran one at a time), and the last 3
  files got no run. The scheduler's `parallelism` and each DAG's `max_active_tasks` bound what runs at
  once instead. Airflow 3.4 queues one row per event, and with `batch_asset_events=False` makes a run
  per event, oldest first, as `max_active_runs` frees: the limit is a real bound there.
- **The harvest DAGs run `harvest.max_parallel_harvest_plans` at once (1 by default), the upload DAGs one at a
  time** (§4). On 3.4 a run takes every event queued while the last one was going
  (`batch_asset_events=True`). On 3.3.1 they defer, and some events wake no run of their own. That
  loses nothing, as each run plans from the disk, where what the event announced already is; only a
  run's consumed events in the UI can be off.
- **A file handed out and never announced holds its run open, for a while.** The planner counts it in
  flight until its done marker, so a process DAG run that never reaches `announce`, or a file event
  lost between the watcher's watermark and the scheduler, keeps the run from its run-end window and
  from closing until `step_4_config.timeoutSeconds` (8 h) after the run's start: then what's still in
  flight is given up, with a warning. `announce` itself is retried (`BOOKKEEPING_RETRY_KWARGS`).
- **Triggerer-restart re-yield window.** A watcher trigger restarts after each yield (or on
  triggerer restart). Between a file being yielded and `ngt_watch_process_<cal>`'s `step2_express`
  appending it to `allLSProcessed.log`, a restarted file watcher could re-yield it — and
  an Asset-triggered DagRun has no deterministic `run_id`, so Airflow would create a second
  `asset_triggered__…` DagRun. Two guards: the `AssetStateStore` `emitted_run<N>` watermark
  (persisted immediately, before the yield) and `step2_express`'s skip-if-already-processed.
- **`runEnd.log` written by a trigger.** The file watcher calls `step2.mark_run_ended` as a side
  effect (like std-lib `FileDeleteTrigger` `unlink`s its file). Per-calibration.
- **One run-discovery path at a time.** The original loops latch runs through the same on-disk
  `DATA/<cal>/run<N>/` working-dir dedup, so they and this design, against one
  `$NGT_DEV_HOME`, race. The
  same dedup is why replaying a scenario needs `reset-scenario` first -- a run's working dir, or
  its number in `seen_runs`, makes the watchers skip it; `airflow_demo.sh play` warns when it
  finds either -- or `--auto-numbering`, which plays it as runs this `$NGT_DEV_HOME` hasn't seen.
- **Watchers only run while their consuming DAG is unpaused** (`dag_processing/collection.py`).
  Pausing `ngt_watch_*` stops all seven watchers — which is also how you "leave it paused". Pausing
  a harvest DAG alone stops its calibration's run-end watcher, and its harvests.
- **Cold start.** A `schedule=[Asset(…)]` DAG is not schedulable until the asset first has an
  event; the run watcher produces the first `ngt://runs` event itself once unpaused, so a normal
  deploy just works.
- **No `shared_stream_key` fan-out** yet — the three file watchers, the three run-end watchers and
  the run watcher each run their own OMS/EOS/disk poll loop. `BaseEventTrigger.shared_stream_key` /
  `open_shared_stream` / `filter_shared_stream` could collapse them to one shared poll; noted as a
  follow-up.

## 7. Comment on alternative designs: why per-run Assets aren't a viable approach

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

- **Calibration is the asset key** — fixed, small, parse-time-known — and there are exactly 13
  assets forever, whatever the LHC does.
- **`run_number` and `file` travel as event payload**, not as identity:
  `TriggerEvent({"run_number": N, "file": f, "lumisections": [...]})` → `AssetEvent.extra["payload"]`
  (§1), read back by `_process_tasks.run_and_file_from_context`, and shown with each DAG run's
  triggering event in the UI.
- **Per-run state is a per-run *key* in a static Asset's `AssetStateStore`** (`emitted_run<N>`,
  §5), deleted when the run finalizes — instead of a per-run asset that would have to be
  garbage-collected.
- **The on-disk run directory is what tells a file watcher which run is active** (`prime_run`,
  §3). A watcher cannot be handed a run number by an event, because it is not *started* by one —
  it was already running before the run existed.

The cost of routing run identity through payload and disk rather than asset identity is §6's
re-yield window: with no per-run asset and no deterministic `run_id`, nothing at
the Airflow level rejects a duplicate, so the `emitted_run<N>` watermark and `step2_express`'s
skip-if-already-processed carry that weight instead.

## 8. Testing

`tests/airflow-ngt/test_dags_watch.py` — DagBag wiring (every DAG parses, even with no calibration
YAML to read; each watch DAG is woken by Assets, only the harvest and upload DAGs by a timer too; the process,
harvest and upload DAGs' tasks, trigger rules, outlets and limits; how each DAG asks Airflow 3.4 to take its events, and
`_asset_schedule` with 3.4's features faked), and the
triggers' async `run()` driven to completion with an in-memory fake `AssetStateStore` —
`RunWatcherTrigger` yields for a new run / skips a seen run / falls back to disk with no store /
keeps polling through an OMS outage and announces the run once OMS answers again;
`LumisectionFileWatcherTrigger` yields one event per new file, notes it as handed out before its
event, skips emitted files, finalizes on `check_ls_for_processing` `final` or the OMS run-end
grace saying why, stays idle with no run dir; `RunEndWatcherTrigger` announces each ended run once,
with what its `runEnd.log` says. Plus `prime_run` (latches all three from the event alone,
idempotent, leaves out a calibration an ended run is too short for), `run_and_file_from_context`
(conf and Asset-event shapes), `announce` (the done marker and the event, however Step 3 went), and
two files through the process DAG's callables and the harvest and upload DAGs' after each, the
run's end included: each payload harvested and uploaded once, nothing planned twice, the run closed. Run:
`pytest tests/airflow-ngt/test_dags_watch.py`.

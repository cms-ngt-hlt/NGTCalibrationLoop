"""Custom Airflow triggers for the Asset-driven NGT DAG design -- they run
inside Airflow's `triggerer` process, not a worker slot.

* RunWatcherTrigger / LumisectionFileWatcherTrigger / RunEndWatcherTrigger
  (BaseEventTrigger) -- *event-driven-scheduling* triggers, attached to a
  static `Asset` via `AssetWatcher` in ngt_dags_watch.py. They are NOT tied
  to any DagRun: the triggerer runs them continuously (while their consuming
  DAG is unpaused) and each `TriggerEvent` they yield updates the watched
  Asset, which triggers the DAG scheduled on it. See ngt_dags_watch.py's
  module docstring for that design, and watch_asset_scheduling_design.md §1
  for the Asset/AssetWatcher machinery they plug into.
"""

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator

from airflow.sdk import Asset
from airflow.triggers.base import BaseEventTrigger, TriggerEvent

from ngt_calibration_loop import config, eos, harvest_plan, oms, step2

# Production default: 30 min. Overridable via _process_tasks.py's
# NGT_RUN_END_GRACE_SECONDS (airflow_automation/airflow_demo/airflow_env.sh
# sets a short one for the live-test setup).
DEFAULT_RUN_END_GRACE_SECONDS = 30 * 60

CALIBRATIONS = ("SiStripBad", "EcalPedestals", "BeamSpot")

# ngt_dags_watch.py's static assets. Names are slugs (Airflow validates
# them); the human-facing identity is the URI. Kept here so the watcher
# triggers below and the DAG file agree on exactly one spelling.
RUNS_ASSET_NAME, RUNS_ASSET_URI = "ngt_runs", "ngt://runs"


def files_asset_name(calibration):
    return f"ngt_files_{calibration.lower()}"


def files_asset_uri(calibration):
    return f"ngt://files/{calibration.lower()}"


def alcaprompt_asset_name(calibration):
    return f"ngt_alcaprompt_{calibration.lower()}"


def alcaprompt_asset_uri(calibration):
    return f"ngt://alcaprompt/{calibration.lower()}"


def run_ends_asset_name(calibration):
    return f"ngt_run_ends_{calibration.lower()}"


def run_ends_asset_uri(calibration):
    return f"ngt://run-ends/{calibration.lower()}"


def payloads_asset_name(calibration):
    return f"ngt_payloads_{calibration.lower()}"


def payloads_asset_uri(calibration):
    return f"ngt://payloads/{calibration.lower()}"


def _calibration_dir(calibration):
    base = config.load_ngt_parameters().get("DATA_BASE_PATH", "/data/ngt")
    return Path(base) / calibration


def _state_accessor(trigger, asset_name, asset_uri):
    """The AssetStateStoreAccessor for `asset_name`/`asset_uri`, or None if the
    triggerer didn't inject one (older Airflow, or the watched-asset name
    didn't line up). Callers fall back to an on-disk log in that case."""
    store = getattr(trigger, "asset_state_store", None)
    if store is None:
        return None
    try:
        return store[Asset(name=asset_name, uri=asset_uri)]
    except Exception:  # KeyError / TypeError / anything -- degrade to the disk fallback
        return None


def _watermark_get(accessor, key, fallback_path):
    if accessor is not None:
        try:
            return list(accessor.get(key, default=[]) or [])
        except Exception:
            pass
    if fallback_path is not None and fallback_path.exists():
        return [line.strip() for line in fallback_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return []


def _watermark_set(accessor, key, values, fallback_path):
    if accessor is not None:
        try:
            accessor.set(key, list(values))
            return
        except Exception:
            pass
    if fallback_path is not None:
        fallback_path.write_text("\n".join(str(v) for v in values) + "\n", encoding="utf-8")


def _watermark_delete(accessor, key, fallback_path):
    if accessor is not None:
        try:
            accessor.delete(key)
        except Exception:
            pass
    try:
        if fallback_path is not None and fallback_path.exists():
            fallback_path.unlink()
    except OSError:
        pass


class RunWatcherTrigger(BaseEventTrigger):
    """Watches OMS for a new PROTONS/collisions run and yields one
    ``TriggerEvent({"run_number", "run_start_time", "ended", "last_ls"})`` per
    genuinely-new run, updating ``Asset("ngt://runs")``.

    Calibration-agnostic on purpose: `filltype`/`l1hltmode` are identical
    across all three calibration YAMLs, so one `oms.find_new_run` query (using
    the first calibration's config, with the lowest minLsToProcess of the
    three) covers every calibration. It calls `oms.find_new_run` (pure query,
    no side effects) -- latching each calibration onto the run, with its own
    minLsToProcess, is `ngt_watch_run_primer`'s job, from this event alone.

    Already-seen run numbers are remembered in this Asset's AssetStateStore
    (`seen_runs` key); if that store isn't available they fall back to
    ``DATA_BASE_PATH/_ngt_watch_runs_seen.log``. The search passes over them,
    as it does a run the first calibration has a working dir for: one it didn't
    latch has none.

    An OMS outage doesn't end the watch. `oms.find_new_run` raises on one, and
    the triggerer restarts a trigger that raises at once: a restart loop. So the
    first failed poll is logged with its traceback, polling continues at
    `poll_interval`, and the first successful one after a streak says how many
    failed.
    """

    def __init__(self, poll_interval: float = 5.0):
        super().__init__()
        self.poll_interval = poll_interval

    def serialize(self) -> tuple[str, dict[str, Any]]:
        return ("airflow_dags.triggers.RunWatcherTrigger", {"poll_interval": self.poll_interval})

    def _find_run(self, announced):
        ngt_params = config.load_ngt_parameters()
        calib_config = config.load_calibration_config(CALIBRATIONS[0])
        data_base_path = ngt_params.get("DATA_BASE_PATH", "/data/ngt")
        s2 = calib_config["step_2_config"]
        return oms.find_new_run(
            calib_config,
            data_base_path,
            CALIBRATIONS[0],
            max_latch_time_hours=s2.get("maxLatchTimeHours", step2.DEFAULT_MAX_LATCH_TIME_HOURS),
            # A run any calibration would take; the primer applies each one's own.
            min_ls_to_process=min(
                config.load_calibration_config(c)["step_2_config"]["minLsToProcess"] for c in CALIBRATIONS
            ),
            # Including those the first calibration didn't latch, which have no directory of its own.
            skip={int(run) for run in announced},
        )

    def _seen_fallback_path(self):
        try:
            base = config.load_ngt_parameters().get("DATA_BASE_PATH", "/data/ngt")
            return Path(base) / "_ngt_watch_runs_seen.log"
        except Exception:
            return None

    async def run(self) -> AsyncIterator[TriggerEvent]:
        self.log.info("Watching OMS for a new run (Asset ngt://runs)")
        accessor = _state_accessor(self, RUNS_ASSET_NAME, RUNS_ASSET_URI)
        fallback = self._seen_fallback_path()
        failed_polls = 0
        while True:
            seen = {str(x) for x in _watermark_get(accessor, "seen_runs", fallback)}
            try:
                latched = await asyncio.to_thread(self._find_run, seen)
            except Exception:  # an OMS outage -- see the class docstring
                failed_polls += 1
                if failed_polls == 1:
                    self.log.warning(
                        f"OMS query for new runs failed -- polling on every {self.poll_interval}s until it answers",
                        exc_info=True,
                    )
                await asyncio.sleep(self.poll_interval)
                continue
            if failed_polls:
                self.log.info(f"OMS answered again after {failed_polls} failed poll(s)")
                failed_polls = 0
            if latched is not None:  # not one already seen: _find_run passes over those
                _watermark_set(accessor, "seen_runs", sorted(seen | {str(latched.run_number)}), fallback)
                self.log.info(f"New run {latched.run_number} -> updating Asset ngt://runs")
                yield TriggerEvent(
                    {
                        "run_number": latched.run_number,
                        "run_start_time": latched.run_start_time.isoformat(),
                        "ended": latched.ended,
                        "last_ls": latched.last_ls,
                    }
                )
                return
            await asyncio.sleep(self.poll_interval)


class LumisectionFileWatcherTrigger(BaseEventTrigger):
    """Watches one calibration's currently-active run for new raw input files
    and yields one ``TriggerEvent({"run_number", "file", "lumisections"})``
    **per file**, updating ``Asset("ngt://files/<calibration>")``.

    "Currently-active run" is read from disk -- the newest
    ``DATA_BASE_PATH/<calibration>/run*/`` directory that has ``runStart.log``
    and no ``runEnd.log`` (exactly `step2`'s own model). That directory is
    created by `ngt_watch_run_primer` when `Asset("ngt://runs")` updates, so a
    run-asset update is what "starts" this watcher doing work -- the watcher
    itself is always running, it's just idle until a run dir appears.

    Files already handed out are remembered in this Asset's AssetStateStore
    (`emitted_run<N>` key, dropped when the run finalizes); fallback is
    ``<working_dir>/_ngt_watch_emitted.log``. `step2.load_already_processed`
    is the other half of the dedup -- and `ngt_watch_process_<cal>`'s
    `step2_express` skips an already-processed file too. Each file handed out
    is also noted in the run's handed-out log (harvest_plan.record_handed_out),
    before its watermark and its event, for the harvest planner: a file is in
    flight from then on until its process DAG run's `announce` marks it done,
    and a run with a file in flight isn't over.

    On `step2.check_ls_for_processing` returning `final`, or the run having
    been OMS-ended for `run_end_grace_seconds` (this trigger's own check, run-end
    relative rather than step2's run-start-relative `max_latch_time_hours`, of
    the end time a `wait` decision brings, so that a poll asks OMS once), it
    writes `runEnd.log` via `step2.mark_run_ended`, saying why -- `files_caught_up`
    (OMS ended the run, and the files reached its last LS), `latch_time_expired`
    or `end_grace_expired` -- with what's known of the run's end, and goes idle.

    **One event per run() invocation.** Airflow coalesces asset events that a
    watcher yields in the same instant into a single triggered DagRun, so
    yielding several files at once would drop all but one. This trigger yields
    at most one file, then returns; the triggerer auto-restarts it and the
    next scan hands out the next file (one poll_interval later).
    """

    def __init__(
        self,
        calibration: str,
        poll_interval: float = 5.0,
        run_end_grace_seconds: float = DEFAULT_RUN_END_GRACE_SECONDS,
    ):
        super().__init__()
        self.calibration = calibration
        self.poll_interval = poll_interval
        self.run_end_grace_seconds = run_end_grace_seconds

    def serialize(self) -> tuple[str, dict[str, Any]]:
        return (
            "airflow_dags.triggers.LumisectionFileWatcherTrigger",
            {
                "calibration": self.calibration,
                "poll_interval": self.poll_interval,
                "run_end_grace_seconds": self.run_end_grace_seconds,
            },
        )

    def _active_run(self):
        cal_dir = _calibration_dir(self.calibration)
        if not cal_dir.exists():
            return None
        active = []
        for run_dir in cal_dir.glob("run*"):
            if (run_dir / step2.RUN_START_LOG_NAME).exists() and not (run_dir / step2.RUN_END_LOG_NAME).exists():
                try:
                    active.append(int(run_dir.name[len("run"):]))
                except ValueError:
                    continue
        return max(active) if active else None

    def _check(self, run_number):
        ctx = step2.build_run_context(self.calibration, run_number)
        return step2.check_ls_for_processing(ctx), ctx

    @staticmethod
    def _lumisections(file_path):
        """What the event says the file holds, so that a DAG run's triggering event shows it in the UI. The check has
        just read it (eos.lumisections remembers it); [] if the file can't be read any more."""
        try:
            return sorted(eos.lumisections(file_path))
        except eos.UnreadableFile:
            return []

    def _run_ended_grace_expired(self, run_end_time):
        if run_end_time is None:
            return False
        return (datetime.now(timezone.utc) - run_end_time).total_seconds() >= self.run_end_grace_seconds

    def _finalize(self, ctx, reason, decision, files_handed_out):
        """Mark the run ended, and why, with what's known of its end without asking OMS again: how many files were
        handed out, and OMS's end time and last LS if the decision asked OMS. (Without OMS's, the harvest planner
        takes the highest LS handed out as the run's last.)"""
        facts = {"files_handed_out": files_handed_out}
        if decision.run_end_time is not None:
            facts["oms_end_time"] = decision.run_end_time.isoformat()
        if decision.last_ls is not None:
            facts["last_ls_oms"] = decision.last_ls

        record = step2.mark_run_ended(ctx, reason, **facts)
        self.log.info(f"[{self.calibration} run {ctx.run_number}] run ended: {record or 'runEnd.log was there already'}")

    async def _end_run(self, ctx, decision, accessor, key, fallback):
        """Mark the run ended, saying why, then forget the files handed out, which its watermark counts until then. A
        final decision: OMS ended the run and the files reached its last LS (files_caught_up), or the latch time is up
        (latch_time_expired). Otherwise OMS ended it run_end_grace_seconds ago, with nothing new (end_grace_expired)."""
        if decision.action == "final":
            reason = "files_caught_up" if decision.still_have_time else "latch_time_expired"
        else:
            reason = "end_grace_expired"
        files_handed_out = len(_watermark_get(accessor, key, fallback))
        await asyncio.to_thread(self._finalize, ctx, reason, decision, files_handed_out)
        _watermark_delete(accessor, key, fallback)

    async def run(self) -> AsyncIterator[TriggerEvent]:
        self.log.info(f"Watching for new files (Asset ngt://files/{self.calibration.lower()})")
        accessor = _state_accessor(self, files_asset_name(self.calibration), files_asset_uri(self.calibration))
        while True:
            run_number = await asyncio.to_thread(self._active_run)
            if run_number is None:
                await asyncio.sleep(self.poll_interval)
                continue

            decision, ctx = await asyncio.to_thread(self._check, run_number)
            key = f"emitted_run{run_number}"
            fallback = Path(ctx.working_dir) / "_ngt_watch_emitted.log"

            if decision.action in ("batch", "final"):
                already = set(step2.load_already_processed(ctx.working_dir)) | set(
                    _watermark_get(accessor, key, fallback)
                )
                new = [s for s in sorted(str(p) for p in decision.ls_to_process) if s not in already]
                if new:
                    file_path = new[0]  # exactly one per invocation -- see the class docstring
                    lumisections = await asyncio.to_thread(self._lumisections, file_path)
                    # Before the watermark: a restart in between hands the file out again, rather than never.
                    await asyncio.to_thread(harvest_plan.record_handed_out, ctx.working_dir, file_path, lumisections)
                    _watermark_set(accessor, key, sorted(already | {file_path}), fallback)
                    self.log.info(f"[{self.calibration} run {run_number}] new file, LS {lumisections} -> {file_path}")
                    yield TriggerEvent({"run_number": run_number, "file": file_path, "lumisections": lumisections})
                    return  # restart -> next scan hands out the next file
                if decision.action == "final":
                    self.log.info(f"[{self.calibration} run {run_number}] check_ls_for_processing says final")
                    await self._end_run(ctx, decision, accessor, key, fallback)
                    return
                # batch decision but nothing new to hand out yet -- keep polling
            elif self._run_ended_grace_expired(decision.run_end_time):
                self.log.info(
                    f"[{self.calibration} run {run_number}] OMS-ended >= {self.run_end_grace_seconds}s ago "
                    "with nothing new -- writing runEnd.log, going idle"
                )
                await self._end_run(ctx, decision, accessor, key, fallback)
                return

            await asyncio.sleep(self.poll_interval)


class RunEndWatcherTrigger(BaseEventTrigger):
    """Announces the end of one calibration's runs: one
    ``TriggerEvent({"run_number", **record})`` per run whose ``runEnd.log``
    has appeared, updating ``Asset("ngt://run-ends/<calibration>")``. The
    record is what that file says (`harvest_plan.read_run_end`: the reason and
    facts the file watcher wrote, ``{}`` for an empty one).

    It wakes the calibration's harvest DAG for a run's end, which no file event
    may follow. A trigger of its own rather than one more event from the file
    watcher, because a watcher's event goes to every Asset its trigger is
    attached to.

    Runs already announced are remembered in this Asset's AssetStateStore
    (`announced_runs` key); fallback is
    ``DATA_BASE_PATH/<calibration>/_ngt_run_ends_announced.log``. One event per
    run() invocation, as the file watcher. Announcing a run again, after its
    watermark was reset, is harmless: the harvest planner reads the disk, not
    the event, and a closed run plans nothing.
    """

    def __init__(self, calibration: str, poll_interval: float = 5.0):
        super().__init__()
        self.calibration = calibration
        self.poll_interval = poll_interval

    def serialize(self) -> tuple[str, dict[str, Any]]:
        return (
            "airflow_dags.triggers.RunEndWatcherTrigger",
            {"calibration": self.calibration, "poll_interval": self.poll_interval},
        )

    def _ended_runs(self):
        """{run number: its directory} for the calibration's runs that have a runEnd.log."""
        ended = {}
        for run_dir in _calibration_dir(self.calibration).glob("run*"):
            number = run_dir.name[len("run"):]
            if number.isdigit() and (run_dir / step2.RUN_END_LOG_NAME).exists():
                ended[int(number)] = run_dir
        return ended

    def _announced_fallback_path(self):
        try:
            return _calibration_dir(self.calibration) / "_ngt_run_ends_announced.log"
        except Exception:
            return None

    async def run(self) -> AsyncIterator[TriggerEvent]:
        asset_uri = run_ends_asset_uri(self.calibration)
        self.log.info(f"Watching for the end of runs (Asset {asset_uri})")
        accessor = _state_accessor(self, run_ends_asset_name(self.calibration), asset_uri)
        fallback = self._announced_fallback_path()
        while True:
            announced = set(_watermark_get(accessor, "announced_runs", fallback))
            ended = await asyncio.to_thread(self._ended_runs)
            new = sorted(run_number for run_number in ended if str(run_number) not in announced)
            if new:
                run_number = new[0]  # exactly one per invocation, as the file watcher
                record = await asyncio.to_thread(harvest_plan.read_run_end, ended[run_number])
                _watermark_set(accessor, "announced_runs", sorted(announced | {str(run_number)}), fallback)
                self.log.info(f"[{self.calibration} run {run_number}] run ended -> updating Asset {asset_uri}: {record}")
                yield TriggerEvent({"run_number": run_number, **(record or {})})
                return
            await asyncio.sleep(self.poll_interval)

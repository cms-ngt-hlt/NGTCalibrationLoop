"""Step 4's harvest planning: which of a run's Step 3 outputs are harvested together and when, and which payloads are
uploaded. Plain functions over what's on disk: the harvest DAG's tasks call plan_calibration and the upload DAG's
pending_uploads, both close_finished_runs, run_step.harvest_batch and upload_batch run what they return, and a pass
that crashed is simply planned again.

The policy is a calibration's step_4_config.harvest and step_4_config.upload blocks (policy_from_config,
upload_policy_from_config). Their defaults: the whole run so far, each time its newest LS moves on or it becomes
complete, never the same files twice, and once more at the run's end if that adds anything; each uploaded at the last
LS it holds (last_harvested_ls).

Windows (candidate_windows). A harvest covers a window as window_range says: from_run_start, the whole run so far, from
the lowest LS known (handed out or available), which a late file can still lower; or {last_ls: S}, the S LS ending at
the window's end, a window of a size. The windows' ends are laid from the anchor L0, the lowest LS the run handed out
(before any, the lowest available), frozen the first time the planner plans with data, so that the windows stay put; a
window of a size never starts before L0, unless it lies below it. N is the newest LS available. How far apart the ends
are is the harvest_interval's: its min and max are counted in its unit, LS numbers (ls) or LS with data
(processed_ls), a file of several LS moving them on by as many.
- A fixed grid (grid: true): windows end at L0 - 1 + k*min. Every one ending by N is a candidate on every pass, so a
  late LS can still fill an old one; the partial tail waits. LS handed out below L0 after it was frozen get the grid's
  windows on down from it.
- Rolling, the default (_rolling_ends): past E, the end of the last window made (L0 - 1 at first), the units up to N
  are cut into full tiles of max, as many as fit, and the rest, if it's at least min, makes one more window, ending at
  N; a rest below min waits for more. With no max, there are no tiles: one window ends at N once N is min units past
  E. In order: a tile below its first threshold is skipped for good (rolling favours the newest data), while the
  pass's last new window below it, or any window the hook vetoes, ends the pass there, to come again next pass. A full
  tile of max is past the hook's deadline: its veto doesn't hold it. A window made stays a candidate for its later
  thresholds. LS that come below L0 after it was frozen are in no rolling window of a size.
- The run-end window, if run_end_window is on: once the run is final, the window ending at N, the last LS with data,
  once, whatever the grid or the interval, but still subject to its first threshold and the hook. Nothing arrives
  once a run is final, so a run-end window below its threshold then is given up. A run is final once runEnd.log is
  written and nothing is in flight: no file handed out without its done marker (or, with no file handed out, no Step
  3 output without its lineage yet), or step_4_config.timeoutSeconds after the run's start, when what's still in
  flight is given up.

IOVs (_iov), as upload.iov says: under run a run is one IOV. Under the LS ones, since = run << 32 | an LS, at least 1:
under first_harvested_ls a window's first LS minus upload.since_offset, so each window start is an IOV; under
last_harvested_ls the last LS its files hold (planned, from their lineage) minus since_offset, which with a file across
its end is past the window's. A window that ends before one of its IOV whose payload was uploaded is never due: its
payload would be behind that upload (plan_uploads), never to go. Under last_harvested_ls nor is one whose IOV is below
the run's highest uploaded: sinces only move forward. One harvested but not uploaded yet supersedes nothing: it may
itself be behind its reference and never go, and then the earlier window's harvest is the one that does.

Thresholds (stage_of). A window's percent is the share of its LS available. It's due when that reaches an entry of
min_available_percent above the highest it was harvested at (failed harvests don't count), and is then harvested once,
at the highest entry reached, from every output holding one of its LS: one across its edge goes in whole.

The hook (harvest_hooks) is asked about each due window, and only there; its veto holds the window back for this pass.

Deduplication, per IOV. A due window the hook let through is dropped if its files are those of a harvest already
planned or made (failed ones too: the same job directory); or if, within its IOV, they're a subset of a harvest's or a
proper subset of another window's of the pass. Windows of a pass with the same files keep the later one, the run-end
window if it's one of them; under first_harvested_ls the earlier, whose since then covers the later's LS too (under
the other two the same files are the same IOV). So under the LS IOVs, a window whose files are a subset of another
window's of another IOV is still harvested. The run-end window alone isn't dropped for the files of a batch of another
window that failed for good: it harvests them once more, as its own. It's handled once it's planned, or
once a finished harvest holds its files; held only by a batch still to be harvested, it waits for that one's outcome.

Retries. A batch still without its result when the planner plans again has failed, or never started, unless the pass
that planned it is still going. Its batch.json says which pass that was (planned_by), and the caller says which are
still going (live): the harvest DAG asks Airflow about its runs, of which harvest.max_parallel_harvest_plans may run
at once. A batch of a live pass is in flight and left alone. Any other is planned again, the same batch, until
MAX_ATTEMPTS harvests of it have started (run_step.harvest_batch counts them in started.json), and then marked failed.

Uploads (plan_uploads). A run's payloads still to upload are walked in ascending order of IOV, and within an IOV the
oldest first (window end, then LS). Each is marked for upload unless it's behind its reference: fewer LS, or a window
ending on an earlier LS. Its reference is the payload of the closest IOV at or before its own, among those marked so
far and those uploaded (the latest uploaded there); the run's first has none. Of an IOV's marked payloads only the last
goes: an earlier one would be replaced at once, at the same since. The same bytes (sha256) never go to an IOV twice.
Under last_harvested_ls, one whose IOV is below the run's highest uploaded is skipped: there every retried window is
one, and the conditions DB may refuse a since below its tag's last, or move it up, over the newer payload's LS.
upload_allowed checks a payload again just before its upload. One whose upload failed MAX_UPLOAD_FAILURES times
(run_step.upload_batch counts them in upload_failures.json) is given up: neither uploaded nor anyone's reference, so
the best of the others goes instead.

The files, in the run's directory <DATA_BASE_PATH>/<calibration>/run<N>/:
- read: the Step 3 outputs, found by their jobs' witness files, and their lineage; runStart.log; runEnd.log (empty, or
  step2.mark_run_ended's JSON); _ngt_handed_out.jsonl, the files the file watcher handed out (record_handed_out); and
  .ngt-results/done-<key>.json, one for each handed-out file whose processing is over (write_done_marker, through
  run_step.mark_file_done);
- written, atomically: harvestJob_*/batch.json (write_batches), started.json and result.json (record_harvest_start,
  write_result, by run_step.harvest_batch), uploaded.json and upload_failures.json (write_uploaded,
  record_upload_failure, by run_step.upload_batch), the planner's own harvest_state.json (the anchor, the rolling end,
  the windows given up, "skipped", and whether the run's end is handled, "run_end_planned"), and harvest_closed.json
  once the run is closed (close_finished_runs), a file of its own, as the upload DAG closes runs while the harvest
  DAG plans.
A run that ended before the planner or the file watcher saw it (no harvest_state.json, no handed-out log: one from
before them) is never planned (open_runs).
"""

import bisect
import hashlib
import importlib
import json
import logging
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, FrozenSet, Mapping, Optional, Tuple

from . import config, harvest_hooks, lineage

# A window's kind.
GRID, ROLLING, RUN_END = "grid", "rolling", "run_end"
IOV_RUN, IOV_FIRST_LS, IOV_LAST_LS = "run", "first_harvested_ls", "last_harvested_ls"
# What a window covers (WindowRange).
FROM_RUN_START, LAST_LS = "from_run_start", "last_ls"
# What a harvest interval is counted in (HarvestInterval): LS numbers, or LS with data.
UNIT_LS, UNIT_PROCESSED_LS = "ls", "processed_ls"
# How many harvests of a batch may start, in all, before it's marked failed: two harvest DAG runs' worth of a task's
# tries (LAUNCH_RETRY_KWARGS), so that a transient failure has its Airflow retries and one more DAG run.
MAX_ATTEMPTS = 8
# How many failed uploads of a payload before it's given up: two upload DAG runs' worth (UPLOAD_RETRY_KWARGS).
MAX_UPLOAD_FAILURES = 10
# How long after its start a run that has ended stops waiting for files in flight: step_4_config.timeoutSeconds, as
# the original loops' Step 4 has it (step4.DEFAULT_TIMEOUT_SECONDS).
DEFAULT_TIMEOUT_SECONDS = 8 * 60 * 60

# In a run's directory.
RUN_START_LOG_NAME = "runStart.log"
RUN_END_LOG_NAME = "runEnd.log"
HANDED_OUT_LOG_NAME = "_ngt_handed_out.jsonl"
HARVEST_STATE_FILE = "harvest_state.json"
CLOSED_FILE = "harvest_closed.json"
RESULTS_DIR_NAME = ".ngt-results"  # run_step's results, beside which the done markers go
HARVEST_JOB_PREFIX = "harvestJob"
# In a harvest job's directory.
BATCH_FILE = "batch.json"
STARTED_FILE = "started.json"
RESULT_FILE = "result.json"
UPLOADED_FILE = "uploaded.json"
UPLOAD_FAILURES_FILE = "upload_failures.json"

PLANNED, FAILED = "planned", "failed"
DONE_STATUSES = ("ok", "failed", "skipped")

# What a planning pass makes of a window.
_BELOW, _HARVESTED, _VETOED, _APPROVED = "below its first threshold", "harvested at its stage", "vetoed", "approved"
_DUE = "due, for the hook to say"
_SUPERSEDED = "superseded by a later window harvested"


# --- the policy -------------------------------------------------------------------------------------------------------


class HarvestPolicyError(ValueError):
    """A wrong step_4_config.harvest or step_4_config.upload: the message names the calibration, the key and why."""


@dataclass(frozen=True)
class WindowRange:
    """step_4_config.harvest.window_range, what a window covers up to its end: "from_run_start", the whole run so far
    (last_ls None), or {last_ls: S}, its last S LS."""

    last_ls: Optional[int] = None

    @property
    def kind(self):
        return FROM_RUN_START if self.last_ls is None else LAST_LS


@dataclass(frozen=True)
class HarvestInterval:
    """step_4_config.harvest.harvest_interval, how far a window's end moves on from the last one's, in `unit`s: LS
    numbers (ls) or LS with data (processed_ls). Rolling, no window ends less than `min` units on, and a backlog is cut
    into tiles of `max` (None: no tiles, one window to the newest LS), which a hook can't veto. grid: windows end on a
    fixed grid every `min` LS instead (unit ls, and max None or min). See the module docstring."""

    unit: str = UNIT_LS
    min: int = 1
    max: Optional[int] = None
    grid: bool = False


@dataclass(frozen=True)
class HarvestPolicy:
    """step_4_config.harvest, checked: see the module docstring. trigger_hook is the hook itself, imported."""

    window_range: WindowRange = WindowRange()  # from_run_start
    harvest_interval: HarvestInterval = HarvestInterval()  # rolling, a window each time the newest LS moves on
    min_available_percent: Tuple[int, ...] = (1, 100)
    run_end_window: bool = True
    trigger_hook: Callable[..., bool] = harvest_hooks.always
    max_parallel_harvest_jobs: int = 4  # harvests at once, across the calibration's harvest DAG runs
    max_parallel_harvest_plans: int = 1  # harvest DAG runs at once: above 1, one plans while another still harvests
    min_period_seconds: int = 0  # Airflow 3.4: at most one harvest DAG run per period

    @property
    def size(self):
        """A window's length in LS, or None for the whole run so far."""
        return self.window_range.last_ls


@dataclass(frozen=True)
class UploadPolicy:
    """step_4_config.upload, checked: see the module docstring's IOVs. min_period_seconds is for the upload DAG: at
    most one run per period."""

    iov: str = IOV_LAST_LS
    since_offset: int = 0  # under the LS IOVs: how many LS before the window's first or last the since is
    min_period_seconds: int = 0


def policy_from_config(calib_config):
    """A calibration's harvest policy, from its step_4_config.harvest: the defaults where that says nothing."""
    block = _Block.of(calib_config, "harvest", HarvestPolicy)
    return HarvestPolicy(
        window_range=block.window_range("window_range"),
        harvest_interval=block.harvest_interval("harvest_interval"),
        min_available_percent=block.percentages("min_available_percent"),
        run_end_window=block.flag("run_end_window"),
        trigger_hook=block.hook("trigger_hook"),
        max_parallel_harvest_jobs=block.integer("max_parallel_harvest_jobs", minimum=1),
        max_parallel_harvest_plans=block.integer("max_parallel_harvest_plans", minimum=1),
        min_period_seconds=block.integer("min_period_seconds", minimum=0),
    )


def upload_policy_from_config(calib_config):
    """A calibration's upload policy, from its step_4_config.upload: the defaults where that says nothing."""
    block = _Block.of(calib_config, "upload", UploadPolicy)
    iov = block.choice("iov", (IOV_RUN, IOV_FIRST_LS, IOV_LAST_LS))
    since_offset = block.integer("since_offset", minimum=0)
    if iov == IOV_RUN and since_offset:
        raise block.wrong("since_offset", f'0 under iov "{IOV_RUN}", whose since is the run')
    return UploadPolicy(iov=iov, since_offset=since_offset,
                        min_period_seconds=block.integer("min_period_seconds", minimum=0))


class _Block:
    """One block of a calibration's step_4_config, or a mapping inside one, read key by key: a key it doesn't set
    takes the policy's default, and an error names the calibration and the key."""

    @classmethod
    def of(cls, calib_config, name, policy_class):
        where = f"{calib_config.get('calibration_name', '?')}: step_4_config.{name}"
        return cls(where, (calib_config.get("step_4_config") or {}).get(name), policy_class)

    def __init__(self, where, block, policy_class):
        self.where = where
        if block is None:
            block = {}
        if not isinstance(block, dict):
            raise HarvestPolicyError(f"{self.where} must be a mapping, not {block!r}")

        defaults = {policy_field.name: policy_field.default for policy_field in fields(policy_class)}
        unknown = sorted(str(key) for key in block if key not in defaults)
        if unknown:
            known = ", ".join(defaults)
            raise HarvestPolicyError(f"{self.where} has no key {', '.join(unknown)}: its keys are {known}")
        self.values = dict(defaults, **block)

    def wrong(self, key, expected):
        return HarvestPolicyError(f"{self.where}.{key} must be {expected}, not {self.values[key]!r}")

    def integer(self, key, minimum, optional=False):
        value = self.values[key]
        if optional and value is None:
            return None
        if not _is_int(value) or value < minimum:
            raise self.wrong(key, f"an integer >= {minimum}" + (", or null" if optional else ""))
        return value

    def flag(self, key):
        value = self.values[key]
        if not isinstance(value, bool):
            raise self.wrong(key, "true or false")
        return value

    def percentages(self, key):
        value = self.values[key]
        if not _ascending_percentages(value):
            raise self.wrong(key, "a non-empty list of integers from 1 to 100, in strictly ascending order")
        return tuple(value)

    def window_range(self, key):
        """Either "from_run_start", or {last_ls: S} with S an integer >= 1."""
        value = self.values[key]
        if isinstance(value, WindowRange):  # the default
            return value
        if value == FROM_RUN_START:
            return WindowRange()
        if isinstance(value, dict) and set(value) == {LAST_LS} and _is_int(value[LAST_LS]) and value[LAST_LS] >= 1:
            return WindowRange(last_ls=value[LAST_LS])
        raise self.wrong(key, f'"{FROM_RUN_START}", or {{{LAST_LS}: S}} with S an integer >= 1')

    def harvest_interval(self, key):
        """A mapping of unit, min, max and grid, each key it doesn't set the default's."""
        value = self.values[key]
        if isinstance(value, HarvestInterval):  # the default
            return value
        block = _Block(f"{self.where}.{key}", value, HarvestInterval)
        unit = block.choice("unit", (UNIT_LS, UNIT_PROCESSED_LS))
        minimum = block.integer("min", minimum=1)
        maximum = block.integer("max", minimum=minimum, optional=True)
        grid = block.flag("grid")
        if grid and (unit != UNIT_LS or maximum not in (None, minimum)):
            raise block.wrong("grid", f'false unless unit is "{UNIT_LS}" and max is null or min')
        return HarvestInterval(unit=unit, min=minimum, max=maximum, grid=grid)

    def choice(self, key, allowed):
        value = self.values[key]
        if value not in allowed:
            raise self.wrong(key, " or ".join(f'"{option}"' for option in allowed))
        return value

    def hook(self, key):
        """A "module:function", imported now, so that a wrong one fails here rather than mid-run. null: always."""
        value = self.values[key]
        if value is None:
            return harvest_hooks.always
        if callable(value):  # the default
            return value

        expected = 'an importable "module:function", or null'
        if not isinstance(value, str) or value.count(":") != 1:
            raise self.wrong(key, expected)
        module_name, function_name = value.split(":")
        try:
            hook = getattr(importlib.import_module(module_name), function_name)
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            raise self.wrong(key, expected) from exc
        if not callable(hook):
            raise self.wrong(key, expected)
        return hook


def _ascending_percentages(value):
    if not isinstance(value, (list, tuple)) or not value:
        return False
    in_range = all(_is_int(percent) and 1 <= percent <= 100 for percent in value)
    return in_range and all(low < high for low, high in zip(value, value[1:]))


# --- what the planner works with --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Window:
    """A window of lumisections, both ends included, of kind GRID, ROLLING or RUN_END."""

    start: int
    end: int
    kind: str

    @property
    def length(self):
        return self.end - self.start + 1


@dataclass(frozen=True)
class HarvestRecord:
    """A harvest job directory's records: batch.json, what the planner planned there; started.json, how many harvests
    of it started; result.json, what the harvest made, None until it finished; uploaded.json, None until its payload
    was uploaded; upload_failures.json, how many uploads of it failed."""

    job_dir: Path
    batch: Mapping
    result: Optional[Mapping] = None
    uploaded: Optional[Mapping] = None
    started: Optional[Mapping] = None
    upload_failures: Optional[Mapping] = None

    @property
    def window(self):
        start, end = self.batch["window"]
        return Window(start, end, self.batch["kind"])

    @property
    def files(self):
        return frozenset(self.batch["files"])

    @property
    def threshold(self):
        return self.batch["threshold"]

    @property
    def planned_by(self):
        """The planning pass that last planned the batch, as its caller named it (the harvest DAG run), or None."""
        return self.batch.get("planned_by")

    @property
    def lumisections(self):
        """The LS the payload holds (its result's, from its lineage), else those its files hold (the batch's): what
        the upload rule counts."""
        held = (self.result or {}).get("lumisections")
        if held is None:
            return self.planned_lumisections
        return frozenset(held)

    @property
    def planned_lumisections(self):
        """The LS its files held when it was planned (the batch's): what its IOV is counted from, before and after its
        harvest alike."""
        return frozenset(self.batch.get("lumisections", ()))

    @property
    def attempts(self):
        """How many harvests of the batch started: a batch planned but never started has had none."""
        return (self.started or {}).get("attempts", 0)

    @property
    def failed(self):
        return self.batch.get("status") == FAILED

    @property
    def pending(self):
        """Planned, and without a result: once its DAG run is over, a harvest that failed, or never started."""
        return not self.failed and self.result is None

    @property
    def upload_given_up(self):
        return (self.upload_failures or {}).get("failures", 0) >= MAX_UPLOAD_FAILURES

    @property
    def payload(self):
        return (self.result or {}).get("payload")

    @property
    def sha256(self):
        return (self.result or {}).get("sha256")

    @property
    def finished_at(self):
        return (self.result or {}).get("finished_at") or ""


@dataclass(frozen=True)
class RunState:
    """A run as the planner sees it: read from disk by gather_run_state, which changes nothing, or built by a test."""

    calibration: str
    run_number: int
    working_dir: Path
    outputs: Mapping[str, FrozenSet[int]] = field(default_factory=dict)  # each available Step 3 output: its LS
    pending_outputs: FrozenSet[str] = frozenset()  # a witness without lineage: Step 3's job is still finishing
    handed_out: Mapping[str, FrozenSet[int]] = field(default_factory=dict)  # each input file handed out: its LS
    done: FrozenSet[str] = frozenset()  # the files handed out whose processing is over
    run_end: Optional[Mapping] = None  # read_run_end's: None until runEnd.log is written
    records: Tuple[HarvestRecord, ...] = ()
    harvest_state: Mapping = field(default_factory=dict)  # harvest_state.json's
    timed_out: bool = False  # timeoutSeconds have passed since the run's start

    @property
    def ls_available(self):
        return frozenset().union(*self.outputs.values())

    @property
    def newest(self):
        """N, the highest LS available, or None."""
        return max(self.ls_available, default=None)

    @property
    def lowest_known(self):
        """The lowest LS handed out or available, or None: where the whole run so far starts."""
        return min(set(self._handed_out_ls()) | self.ls_available, default=None)

    @property
    def in_flight(self):
        """The files handed out without their done marker. Without a handed-out log (no file watcher), the Step 3
        outputs still without their lineage instead: with one, a file's done marker comes after its Step 3 and its
        lineage, so an output still without lineage then is a Step 3 that died between the two, which nothing will
        finish, and which mustn't keep the run from ever ending."""
        if self.handed_out:
            return frozenset(self.handed_out) - self.done
        return self.pending_outputs

    @property
    def ended(self):
        return self.run_end is not None

    @property
    def final(self):
        """Ended, with nothing in flight, or nothing more awaited from what is (timed out): nothing more will arrive."""
        return self.ended and (not self.in_flight or self.timed_out)

    @property
    def last_run_ls(self):
        """The run's last LS: OMS's if runEnd.log says, else the highest handed out, else N. For a hook to read: the
        run-end window ends at N, the last LS that has data."""
        value = (self.run_end or {}).get("last_ls_oms")
        if _is_int(value) and value > 0:
            return value
        return max(self._handed_out_ls(), default=self.newest)

    @property
    def anchor(self):
        """L0, the origin of the windows' ends, where windows of a size start at the earliest: harvest_state.json's,
        once a pass froze it, else the lowest LS handed out, else the lowest available, else None."""
        if self.harvest_state.get("anchor") is not None:
            return self.harvest_state["anchor"]
        handed_out = self._handed_out_ls()
        if handed_out:
            return min(handed_out)
        return min(self.ls_available, default=None)

    @property
    def rolling_end(self):
        """E, the end of the last rolling window made or skipped: L0 - 1 before the first."""
        if self.harvest_state.get("rolling_end") is not None:
            return self.harvest_state["rolling_end"]
        return None if self.anchor is None else self.anchor - 1

    def _handed_out_ls(self):
        return [ls for lumisections in self.handed_out.values() for ls in lumisections]


@dataclass(frozen=True)
class HarvestCandidate:
    """A window the rules say is due, as the hook sees it (see harvest_hooks)."""

    window: Window
    files: FrozenSet[str]  # the outputs holding one of its LS
    lumisections_available: FrozenSet[int]  # the window's LS available
    percent: int
    threshold: int  # the min_available_percent entry it reached
    previous: Tuple[HarvestRecord, ...] = ()  # the window's earlier records
    planned_lumisections: FrozenSet[int] = frozenset()  # what its files hold, from their lineage

    @property
    def run_end(self):
        return self.window.kind == RUN_END


@dataclass(frozen=True)
class HarvestBatch:
    """A harvest to run, as write_batches writes it into its job directory's batch.json."""

    calibration: str
    run_number: int
    window: Window
    files: FrozenSet[str]
    lumisections: FrozenSet[int]  # what the files hold, from their lineage: what the payload will
    percent: int
    threshold: int
    job_dir: Path  # where step4.prepare_harvesting_job puts the harvest of the same files
    attempts: int = 0  # harvests of it started so far: a retried batch's
    fresh: bool = True  # False for a batch planned again: its started.json goes on counting

    @property
    def run_end(self):
        return self.window.kind == RUN_END

    @property
    def planned_lumisections(self):
        return self.lumisections

    def as_json(self, planned_at, planned_by=None):
        return {
            "calibration": self.calibration, "run": self.run_number, "window": [self.window.start, self.window.end],
            "kind": self.window.kind, "files": sorted(self.files), "lumisections": sorted(self.lumisections),
            "percent": self.percent, "threshold": self.threshold, "run_end": self.run_end,
            "status": PLANNED, "planned_at": planned_at, "planned_by": planned_by,
        }


@dataclass(frozen=True)
class HarvestPlan:
    """What plan_harvests decided for a run, for write_batches to record."""

    batches: Tuple[HarvestBatch, ...]  # to harvest, new and retried, by window end
    gave_up: Tuple[HarvestRecord, ...]  # out of attempts: to be marked failed
    harvest_state: Mapping  # harvest_state.json after the pass


@dataclass(frozen=True)
class UploadItem:
    """A payload that plan_uploads says to upload."""

    run_number: int
    job_dir: Path
    window: Window
    payload: str
    sha256: Optional[str]
    since: Optional[int]


# --- a run's state, on disk -------------------------------------------------------------------------------------------


def run_dir(calibration, run_number):
    """<DATA_BASE_PATH>/<calibration>/run<N>, as step4.build_run_context has it, without its side effects."""
    return _calibration_dir(calibration) / f"run{run_number}"


def _calibration_dir(calibration):
    return Path(config.load_ngt_parameters().get("DATA_BASE_PATH", "/data/ngt")) / calibration


def open_runs(calibration):
    """The calibration's runs still to plan, by number: latched (runStart.log), and not closed (harvest_closed.json).
    A run that ended without the planner or the file watcher having seen it (no harvest_state.json, no handed-out log)
    is one from before them, the per-file Step 4's or the original loops', and is left as it is."""
    runs = []
    for working_dir in _calibration_dir(calibration).glob("run*"):
        number = working_dir.name[len("run"):]
        if not number.isdigit() or not (working_dir / RUN_START_LOG_NAME).exists():
            continue
        known = (working_dir / HARVEST_STATE_FILE).exists() or (working_dir / HANDED_OUT_LOG_NAME).exists()
        if not known and (working_dir / RUN_END_LOG_NAME).exists():
            continue
        if not (working_dir / CLOSED_FILE).exists():
            runs.append(int(number))
    return sorted(runs)


def step3_outputs(working_dir, calib_config):
    """Every Step 3 output in a run's directory, found by its job's witness file beside it."""
    conf = calib_config["step_4_config"]
    witness_name, output_name = conf["step_3_witness_suffix"], conf["step_3_root_filename"]
    return {witness.with_name(output_name) for witness in Path(working_dir).rglob(witness_name)}


def _output_lumisections(output):
    """The LS a Step 3 output holds, or None while it has no lineage: the one place they're read, so that another
    source (edmFileUtil on the output, say) could replace the lineage."""
    record = lineage.read(output)
    return None if record is None else frozenset(record["lumisections"])


def record_handed_out(working_dir, file_path, lumisections):
    """Note that one of the run's input files was handed out for processing, with its LS: one line, appended. It's
    in flight from then on until its done marker (write_done_marker) is written."""
    path = Path(working_dir) / HANDED_OUT_LOG_NAME
    line = json.dumps({"file": str(file_path), "lumisections": sorted(lumisections)}) + "\n"
    if path.exists() and not path.read_bytes().endswith(b"\n") and path.stat().st_size > 0:
        line = "\n" + line  # after a line a crash cut short: only that one is lost, not this one too
    with open(path, "a", encoding="utf-8") as log:
        log.write(line)


def read_handed_out(working_dir):
    """{file: its LS} for every file handed out, {} before any. A line cut short by a crash is left out."""
    path = Path(working_dir) / HANDED_OUT_LOG_NAME
    if not path.exists():
        return {}

    handed_out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
            handed_out[entry["file"]] = frozenset(entry["lumisections"])
        except (ValueError, KeyError, TypeError):
            continue
    return handed_out


def file_key(file_path):
    """What an input file's records in .ngt-results are named after: its done marker, and its steps' results
    (run_step.result_path)."""
    return hashlib.sha1(str(file_path).encode("utf-8")).hexdigest()[:12]


def done_marker_path(working_dir, file_path):
    return Path(working_dir) / RESULTS_DIR_NAME / f"done-{file_key(file_path)}.json"


def write_done_marker(working_dir, file_path, status):
    """Record, atomically, that a handed-out file's processing is over, however it went (one of DONE_STATUSES)."""
    if status not in DONE_STATUSES:
        raise ValueError(f"a done marker's status is one of {', '.join(DONE_STATUSES)}, not {status!r}")
    marker = {"file": str(file_path), "status": status, "at": _now()}
    return _write_json(done_marker_path(working_dir, file_path), marker)


def read_run_end(working_dir):
    """runEnd.log: None until it's written, {} if it's empty (the original loops', an older run's) or not JSON, else
    what it says (step2.mark_run_ended's JSON: reason, ended_at, last_ls_oms, ...)."""
    path = Path(working_dir) / RUN_END_LOG_NAME
    if not path.exists():
        return None

    text = path.read_text(encoding="utf-8").strip()
    try:
        content = json.loads(text) if text else {}
    except ValueError:
        content = {}
    return content if isinstance(content, dict) else {}


def read_harvest_state(working_dir):
    content = _read_json(Path(working_dir) / HARVEST_STATE_FILE)
    return content if isinstance(content, dict) else {}


def read_record(job_dir):
    """A harvest job directory's records, or None if the planner planned nothing there (the per-file Step 4's)."""
    job_dir = Path(job_dir)
    batch = _read_json(job_dir / BATCH_FILE)
    if not isinstance(batch, dict):
        return None
    return HarvestRecord(job_dir=job_dir, batch=batch, result=_read_json(job_dir / RESULT_FILE),
                         uploaded=_read_json(job_dir / UPLOADED_FILE), started=_read_json(job_dir / STARTED_FILE),
                         upload_failures=_read_json(job_dir / UPLOAD_FAILURES_FILE))


def read_records(working_dir):
    records = (read_record(job_dir) for job_dir in sorted(Path(working_dir).glob(f"{HARVEST_JOB_PREFIX}_*")))
    return tuple(record for record in records if record is not None)


def write_result(job_dir, payload, sha256, lumisections):
    """Record, atomically, what a harvest made: payload is its path, or None if the harvester wrote none."""
    result = {"payload": None if payload is None else str(payload), "sha256": sha256,
              "lumisections": sorted(lumisections), "finished_at": _now()}
    return _write_json(Path(job_dir) / RESULT_FILE, result)


def write_uploaded(job_dir, since, sha256):
    """Record, atomically, that a harvest's payload was uploaded."""
    return _write_json(Path(job_dir) / UPLOADED_FILE, {"since": since, "sha256": sha256, "uploaded_at": _now()})


def record_harvest_start(job_dir):
    """Count, in started.json, one more harvest of a batch starting: what its MAX_ATTEMPTS are counted in, so that a
    batch planned again without ever starting isn't charged for it."""
    started = _read_json(Path(job_dir) / STARTED_FILE) or {}
    return _write_json(Path(job_dir) / STARTED_FILE, {"attempts": started.get("attempts", 0) + 1, "at": _now()})


def record_upload_failure(job_dir, error):
    """Count, in upload_failures.json, one more failed upload of a harvest's payload: after MAX_UPLOAD_FAILURES it's
    given up, so that one the conditions DB keeps refusing doesn't hold every later upload DAG run up."""
    failures = _read_json(Path(job_dir) / UPLOAD_FAILURES_FILE) or {}
    content = {"failures": failures.get("failures", 0) + 1, "last_error": str(error)[:500], "at": _now()}
    return _write_json(Path(job_dir) / UPLOAD_FAILURES_FILE, content)


def gather_run_state(calibration, run_number):
    """A run's state, read from its directory without changing anything: see RunState."""
    calib_config = config.load_calibration_config(calibration)
    working_dir = run_dir(calibration, run_number)

    outputs, pending = {}, set()
    for output in step3_outputs(working_dir, calib_config):
        lumisections = _output_lumisections(output)
        if lumisections is None:
            pending.add(str(output))  # Step 3 writes the lineage once its job, which touches the witness, is over
        elif output.exists():
            outputs[str(output)] = lumisections

    handed_out = read_handed_out(working_dir)
    done = frozenset(path for path in handed_out if done_marker_path(working_dir, path).exists())
    return RunState(
        calibration=calibration,
        run_number=int(run_number),
        working_dir=working_dir,
        outputs=outputs,
        pending_outputs=frozenset(pending),
        handed_out=handed_out,
        done=done,
        run_end=read_run_end(working_dir),
        records=read_records(working_dir),
        harvest_state=read_harvest_state(working_dir),
        timed_out=_timed_out(working_dir, calib_config),
    )


def _timed_out(working_dir, calib_config):
    """Whether step_4_config.timeoutSeconds have passed since the run's start (runStart.log), as the original loops'
    Step 4 counts them: then files still in flight, whose done marker may never come, stop holding the run's end back."""
    try:
        start = datetime.fromisoformat(Path(working_dir, RUN_START_LOG_NAME).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    timeout = (calib_config.get("step_4_config") or {}).get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS)
    return (datetime.now(timezone.utc) - start).total_seconds() > timeout


# --- windows ----------------------------------------------------------------------------------------------------------


def candidate_windows(state, policy):
    """The windows a pass looks at, by end, before thresholds and the hook: the grid's, or the rolling ones (those
    made before, then the new ones), then the run-end window. None without an anchor or anything available."""
    if state.anchor is None or state.newest is None:
        return []
    windows = _grid_windows(state, policy) if policy.harvest_interval.grid else _rolling_windows(state, policy)
    run_end = _run_end_window(state, policy)
    if run_end is not None:
        windows.add(run_end)
    return sorted(windows, key=_order)


def _window(state, policy, end, kind):
    """The window ending at `end`: from_run_start, the whole run so far, from the lowest LS known, which a late file
    can still lower; last_ls, that many LS long, never starting before the anchor, or, below it, before LS 1."""
    if policy.size is None:
        return Window(min(state.lowest_known, end), end, kind)
    floor = state.anchor if end >= state.anchor else 1
    return Window(max(floor, end - policy.size + 1), end, kind)


def _grid_windows(state, policy):
    """The grid's windows ending by N, their ends at L0 - 1 + k*min: from L0 up, and on down from it, for LS that came
    below the anchor after it was frozen (only sized windows need to: whole-run ones start at the lowest LS known)."""
    interval = policy.harvest_interval.min
    ends = list(range(state.anchor - 1 + interval, state.newest + 1, interval))
    if policy.size is not None and state.lowest_known < state.anchor:
        below = range(state.anchor - 1, state.lowest_known - 1, -interval)
        ends.extend(end for end in below if end <= state.newest)
    return {_window(state, policy, end, GRID) for end in ends}


def _rolling_windows(state, policy):
    """The rolling windows made before, then the new ones (_rolling_ends)."""
    windows = {record.window for record in state.records if record.window.kind == ROLLING}
    tiles, rest = _rolling_ends(state, policy)
    windows.update(_window(state, policy, end, ROLLING) for end in tiles + ([rest] if rest is not None else []))
    return windows


def _rolling_ends(state, policy):
    """The ends of the new rolling windows past E, counted in the interval's unit (LS numbers, or LS with data): those
    of the full tiles of `max` units that fit before N, then the rest's, at N, if the rest is at least `min` units (with
    no max, all of it is the rest), else None, the rest waiting for more. ([], None) before the first pass with data."""
    interval = policy.harvest_interval
    if state.rolling_end is None or state.newest is None:
        return [], None
    if interval.unit == UNIT_LS:
        points = range(state.rolling_end + 1, state.newest + 1)
    else:
        points = [ls for ls in sorted(state.ls_available) if ls > state.rolling_end]

    tiles = [] if interval.max is None else [points[k - 1] for k in range(interval.max, len(points) + 1, interval.max)]
    rest = len(points) - len(tiles) * (interval.max or 0)
    return tiles, points[-1] if rest >= interval.min else None


def _run_end_window(state, policy):
    """Once the run is final, the window ending at N, the last LS that has data. Not OMS's last LS: the run's last LS
    can lie past the last with a file for this calibration, and a window ending there would hold too little."""
    if not (policy.run_end_window and state.final) or state.harvest_state.get("run_end_planned"):
        return None
    return _window(state, policy, state.newest, RUN_END)


def _order(window):
    """Windows go by end, then start, a run-end window after another with the same bounds."""
    return window.end, window.start, window.kind == RUN_END


# --- planning harvests ------------------------------------------------------------------------------------------------


def stage_of(available, length, thresholds):
    """The highest of `thresholds` (percentages) that `available` LS out of `length` reach, compared in integers, or
    None below the first."""
    reached = [percent for percent in thresholds if 100 * available >= percent * length]
    return reached[-1] if reached else None


def plan_harvests(state, policy, upload_policy, live=frozenset()):
    """Plan a run's harvests from its state, changing nothing: write_batches records the plan. live: the planning
    passes still going (planned_by), whose batches are in flight. The rules are in the module docstring."""
    available = sorted(state.ls_available)
    previous = {}
    for record in state.records:
        previous.setdefault(_window_key(record.window), []).append(record)
    latest_end = _latest_ends(state.records, upload_policy)
    lowest_due = _lowest_due_iov(state.records, upload_policy)

    progress = _Pass(state, policy)
    approved = []
    for window in candidate_windows(state, policy):
        if progress.passes_over(window):
            continue
        iov = _iov_of(window, _held(state.outputs, window), upload_policy)
        if window.end < latest_end.get(iov, window.end) or iov < lowest_due:  # not even put to the hook
            progress.note(window, _SUPERSEDED)
            continue
        outcome, candidate = _assess(state, policy, window, available, tuple(previous.get(_window_key(window), ())))
        # The hook's one call, after the window and threshold rules and before deduplication (see harvest_hooks),
        # unless the window is past the deadline, a full tile of the interval's max.
        if outcome == _DUE:
            approved_now = progress.past_deadline(window) or policy.trigger_hook(candidate, state, policy)
            outcome = _APPROVED if approved_now else _VETOED
        if outcome == _APPROVED:
            approved.append(candidate)
        progress.note(window, outcome)

    retries, gave_up = _retries(state, live)
    kept = _deduplicate(approved, state.records, upload_policy)
    progress.settle_run_end(approved, kept, state.records, upload_policy)
    new = [_batch(state, candidate) for candidate in kept]
    batches = sorted(retries + new, key=lambda batch: _order(batch.window))
    return HarvestPlan(batches=tuple(batches), gave_up=tuple(gave_up), harvest_state=progress.harvest_state())


def _window_key(window):
    """How records match a window: its bounds and kind, but a run-end window by its kind alone (it's planned once)."""
    return RUN_END if window.kind == RUN_END else window


def _assess(state, policy, window, available, previous):
    """A window's stage and whether that makes it due: the outcome, and the candidate if it's due, for the hook."""
    low, high = bisect.bisect_left(available, window.start), bisect.bisect_right(available, window.end)
    lumisections = available[low:high]
    stage = stage_of(len(lumisections), window.length, policy.min_available_percent)
    if stage is None:
        return _BELOW, None
    if stage <= max((record.threshold for record in previous if not record.failed), default=0):
        return _HARVESTED, None

    files = _inputs(state.outputs, window)
    candidate = HarvestCandidate(window=window, files=files, lumisections_available=frozenset(lumisections),
                                 percent=100 * len(lumisections) // window.length, threshold=stage, previous=previous,
                                 planned_lumisections=_files_lumisections(state.outputs, files))
    return _DUE, candidate


def _inputs(outputs, window):
    """The outputs holding one of the window's LS: one across its edge goes in whole."""
    return frozenset(path for path, lumisections in outputs.items()
                     if any(window.start <= ls <= window.end for ls in lumisections))


def _files_lumisections(outputs, files):
    return frozenset().union(*(outputs[path] for path in files))


def _held(outputs, window):
    """The LS a harvest of the window would hold: its inputs', past its edges too."""
    return _files_lumisections(outputs, _inputs(outputs, window))


class _Pass:
    """What one planning pass changes in harvest_state.json: the anchor, how far the rolling windows got, the windows
    given up, and whether the run's end is handled."""

    def __init__(self, state, policy):
        self.state = state
        self.policy = policy
        self.rolling_end = state.rolling_end
        self.rolling_stopped = False
        self.skipped = list(state.harvest_state.get("skipped", []))
        self.run_end_planned = bool(state.harvest_state.get("run_end_planned"))
        self.run_end_offered = False
        tiles, rest = ([], None) if policy.harvest_interval.grid else _rolling_ends(state, policy)
        self.tiles = frozenset(tiles)
        self.head = rest if rest is not None else max(tiles, default=None)  # the end of the pass's last new window

    def _new_rolling(self, window):
        return window.kind == ROLLING and window.end > self.state.rolling_end

    def passes_over(self, window):
        """Whether this pass leaves the window to the next: a new rolling one, after another stopped them."""
        return self.rolling_stopped and self._new_rolling(window)

    def past_deadline(self, window):
        """Whether the window is a new full tile of the interval's max, which the hook can't hold back."""
        return self._new_rolling(window) and window.end in self.tiles

    def note(self, window, outcome):
        """What a window's outcome changes: the rolling end, the windows given up, whether the run's end is handled."""
        if window.kind == RUN_END:
            self.run_end_offered = True
            # A final run gets nothing more, so a run-end window below its threshold would stay there: it's given up.
            # Approved, it's handled once deduplication has had its say (settle_run_end); vetoed, it comes again.
            self.run_end_planned = outcome in (_BELOW, _HARVESTED, _SUPERSEDED)
            if outcome == _BELOW:
                self.skipped.append([window.start, window.end])
        elif self._new_rolling(window):
            if outcome == _VETOED or (outcome == _BELOW and window.end == self.head):
                self.rolling_stopped = True  # it comes again next pass, and the rolling end stays before it
                return
            if outcome == _BELOW:
                self.skipped.append([window.start, window.end])  # a tile, for good
            self.rolling_end = window.end

    def settle_run_end(self, approved, kept, records, upload_policy):
        """Whether an approved run-end window is handled: planned as a batch of its own, or held already by a harvest
        that finished, or given up before as a run-end batch. Held only by a batch still pending, it waits: if that
        one fails for good, the run-end window harvests the same files once more, as its own batch."""
        candidate = next((candidate for candidate in approved if candidate.run_end), None)
        if candidate is None:
            return
        held = any(record.result is not None and candidate.files <= record.files
                   and _iov(record, upload_policy) == _iov(candidate, upload_policy) for record in records)
        given_up = any(record.failed and record.window.kind == RUN_END for record in records)
        self.run_end_planned = candidate in kept or held or given_up

    def harvest_state(self):
        harvest_state = dict(self.state.harvest_state)
        if self.state.newest is not None:
            harvest_state["anchor"] = self.state.anchor
        if not self.policy.harvest_interval.grid and self.rolling_end is not None:
            harvest_state["rolling_end"] = self.rolling_end

        run_end_planned = self.run_end_planned
        if self.state.final and self.policy.run_end_window and not self.run_end_offered:
            run_end_planned = True  # nothing for a run-end window to hold, or it's planned already
        harvest_state.update(skipped=self.skipped, run_end_planned=run_end_planned)
        return harvest_state


def _retries(state, live):
    """The batches without a result whose planning pass is over (not live): their harvest failed, or never started.
    Each is planned again, the same batch, until MAX_ATTEMPTS harvests of it have started, and then given up."""
    retries, gave_up = [], []
    for record in state.records:
        if not record.pending or (record.planned_by is not None and record.planned_by in live):
            continue
        if record.attempts >= MAX_ATTEMPTS:
            gave_up.append(record)
        else:
            retries.append(_retry(state, record))
    return retries, gave_up


def _retry(state, record):
    return HarvestBatch(
        calibration=state.calibration,
        run_number=state.run_number,
        window=record.window,
        files=record.files,
        lumisections=frozenset(record.batch["lumisections"]),
        percent=record.batch["percent"],
        threshold=record.threshold,
        job_dir=record.job_dir,
        attempts=record.attempts,
        fresh=False,
    )


def _batch(state, candidate):
    """A candidate's batch, in the job directory step4.prepare_harvesting_job will name after the same files."""
    lumisections = candidate.planned_lumisections
    job_name = lineage.job_dir_name(HARVEST_JOB_PREFIX, state.run_number, candidate.files, lumisections)
    return HarvestBatch(
        calibration=state.calibration,
        run_number=state.run_number,
        window=candidate.window,
        files=candidate.files,
        lumisections=lumisections,
        percent=candidate.percent,
        threshold=candidate.threshold,
        job_dir=Path(state.working_dir) / job_name,
    )


def _latest_ends(records, upload_policy):
    """Each IOV's latest window whose payload was uploaded, by its end: what supersedes the windows ending before it."""
    latest_end = {}
    for record in records:
        if record.uploaded is not None:
            iov = _iov(record, upload_policy)
            latest_end[iov] = max(latest_end.get(iov, record.window.end), record.window.end)
    return latest_end


def _lowest_due_iov(records, upload_policy):
    """The lowest IOV a payload may still go to: under last_harvested_ls the run's highest uploaded, as sinces only
    move forward there; else any (0)."""
    if upload_policy.iov != IOV_LAST_LS:
        return 0
    return max((_iov(record, upload_policy) for record in records if record.uploaded is not None), default=0)


def _deduplicate(candidates, records, upload_policy):
    """The candidates whose payload would be new and could be uploaded: see the module docstring."""
    standing = [record for record in records if not record.failed]
    survivors = [candidate for candidate in candidates if not _planned_already(candidate, records)
                 and not _held_already(candidate, standing, upload_policy)]

    # Within the pass, the same files would make the same payload. The later window keeps them, the furthest end (the
    # run-end window, if it's one), at the same since: the same files are the same IOV under iov run and
    # last_harvested_ls. Under first_harvested_ls the earlier one, whose since then covers the later one's LS too.
    keep = {}
    for candidate in sorted(survivors, key=lambda candidate: _order(candidate.window),
                            reverse=upload_policy.iov == IOV_FIRST_LS):
        keep[candidate.files] = candidate
    # Latest first, so that a nest of whole-run windows finds the one holding the others at once.
    unique = sorted(keep.values(), key=lambda candidate: _order(candidate.window), reverse=True)
    kept = []
    for candidate in unique:
        if not any(candidate.files < other.files and _same_iov(candidate, other, upload_policy) for other in unique):
            kept.append(candidate)
    return kept


def _planned_already(candidate, records):
    """Whether a harvest of the very same files was planned before, failed or not: the same files, the same job
    directory, the same payload. Except for the run-end window, whose files a batch that failed for good, of another
    window, are given once more: the run's last chance at its whole."""
    if candidate.run_end:
        records = [record for record in records if not record.failed or record.window.kind == RUN_END]
    return any(candidate.files == record.files for record in records)


def _held_already(candidate, records, upload_policy):
    """Whether a harvest of the candidate's IOV holds its files already, so that its payload would never be uploaded."""
    iov = _iov(candidate, upload_policy)
    return any(candidate.files <= record.files for record in records if _iov(record, upload_policy) == iov)


def _iov(item, upload_policy):
    """The IOV a candidate's, batch's or harvest record's payload goes to: see _iov_of."""
    return _iov_of(item.window, item.planned_lumisections, upload_policy)


def _iov_of(window, lumisections, upload_policy):
    """The IOV the payload of a window whose files hold `lumisections` goes to, within its run, in order: under iov run
    the run's one, 0; under the LS IOVs the LS of its since, the window's first LS or the last its files hold (its end,
    without any) minus since_offset, at least 1."""
    if upload_policy.iov == IOV_RUN:
        return 0
    first_or_last = window.start if upload_policy.iov == IOV_FIRST_LS else max(lumisections, default=window.end)
    return max(1, first_or_last - upload_policy.since_offset)


def _same_iov(candidate, other, upload_policy):
    return _iov(candidate, upload_policy) == _iov(other, upload_policy)


def write_batches(state, plan, planned_by=None):
    """Record a plan: each batch's batch.json, with the pass that planned it (planned_by, the caller's name for it),
    the batches given up marked failed, and harvest_state.json. A fresh batch in a job directory with harvests counted
    already (the run-end window's, of a batch given up) starts its count again."""
    planned_at = _now()
    for batch in plan.batches:
        if batch.fresh:
            (batch.job_dir / STARTED_FILE).unlink(missing_ok=True)
        _write_json(batch.job_dir / BATCH_FILE, batch.as_json(planned_at, planned_by))
    for record in plan.gave_up:
        _write_json(record.job_dir / BATCH_FILE, dict(record.batch, status=FAILED))
    _write_json(Path(state.working_dir) / HARVEST_STATE_FILE, plan.harvest_state)


# --- uploads ----------------------------------------------------------------------------------------------------------


def since_for(calibration, run_number, upload_policy, item=None):
    """The since a payload is uploaded at: under iov run the run number, as it's given (None for BeamSpot, as the
    original loops have it), under the LS IOVs run << 32 | its IOV's LS (_iov_of), of `item`, the batch or harvest
    record whose payload it is."""
    if upload_policy.iov != IOV_RUN:
        return int(run_number) << 32 | _iov(item, upload_policy)
    return None if "BeamSpot" in calibration else run_number


def plan_uploads(state, upload_policy):
    """The run's payloads to upload, at most one per IOV, in ascending order of IOV: the rule is the module
    docstring's."""
    payloads = [record for record in state.records if record.payload is not None]
    uploaded = [record for record in payloads if record.uploaded is not None]
    waiting = [record for record in payloads if record.uploaded is None and not record.upload_given_up]
    lowest_due = _lowest_due_iov(uploaded, upload_policy)

    marked = []
    for record in sorted(waiting, key=lambda record: _upload_order(record, upload_policy)):
        if _iov(record, upload_policy) < lowest_due:
            continue
        reference = _reference(record, marked, uploaded, upload_policy)
        if reference is not None and _behind(record, reference):
            continue
        if not _same_bytes_uploaded(record, uploaded, upload_policy):
            marked.append(record)

    last = {}  # by IOV, as walked
    for record in marked:
        last[_iov(record, upload_policy)] = record
    return [UploadItem(run_number=state.run_number, job_dir=record.job_dir, window=record.window,
                       payload=record.payload, sha256=record.sha256,
                       since=since_for(state.calibration, state.run_number, upload_policy, record))
            for record in last.values()]


def _upload_order(record, upload_policy):
    """By IOV, and within one the oldest first: by window end, then LS, then harvest."""
    return _iov(record, upload_policy), record.window.end, len(record.lumisections), record.finished_at


def _reference(record, marked, uploaded, upload_policy):
    """The closest IOV at or before the payload's own: its last marked payload, else its latest uploaded. None for
    the run's first."""
    iov = _iov(record, upload_policy)
    earlier = [other for other in marked + uploaded if _iov(other, upload_policy) <= iov]
    if not earlier:
        return None
    closest = max(_iov(other, upload_policy) for other in earlier)
    marked_there = [other for other in marked if _iov(other, upload_policy) == closest]
    if marked_there:
        return marked_there[-1]
    uploaded_there = [other for other in uploaded if _iov(other, upload_policy) == closest]
    return max(uploaded_there, key=lambda other: (other.uploaded.get("uploaded_at") or "", other.window.end,
                                                  len(other.lumisections)))


def _behind(record, reference):
    return len(record.lumisections) < len(reference.lumisections) or record.window.end < reference.window.end


def _same_bytes_uploaded(record, uploaded, upload_policy):
    iov = _iov(record, upload_policy)
    return record.sha256 is not None and any(other.sha256 == record.sha256 for other in uploaded
                                             if _iov(other, upload_policy) == iov)


def upload_allowed(state, job_dir, upload_policy):
    """Whether job_dir's payload is one plan_uploads would upload now: checked again just before the upload, so that
    a retry a newer payload has overtaken, or an old task cleared by hand, uploads nothing. job_dir may be relative,
    as a command line typed in the run's directory has it."""
    job_dir = Path(job_dir).resolve()
    return any(item.job_dir.resolve() == job_dir for item in plan_uploads(state, upload_policy))


# --- a calibration's runs ---------------------------------------------------------------------------------------------


def plan_calibration(calibration, planned_by=None, live=frozenset()):
    """Plan and record the harvests of the calibration's open runs: the harvest DAG's first task. planned_by names this
    pass in the batches it plans; live are the passes still going, whose batches are in flight (pending_planners
    says which to ask about). Returns (run, job directory) for each batch, by run and window end, as pending_uploads
    does: what run_step.harvest_batch is given."""
    policy, upload_policy = _policies(calibration)
    batches = []
    for run_number, state in _open_run_states(calibration):
        plan = plan_harvests(state, policy, upload_policy, live)
        write_batches(state, plan, planned_by)

        if state.ended and state.in_flight and state.timed_out:
            logging.warning(f"[{calibration} run {run_number}] timed out with {len(state.in_flight)} file(s) still in "
                            f"flight, planned without them: {', '.join(sorted(state.in_flight)[:5])}")
        for record in plan.gave_up:
            logging.warning(f"[{calibration} run {run_number}] {record.job_dir.name} failed {record.attempts} times: "
                            "given up")
        for batch in plan.batches:
            logging.info(f"[{calibration} run {run_number}] harvest LS {batch.window.start}-{batch.window.end} "
                         f"({batch.window.kind}, {batch.threshold}%) in {batch.job_dir.name}")
        batches.extend((run_number, str(batch.job_dir)) for batch in plan.batches)
    return batches


def pending_planners(calibration):
    """The planning passes (planned_by) of the batches of the calibration's open runs still without a result: those
    that may still be harvesting them, for the caller to say which are (plan_calibration's live)."""
    return {record.planned_by for _, state in _open_run_states(calibration) for record in state.records
            if record.pending and record.planned_by is not None}


def pending_uploads(calibration):
    """(run, job directory) for every payload of the calibration's open runs to upload now, by run and IOV, including
    those whose upload failed in an earlier upload DAG run, until they're given up."""
    _, upload_policy = _policies(calibration)
    pending = []
    for run_number, state in _open_run_states(calibration):
        for record in state.records:
            if record.payload is not None and record.upload_given_up and record.uploaded is None:
                logging.warning(f"[{calibration} run {run_number}] {record.job_dir.name}'s upload failed "
                                f"{MAX_UPLOAD_FAILURES} times: given up")
        pending.extend((run_number, str(item.job_dir)) for item in plan_uploads(state, upload_policy))
    return pending


def close_finished_runs(calibration):
    """Close the calibration's runs that are over for good, so that they're never planned again: final, the run-end
    window planned (or off), and nothing left to harvest, retry or upload. Returns the runs closed."""
    policy, upload_policy = _policies(calibration)
    closed = []
    for run_number, state in _open_run_states(calibration):
        if not state.final:
            continue
        plan = plan_harvests(state, policy, upload_policy)
        run_end_handled = plan.harvest_state["run_end_planned"] or not policy.run_end_window
        if run_end_handled and not (plan.batches or plan.gave_up or plan_uploads(state, upload_policy)):
            # Its own file: the harvest DAG may be rewriting harvest_state.json meanwhile.
            _write_json(Path(state.working_dir) / CLOSED_FILE, {"closed_at": _now()})
            logging.info(f"[{calibration} run {run_number}] closed: nothing left to harvest or upload")
            closed.append(run_number)
    return closed


def _open_run_states(calibration):
    """(run, its state) for each open run whose state could be read: one whose directory can't be is logged and left
    for the next pass, so that it doesn't stop the others' planning."""
    for run_number in open_runs(calibration):
        try:
            state = gather_run_state(calibration, run_number)
        except (OSError, ValueError, KeyError, TypeError):
            logging.exception(f"[{calibration} run {run_number}] its state can't be read: left for the next pass")
            continue
        yield run_number, state


def _policies(calibration):
    calib_config = config.load_calibration_config(calibration)
    return policy_from_config(calib_config), upload_policy_from_config(calib_config)


# --- helpers ----------------------------------------------------------------------------------------------------------


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _read_json(path):
    """A JSON file's content, or None if it's missing or unreadable."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path, content):
    """Write a JSON file atomically, as run_step's results and lineage are: a reader sees all of it or nothing."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(content, indent=2, sort_keys=True), encoding="utf-8")
    partial.replace(path)
    return content


def _now():
    return datetime.now(timezone.utc).isoformat()

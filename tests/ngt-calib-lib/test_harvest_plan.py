"""Tests for ngt_calibration_loop.harvest_plan: the windows a run's harvests cover (a fixed grid, rolling ones, the
run-end window), their thresholds, the hook, deduplication per IOV, retries, which payloads get uploaded, and the
records the planner reads and writes. Mostly pure, on RunStates built here, whose paths are never touched; the tests
that go through a run's directory use isolated_env (see conftest.py).
"""

import dataclasses
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ngt_calibration_loop import config, harvest_hooks, harvest_plan, lineage, run_step, step4
from ngt_calibration_loop.harvest_plan import (HarvestInterval, HarvestPolicy, HarvestPolicyError, HarvestRecord,
                                               RunState, UploadPolicy, WindowRange)

CALIBRATION = "EcalPedestals"
RUN = 403634
WORKING_DIR = Path("data") / CALIBRATION / f"run{RUN}"
BY_RUN, BY_FIRST_LS = UploadPolicy(iov="run"), UploadPolicy(iov="first_harvested_ls")
BY_LAST_LS = UploadPolicy(iov="last_harvested_ls", since_offset=5)


def _output(*lumisections):
    """A Step 3 output's path, named after the LS it holds."""
    return str(WORKING_DIR / f"alcaPromptJob_LS{min(lumisections):04d}To{max(lumisections):04d}" / "out.root")


def _one_per_ls(lumisections):
    return {_output(ls): frozenset({ls}) for ls in lumisections}


def _state(outputs=None, **fields):
    return RunState(calibration=CALIBRATION, run_number=RUN, working_dir=WORKING_DIR, outputs=outputs or {}, **fields)


def _sized(size, interval, strict=False, **fields):
    """Windows of `size` LS, ending every `interval` LS: on a fixed grid if strict, else rolling, a backlog in tiles of
    `interval` LS."""
    return HarvestPolicy(window_range=WindowRange(size),
                         harvest_interval=HarvestInterval(min=interval, max=interval, grid=strict), **fields)


def _windows(plan):
    return [(batch.window.start, batch.window.end) for batch in plan.batches]


def _result(batch, payload=True, finished_at="0"):
    """A harvest's result.json, as write_result writes it: with a payload, unless payload=False."""
    return {"payload": str(batch.job_dir / "payload.db") if payload else None,
            "sha256": f"sha256 of {sorted(batch.files)}" if payload else None,
            "lumisections": sorted(batch.lumisections), "finished_at": finished_at}


def _after(state, plan, result=_result):
    """The state once the plan is recorded and its harvests have run, one start each: result(batch) is each one's
    result.json, None for a harvest that failed."""
    records = {record.job_dir: record for record in state.records}
    for batch in plan.batches:
        records[batch.job_dir] = HarvestRecord(batch.job_dir, batch.as_json("planned"), result=result(batch),
                                               started={"attempts": batch.attempts + 1})
    for record in plan.gave_up:
        records[record.job_dir] = dataclasses.replace(record, batch=dict(record.batch, status="failed"))
    return dataclasses.replace(state, records=tuple(records.values()), harvest_state=plan.harvest_state)


def _uploaded(state, items):
    """The state once these uploads went through."""
    since = {item.job_dir: item.since for item in items}
    records = []
    for record in state.records:
        if record.job_dir in since:
            record = dataclasses.replace(record, uploaded={"since": since[record.job_dir], "sha256": record.sha256})
        records.append(record)
    return dataclasses.replace(state, records=tuple(records))


def _record(start, end, files, payload=True, uploaded=False, kind="grid", sha256=None, finished_at="0", threshold=100):
    """A finished harvest of `files` (one letter each, of one LS each, from `start` on) over [start, end]."""
    lumisections = list(range(start, start + len(files)))
    files = sorted(WORKING_DIR / f"{name}.root" for name in files)
    job_dir = WORKING_DIR / f"harvestJob_LS{start}To{end}_{len(files)}_{kind}_{threshold}"
    batch = {"window": [start, end], "kind": kind, "files": [str(path) for path in files], "threshold": threshold,
             "lumisections": lumisections}
    sha256 = sha256 or f"sha256 of {start}-{end} {len(files)}"
    result = {"payload": str(job_dir / "payload.db") if payload else None, "sha256": sha256 if payload else None,
              "lumisections": lumisections, "finished_at": finished_at}
    return HarvestRecord(job_dir, batch, result=result, uploaded={"sha256": sha256} if uploaded else None)


def _all_uploaded(state):
    """The state once every payload made so far was uploaded, as the upload DAG does seconds after each harvest."""
    records = [dataclasses.replace(record, uploaded={"since": RUN, "sha256": record.sha256})
               if record.payload is not None and record.uploaded is None else record for record in state.records]
    return dataclasses.replace(state, records=tuple(records))


# --- windows ----------------------------------------------------------------------------------------------------------


def _passes(policy, newest_ls):
    """The windows each pass harvests, every LS there up to each N of newest_ls in turn."""
    state, harvested = _state(), []
    for newest in newest_ls:
        state = dataclasses.replace(state, outputs=_one_per_ls(range(1, newest + 1)))
        plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
        harvested.append(_windows(plan))
        state = _after(state, plan)
    return harvested


def test_rolling_windows_are_full_tiles_of_max_and_a_rest_below_min_waits():
    """min = max = 10, windows of 10 LS, passes once N is 13, 27, 33, 58: each pass's windows end every 10 LS past
    the last one's, as many as fit, and the LS past them wait."""
    assert _passes(_sized(10, 10), [13, 27, 33, 58]) == [[(1, 10)], [(11, 20)], [(21, 30)], [(31, 40), (41, 50)]]


def test_with_no_max_a_rolling_window_ends_at_the_newest_lumisection_once_min_ls_on():
    policy = HarvestPolicy(window_range=WindowRange(10), harvest_interval=HarvestInterval(min=10))
    assert _passes(policy, [13, 27, 33, 58]) == [[(4, 13)], [(18, 27)], [], [(49, 58)]]


@pytest.mark.parametrize("newest, ends", [(47, [25, 40]), (52, [25, 40, 52])])
def test_a_rest_of_at_least_min_makes_one_more_window_ending_at_the_newest_lumisection(newest, ends):
    """min 10, max 15, the last window ending at 10: tiles end at 25 and 40, and 41-47, 7 LS, wait; 41-52 don't."""
    policy = HarvestPolicy(window_range=WindowRange(10), harvest_interval=HarvestInterval(min=10, max=15))
    state = _state(_one_per_ls(range(1, newest + 1)), harvest_state={"anchor": 1, "rolling_end": 10})
    assert [window.end for window in harvest_plan.candidate_windows(state, policy)] == ends


@pytest.mark.parametrize("unit, ends", [("ls", [5, 10, 15, 20]), ("processed_ls", [5, 15, 20])])
def test_the_interval_counts_lumisection_numbers_or_lumisections_with_data(unit, ends):
    """LS 6-10 have no data: counted in LS numbers, a window ends there all the same; counted in LS with data, not."""
    policy = HarvestPolicy(harvest_interval=HarvestInterval(unit=unit, min=5, max=5))
    state = _state(_one_per_ls([*range(1, 6), *range(11, 21)]))
    assert [window.end for window in harvest_plan.candidate_windows(state, policy)] == ends


def test_a_multi_ls_file_moves_the_interval_on_by_all_of_its_lumisections():
    """One file holding LS 1-7, then one holding 8-15: with min 10 and no max, a window once N is 15, ending there."""
    policy = HarvestPolicy(harvest_interval=HarvestInterval(min=10))
    first = _state({_output(1, 7): frozenset(range(1, 8))})
    assert harvest_plan.plan_harvests(first, policy, BY_RUN).batches == ()
    both = dataclasses.replace(first, outputs={**first.outputs, _output(8, 15): frozenset(range(8, 16))})
    assert _windows(harvest_plan.plan_harvests(both, policy, BY_RUN)) == [(1, 15)]


@pytest.mark.parametrize("strict", [True, False], ids=["grid", "rolling"])
def test_a_backlog_is_harvested_in_several_windows_at_once(strict):
    policy = _sized(10, 10, strict=strict)
    plan = harvest_plan.plan_harvests(_state(_one_per_ls(range(1, 101))), policy, BY_RUN)

    assert _windows(plan) == [(start, start + 9) for start in range(1, 101, 10)]
    assert len({batch.job_dir for batch in plan.batches}) == 10


def test_the_grids_partial_tail_waits():
    policy = _sized(10, 10, strict=True)
    plan = harvest_plan.plan_harvests(_state(_one_per_ls(range(1, 26))), policy, BY_RUN)
    assert _windows(plan) == [(1, 10), (11, 20)]


@pytest.mark.parametrize("upload_policy, harvested_again", [(BY_FIRST_LS, True), (BY_RUN, False), (BY_LAST_LS, False)],
                         ids=["first_ls", "run", "last_ls"])
def test_a_late_lumisection_fills_an_old_grid_window(upload_policy, harvested_again):
    """Under first_harvested_ls the window is an IOV of its own, so it's harvested again at its next threshold; under
    iov run its payload would be behind the later window's upload, never to go; under last_harvested_ls its IOV, LS 5,
    is below the one uploaded, LS 15, and sinces only move forward."""
    policy = _sized(10, 10, strict=True, min_available_percent=(50, 100))
    state = _state(_one_per_ls(set(range(1, 21)) - {5}))
    first = harvest_plan.plan_harvests(state, policy, upload_policy)
    assert [(batch.window.start, batch.threshold) for batch in first.batches] == [(1, 50), (11, 100)]

    state = dataclasses.replace(_all_uploaded(_after(state, first)), outputs=_one_per_ls(range(1, 21)))  # LS 5, late
    second = harvest_plan.plan_harvests(state, policy, upload_policy)
    expected = [(1, 100)] if harvested_again else []
    assert [(batch.window.start, batch.threshold) for batch in second.batches] == expected


def test_each_threshold_harvests_a_window_again_once():
    policy = _sized(10, 10, strict=True, min_available_percent=(50, 100))
    passes = [(range(7, 11), []), (range(6, 11), [50]), (range(2, 11), []), (range(1, 11), [100]), (range(1, 11), [])]

    state = _state(handed_out={f"/eos/raw/ls{ls}.root": frozenset({ls}) for ls in range(1, 11)})
    for lumisections, thresholds in passes:
        state = dataclasses.replace(state, outputs=_one_per_ls(lumisections))
        plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
        assert [batch.threshold for batch in plan.batches] == thresholds, f"LS {lumisections}"
        state = _after(state, plan)


def test_a_rolling_tile_below_its_first_threshold_is_skipped_for_good_but_the_last_window_waits():
    policy = _sized(10, 10, min_available_percent=(50, 100))
    state = _state(_one_per_ls([1, 2] + list(range(11, 21)) + [30]))  # [1, 10] has 20%, [11, 20] all, [21, 30] 10%
    first = harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)
    assert _windows(first) == [(11, 20)]
    assert (first.harvest_state["skipped"], first.harvest_state["rolling_end"]) == ([[1, 10]], 20)

    # [1, 10] fills up, but it's never offered again; [21, 30], the window ending at N, waits for its threshold.
    state = dataclasses.replace(_after(state, first), outputs=_one_per_ls(list(range(1, 21)) + [30]))
    second = harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)
    assert second.batches == ()
    state = dataclasses.replace(_after(state, second), outputs=_one_per_ls(range(1, 31)))
    assert _windows(harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)) == [(21, 30)]


def test_a_vetoed_rolling_window_ends_the_pass_and_comes_again():
    vetoes = [(11, 25)]

    def veto_once(candidate, state, policy):
        window = (candidate.window.start, candidate.window.end)
        if window in vetoes:
            vetoes.remove(window)
            return False
        return True

    policy = HarvestPolicy(window_range=WindowRange(15), harvest_interval=HarvestInterval(min=10, max=20),
                           trigger_hook=veto_once)
    state = _state(_one_per_ls(range(1, 26)), harvest_state={"anchor": 1, "rolling_end": 10})
    first = harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)
    assert first.batches == () and first.harvest_state["rolling_end"] == 10

    assert _windows(harvest_plan.plan_harvests(_after(state, first), policy, BY_FIRST_LS)) == [(11, 25)]


def test_a_full_tile_of_max_is_past_the_hooks_deadline():
    """min 10, max 20, a hook that vetoes everything: LS 11-25 wait for it, but a tile of 20, LS 11-30, doesn't."""
    asked = []

    def never(candidate, state, policy):
        asked.append((candidate.window.start, candidate.window.end))
        return False

    policy = HarvestPolicy(harvest_interval=HarvestInterval(min=10, max=20), trigger_hook=never)
    state = _state(_one_per_ls(range(1, 26)), harvest_state={"anchor": 1, "rolling_end": 10})
    assert harvest_plan.plan_harvests(state, policy, BY_RUN).batches == () and asked == [(1, 25)]

    asked.clear()
    state = dataclasses.replace(state, outputs=_one_per_ls(range(1, 31)))
    assert _windows(harvest_plan.plan_harvests(state, policy, BY_RUN)) == [(1, 30)] and asked == []


def test_the_hook_is_not_asked_about_a_window_whose_payload_could_never_be_uploaded():
    """Under iov run, once [11, 20] is uploaded, [1, 10] filling up is no longer due: no harvest, and no question."""
    asked = []

    def recording(candidate, state, policy):
        asked.append((candidate.window.start, candidate.window.end, candidate.threshold))
        return True

    policy = _sized(10, 10, strict=True, min_available_percent=(50, 100), trigger_hook=recording)
    state = _state(_one_per_ls(set(range(1, 21)) - {5}))
    first = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert asked == [(1, 10, 50), (11, 20, 100)]

    asked.clear()
    state = dataclasses.replace(_all_uploaded(_after(state, first)), outputs=_one_per_ls(range(1, 21)))  # LS 5, late
    assert harvest_plan.plan_harvests(state, policy, BY_RUN).batches == ()
    assert asked == []


def test_a_later_window_harvested_but_not_uploaded_supersedes_nothing():
    """A partial payload may never go: [11, 20] at 50% and [21, 30] at 50% are both behind [1, 10]'s upload, with
    fewer LS. Were [11, 20] at 100% passed over for [21, 30], nothing would be uploaded after [1, 10]."""
    policy = _sized(10, 10, strict=True, min_available_percent=(50, 100))
    uploaded = _record(1, 10, "abcdefghij", uploaded=True)
    halves = (_record(11, 20, "klmno", threshold=50), _record(21, 30, "pqrst", threshold=50))
    state = _state(_one_per_ls(range(1, 26)), records=(uploaded,) + halves)
    assert harvest_plan.plan_uploads(state, BY_RUN) == []

    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert [(batch.window.start, batch.window.end, batch.threshold) for batch in plan.batches] == [(11, 20, 100)]


def test_the_anchor_is_the_lowest_lumisection_handed_out_and_stays_put():
    policy = _sized(10, 10, strict=True)
    handed_out = {f"/eos/raw/ls{ls}.root": frozenset({ls}) for ls in range(1246, 1260)}
    state = _state(handed_out=handed_out)
    assert "anchor" not in harvest_plan.plan_harvests(state, policy, BY_RUN).harvest_state  # nothing to plan with yet

    state = dataclasses.replace(state, outputs=_one_per_ls(range(1250, 1256)))
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert _windows(plan) == [(1246, 1255)]  # not from 1250, the lowest available
    assert plan.harvest_state["anchor"] == 1246

    lower = {**handed_out, "/eos/raw/ls1240.root": frozenset({1240})}
    assert dataclasses.replace(_after(state, plan), handed_out=lower).anchor == 1246


def test_a_whole_run_window_takes_in_lumisections_that_came_below_the_first_pass():
    """from_run_start, the default: LS 1250 came first, then 1246-1251. The whole run is from 1246 on, anchor or not."""
    first = _state(_one_per_ls([1250]), handed_out={"/eos/raw/ls1250.root": frozenset({1250})})
    plan = harvest_plan.plan_harvests(first, HarvestPolicy(), BY_RUN)
    assert _windows(plan) == [(1250, 1250)] and plan.harvest_state["anchor"] == 1250

    handed_out = {f"/eos/raw/ls{ls}.root": frozenset({ls}) for ls in range(1246, 1252)}
    later = dataclasses.replace(_after(first, plan), outputs=_one_per_ls(range(1246, 1252)), handed_out=handed_out)
    assert _windows(harvest_plan.plan_harvests(later, HarvestPolicy(), BY_RUN)) == [(1246, 1251)]


def test_the_grid_reaches_down_for_lumisections_that_came_below_its_anchor():
    policy = _sized(4, 4, strict=True)
    state = _state(_one_per_ls(range(1250, 1254)), harvest_state={"anchor": 1250})
    plan = harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)
    assert _windows(plan) == [(1250, 1253)]

    later = dataclasses.replace(_after(state, plan), outputs=_one_per_ls(range(1242, 1254)))
    assert _windows(harvest_plan.plan_harvests(later, policy, BY_FIRST_LS)) == [(1242, 1245), (1246, 1249)]


# --- the run's end ----------------------------------------------------------------------------------------------------


def test_the_run_end_window_bypasses_the_interval_once_the_run_is_final():
    policy = _sized(10, 10)
    state = _state(_one_per_ls(range(1, 26)), harvest_state={"anchor": 1, "rolling_end": 20},
                   run_end={"last_ls_oms": 25})
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert [(batch.window.start, batch.window.end, batch.run_end) for batch in plan.batches] == [(16, 25, True)]
    assert plan.harvest_state["run_end_planned"] is True

    in_flight = dataclasses.replace(state, handed_out={"/eos/raw/ls26.root": frozenset({26})})
    assert harvest_plan.plan_harvests(in_flight, policy, BY_RUN).batches == ()
    assert harvest_plan.plan_harvests(dataclasses.replace(state, run_end=None), policy, BY_RUN).batches == ()


def test_a_run_end_window_below_its_first_threshold_is_given_up():
    """The run is final: nothing more arrives, so it would never reach it. The run's end counts as handled."""
    policy = _sized(10, 10, min_available_percent=(50, 100))
    state = _state(_one_per_ls([*range(1, 15), 21, 22]), harvest_state={"rolling_end": 20}, run_end={})
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)

    assert plan.batches == ()
    assert plan.harvest_state["skipped"] == [[13, 22]]
    assert plan.harvest_state["run_end_planned"] is True


def test_the_run_end_window_ends_at_the_last_lumisection_with_data_not_omss():
    """OMS ended the run at LS 40, but this calibration's files stop at 29: a window ending at 40 would hold nothing,
    and LS 21-29, past the grid's last window, would never be harvested."""
    policy = _sized(10, 10, strict=True)
    state = _state(_one_per_ls(range(1, 30)), run_end={"last_ls_oms": 40})
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert [(batch.window.start, batch.window.end) for batch in plan.batches if batch.run_end] == [(20, 29)]


def test_the_run_end_window_waits_for_a_pending_batch_of_its_files_and_takes_them_over_if_it_fails():
    """[1, 4] is still to be harvested when the run turns final, so the run-end window, with the same files, isn't
    planned then, and isn't handled either: once [1, 4] fails for good, it harvests them once more, as its own."""
    policy = _sized(4, 4, strict=True)
    state = _state(_one_per_ls(range(1, 5)))
    state = _after(state, harvest_plan.plan_harvests(state, policy, BY_RUN), result=lambda batch: None)
    (pending,) = state.records
    state = dataclasses.replace(state, run_end={})  # final, with [1, 4] still to be harvested

    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert [batch.job_dir for batch in plan.batches] == [pending.job_dir]  # the pending one, planned again
    assert plan.harvest_state["run_end_planned"] is False

    failed = dataclasses.replace(pending, batch=dict(pending.batch, status="failed"),
                                 started={"attempts": harvest_plan.MAX_ATTEMPTS})
    state = dataclasses.replace(state, records=(failed,), harvest_state=plan.harvest_state)
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    ((batch,),) = [plan.batches]
    assert (batch.window.kind, batch.files, batch.job_dir, batch.fresh) == ("run_end", failed.files, failed.job_dir, True)
    assert plan.harvest_state["run_end_planned"] is True

    # Given up as the run-end window too: the run's end is handled, with nothing more to plan.
    given_up = HarvestRecord(failed.job_dir, dict(batch.as_json("planned"), status="failed"),
                             started={"attempts": harvest_plan.MAX_ATTEMPTS})
    state = dataclasses.replace(state, records=(given_up,), harvest_state=dict(plan.harvest_state, run_end_planned=False))
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert plan.batches == () and plan.harvest_state["run_end_planned"] is True


def test_a_run_whose_files_in_flight_never_come_is_final_once_it_timed_out():
    state = _state(_one_per_ls(range(51, 58)), handed_out={"/eos/raw/ls58.root": frozenset({58})}, run_end={})
    assert not state.final
    assert dataclasses.replace(state, timed_out=True).final


def test_a_vetoed_run_end_window_comes_again_and_is_planned_once():
    state = _state(_one_per_ls(range(1, 26)), harvest_state={"rolling_end": 20}, run_end={"last_ls_oms": 25})
    vetoing = _sized(10, 10, trigger_hook=lambda candidate, state, policy: False)
    first = harvest_plan.plan_harvests(state, vetoing, BY_RUN)
    assert first.batches == () and first.harvest_state["run_end_planned"] is False

    policy = _sized(10, 10)
    state = _after(state, first)
    second = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert _windows(second) == [(16, 25)]
    assert all(window.kind != "run_end" for window in harvest_plan.candidate_windows(_after(state, second), policy))


def test_only_at_run_end_harvests_nothing_but_the_run_end_window():
    policy = HarvestPolicy(trigger_hook=harvest_hooks.only_at_run_end)
    state = _state(_one_per_ls(range(1, 11)))
    assert harvest_plan.plan_harvests(state, policy, BY_RUN).batches == ()

    plan = harvest_plan.plan_harvests(dataclasses.replace(state, run_end={}), policy, BY_RUN)
    assert [(batch.window.start, batch.window.end, batch.run_end) for batch in plan.batches] == [(1, 10, True)]


@pytest.mark.parametrize(
    "run_end, handed_out, last_ls",
    [
        ({"last_ls_oms": 30}, {"/eos/raw/ls26.root": frozenset({26})}, 30),
        ({"last_ls_oms": 0}, {"/eos/raw/ls26.root": frozenset({26})}, 26),
        ({}, {"/eos/raw/ls26.root": frozenset({26})}, 26),
        ({}, {}, 20),
    ],
)
def test_the_last_lumisection_is_omss_else_the_highest_handed_out_else_the_newest(run_end, handed_out, last_ls):
    assert _state(_one_per_ls(range(1, 21)), handed_out=handed_out, run_end=run_end).last_run_ls == last_ls


# --- deduplication and retries ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("upload_policy, window", [(BY_RUN, (11, 20)), (BY_FIRST_LS, (1, 10)), (BY_LAST_LS, (1, 10))],
                         ids=["run", "first_ls", "last_ls"])
def test_windows_with_the_same_files_are_harvested_once(upload_policy, window):
    """A file holding LS 1-20 is all that two grid windows have. Under iov run the later window keeps it; under
    first_harvested_ls the earlier, whose since then covers both windows' LS; under last_harvested_ls both are the IOV
    of LS 20, and the earlier keeps it as well."""
    policy = _sized(10, 10, strict=True)
    plan = harvest_plan.plan_harvests(_state({_output(1, 20): frozenset(range(1, 21))}), policy, upload_policy)
    assert _windows(plan) == [window]


@pytest.mark.parametrize(
    "upload_policy, one_pass, after_the_second",
    [(BY_RUN, [(11, 20)], []), (BY_FIRST_LS, [(1, 10), (11, 20)], [(1, 10)])],
    ids=["run", "first_ls"],
)
def test_a_window_whose_files_are_a_subset_is_harvested_only_under_first_harvested_ls(upload_policy, one_pass, after_the_second):
    """One file holds LS 1-12, another 13-20: the second window holds the first one's file, and more. Its files are a
    subset of the second's whether both are in one pass or the second was harvested before."""
    outputs = {_output(1, 12): frozenset(range(1, 13)), _output(13, 20): frozenset(range(13, 21))}
    policy = _sized(10, 10, strict=True)
    assert _windows(harvest_plan.plan_harvests(_state(outputs), policy, upload_policy)) == one_pass

    batch = {"window": [11, 20], "kind": "grid", "files": sorted(outputs), "threshold": 100}
    later = _state(outputs, records=(HarvestRecord(WORKING_DIR / "harvestJob_b", batch, result={"payload": None}),))
    assert _windows(harvest_plan.plan_harvests(later, policy, upload_policy)) == after_the_second


def test_a_failed_harvest_is_planned_again_until_max_attempts_have_started_then_given_up():
    policy = _sized(10, 10, strict=True)
    state = _state(_one_per_ls(range(1, 11)))
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    (job_dir,) = [batch.job_dir for batch in plan.batches]

    attempts = [plan.batches[0].attempts]
    for _ in range(harvest_plan.MAX_ATTEMPTS - 1):
        state = _after(state, plan, result=lambda batch: None)
        plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
        assert [(batch.job_dir, batch.fresh) for batch in plan.batches] == [(job_dir, False)]
        attempts.append(plan.batches[0].attempts)
    assert attempts == list(range(harvest_plan.MAX_ATTEMPTS))  # harvests started before each

    state = _after(state, plan, result=lambda batch: None)
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert plan.batches == () and [record.job_dir for record in plan.gave_up] == [job_dir]

    # Marked failed, it isn't planned again from the same files; the next window is.
    state = dataclasses.replace(_after(state, plan), outputs=_one_per_ls(range(1, 21)))
    assert _windows(harvest_plan.plan_harvests(state, policy, BY_FIRST_LS)) == [(11, 20)]


def test_a_batch_planned_again_without_a_harvest_starting_is_never_given_up():
    """A plan task retried, or a DAG run over before its harvests started: no harvest ran, so none counts."""
    policy = _sized(10, 10, strict=True)
    state = _state(_one_per_ls(range(1, 11)))
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    for _ in range(harvest_plan.MAX_ATTEMPTS + 2):
        records = tuple(HarvestRecord(batch.job_dir, batch.as_json("planned")) for batch in plan.batches)
        plan = harvest_plan.plan_harvests(dataclasses.replace(state, records=records), policy, BY_RUN)
        assert len(plan.batches) == 1 and plan.gave_up == ()


def test_a_batch_of_a_pass_still_going_is_in_flight_and_left_alone():
    """With harvest.max_parallel_harvest_plans above 1, another harvest DAG run may still be harvesting a batch: it's
    neither planned again nor charged for it until that run is over."""
    policy = _sized(10, 10, strict=True)
    state = _state(_one_per_ls(range(1, 11)))
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    (batch,) = plan.batches
    record = HarvestRecord(batch.job_dir, batch.as_json("planned", planned_by="run a"), started={"attempts": 1})
    state = dataclasses.replace(state, records=(record,), harvest_state=plan.harvest_state)

    assert harvest_plan.plan_harvests(state, policy, BY_RUN, live={"run a"}).batches == ()
    (retry,) = harvest_plan.plan_harvests(state, policy, BY_RUN, live={"run b"}).batches
    assert (retry.job_dir, retry.attempts, retry.fresh) == (batch.job_dir, 1, False)


def test_a_later_window_without_a_payload_does_not_supersede_an_earlier_ones_harvest():
    """Under iov run, [11, 20] harvested without a payload uploads nothing: [1, 10] filling up is still worth one."""
    policy = _sized(10, 10, strict=True, min_available_percent=(50, 100))
    state = _state(_one_per_ls(set(range(1, 21)) - {5}))
    first = harvest_plan.plan_harvests(state, policy, BY_RUN)
    state = _after(state, first, result=lambda batch: _result(batch, payload=batch.window.start == 1))

    state = dataclasses.replace(state, outputs=_one_per_ls(range(1, 21)))  # LS 5, late
    plan = harvest_plan.plan_harvests(state, policy, BY_RUN)
    assert [(batch.window.start, batch.threshold) for batch in plan.batches] == [(1, 100)]


def test_the_default_policy_harvests_the_whole_run_each_time_its_newest_lumisection_moves_on():
    """Today's behaviour: the whole run so far, never the same files twice, and once more when it's complete."""
    passes = [
        ({1, 2}, False, [(1, 2, "rolling")]),
        ({1, 2}, False, []),
        ({1, 2, 4}, False, [(1, 4, "rolling")]),
        ({1, 2, 3, 4}, True, [(1, 4, "run_end")]),
        ({1, 2, 3, 4}, True, []),
    ]
    policy, upload_policy = harvest_plan.policy_from_config({}), harvest_plan.upload_policy_from_config({})

    state = _state()
    for lumisections, ended, expected in passes:
        state = dataclasses.replace(state, outputs=_one_per_ls(lumisections), run_end={} if ended else None)
        plan = harvest_plan.plan_harvests(state, policy, upload_policy)
        assert [(batch.window.start, batch.window.end, batch.window.kind) for batch in plan.batches] == expected
        state = _after(state, plan)


# --- uploads ----------------------------------------------------------------------------------------------------------


def test_under_iov_run_only_the_newest_payload_is_uploaded():
    """Both are marked, each not behind the one before; of an IOV's marked payloads the last goes."""
    superseded, newest = _record(1, 20, "abc"), _record(1, 30, "abcd")
    no_payload = _record(1, 40, "abcde", payload=False)
    state = _state(records=(_record(1, 10, "ab", uploaded=True), superseded, newest, no_payload))
    (item,) = harvest_plan.plan_uploads(state, BY_RUN)

    assert (item.job_dir, item.since, item.payload) == (newest.job_dir, RUN, newest.payload)
    assert harvest_plan.upload_allowed(state, newest.job_dir, BY_RUN)
    assert not harvest_plan.upload_allowed(state, superseded.job_dir, BY_RUN)


@pytest.mark.parametrize("upload_policy", [BY_RUN, BY_LAST_LS], ids=["run", "last_ls"])
@pytest.mark.parametrize("files, uploaded", [("abc", True), ("cd", True), ("a", False)],
                         ids=["more-lumisections", "as-many", "fewer"])
def test_the_same_window_is_uploaded_again_unless_from_fewer_lumisections(files, uploaded, upload_policy):
    """Under last_harvested_ls too, at the same since: sinces only move forward, but they may stay where they are."""
    again = _record(1, 10, files, kind="run_end", sha256="other bytes", finished_at="1")
    state = _state(records=(_record(1, 10, "ab", uploaded=True), again))
    expected = [again.job_dir] if uploaded else []
    assert [item.job_dir for item in harvest_plan.plan_uploads(state, upload_policy)] == expected


def test_a_payload_with_the_same_bytes_as_the_last_upload_is_not_uploaded():
    state = _state(records=(_record(1, 10, "ab", uploaded=True, sha256="same"), _record(1, 20, "abc", sha256="same")))
    assert harvest_plan.plan_uploads(state, BY_RUN) == []


def test_a_payload_from_fewer_lumisections_than_its_reference_is_skipped_until_one_from_as_many_comes():
    """2026-11-19: a window harvested at 50% after one complete, under iov run, would replace it with less."""
    complete, half = _record(1, 4, "abcd", uploaded=True), _record(5, 8, "ef", threshold=50)
    assert harvest_plan.plan_uploads(_state(records=(complete, half)), BY_RUN) == []

    whole = _record(5, 8, "efgh")
    (item,) = harvest_plan.plan_uploads(_state(records=(complete, half, whole)), BY_RUN)
    assert item.job_dir == whole.job_dir


def test_payloads_are_walked_oldest_first_each_marked_one_the_next_ones_reference():
    """Nothing uploaded yet: [1, 4] is marked, [5, 8] at 50% is behind it, and [5, 8] whole is marked; of the IOV's
    two marked, the last goes."""
    first, half, whole = _record(1, 4, "abcd"), _record(5, 8, "ef", threshold=50), _record(5, 8, "efgh")
    state = _state(records=(whole, half, first))
    assert [item.job_dir for item in harvest_plan.plan_uploads(state, BY_RUN)] == [whole.job_dir]
    assert not harvest_plan.upload_allowed(state, first.job_dir, BY_RUN)


def test_under_first_harvested_ls_a_payload_is_compared_with_the_closest_iov_at_or_before_its_own():
    """[5, 8] at 50% is behind [1, 4], the IOV before it; [9, 12] whole isn't, and goes first; [5, 8] whole, once it
    comes, goes after it, as its reference is still [1, 4]'s: the order of IOVs is the walk's, not the uploads'."""
    first, half, third = _record(1, 4, "abcd", uploaded=True), _record(5, 8, "ef", threshold=50), _record(9, 12, "ijkl")
    items = harvest_plan.plan_uploads(_state(records=(first, half, third)), BY_FIRST_LS)
    assert [(item.job_dir, item.since) for item in items] == [(third.job_dir, RUN << 32 | 9)]

    state = _uploaded(_state(records=(first, half, third)), items)
    whole = _record(5, 8, "efgh")
    items = harvest_plan.plan_uploads(dataclasses.replace(state, records=state.records + (whole,)), BY_FIRST_LS)
    assert [(item.job_dir, item.since) for item in items] == [(whole.job_dir, RUN << 32 | 5)]


def test_under_first_harvested_ls_the_payloads_to_upload_come_in_ascending_order_of_iov():
    later, earlier = _record(9, 12, "ijkl"), _record(1, 4, "abcd")
    items = harvest_plan.plan_uploads(_state(records=(later, earlier)), BY_FIRST_LS)
    assert [item.since for item in items] == [RUN << 32 | 1, RUN << 32 | 9]


def test_a_payload_whose_uploads_were_given_up_is_skipped_and_the_best_older_one_goes_instead():
    """Given up, it's neither uploaded nor anyone's reference."""
    older = _record(1, 10, "ab")
    newest = dataclasses.replace(_record(1, 20, "abc"), upload_failures={"failures": harvest_plan.MAX_UPLOAD_FAILURES})
    (item,) = harvest_plan.plan_uploads(_state(records=(older, newest)), BY_RUN)
    assert item.job_dir == older.job_dir

    retried = dataclasses.replace(newest, upload_failures={"failures": harvest_plan.MAX_UPLOAD_FAILURES - 1})
    items = harvest_plan.plan_uploads(_state(records=(older, retried)), BY_RUN)
    assert [item.job_dir for item in items] == [retried.job_dir]


def test_an_older_payloads_retried_upload_after_a_newer_one_went_through_uploads_nothing():
    """2026-11-04: a retried upload put an older payload over the newer one uploaded in the meantime."""
    older, newer = _record(1, 20, "ab"), _record(1, 30, "abc", uploaded=True)
    state = _state(records=(older, newer))

    assert not harvest_plan.upload_allowed(state, older.job_dir, BY_RUN)
    assert harvest_plan.plan_uploads(state, BY_RUN) == []


def test_under_first_harvested_ls_each_window_uploads_its_newest_payload_at_its_own_since():
    first, first_again, second = _record(1, 10, "ab", uploaded=True), _record(1, 10, "abc"), _record(11, 20, "def")
    unchanged, no_payload = _record(21, 30, "f", uploaded=True), _record(31, 40, "g", payload=False)
    state = _state(records=(second, first_again, first, unchanged, no_payload))
    items = harvest_plan.plan_uploads(state, BY_FIRST_LS)

    assert [(item.job_dir, item.since) for item in items] == [(first_again.job_dir, RUN << 32 | 1),
                                                              (second.job_dir, RUN << 32 | 11)]
    assert harvest_plan.plan_uploads(_uploaded(state, items), BY_FIRST_LS) == []


def test_under_last_harvested_ls_a_payload_below_the_highest_uploaded_since_is_never_uploaded():
    """A retried [1, 10] (LS 5) after [1, 20] (LS 15) went: under first_harvested_ls they'd share LS 1, and [1, 10],
    with fewer LS, would be behind; under last_harvested_ls it has no IOV at or before its own to be behind."""
    older, newer = _record(1, 10, "abcdefghij"), _record(1, 20, "abcdefghijklmnopqrst", uploaded=True)
    state = _state(records=(older, newer))
    assert harvest_plan.plan_uploads(state, BY_LAST_LS) == []
    assert not harvest_plan.upload_allowed(state, older.job_dir, BY_LAST_LS)


def test_under_last_harvested_ls_a_run_is_uploaded_every_interval_at_its_last_lumisection_minus_the_offset():
    """The plan's example: LS 1-47 coming one at a time, min = max = 10, since_offset 5, and then the run's end."""
    policy = HarvestPolicy(harvest_interval=HarvestInterval(min=10, max=10))
    state, uploads = _state(), []
    for newest, ended in [(newest, False) for newest in range(1, 48)] + [(47, True)]:
        state = dataclasses.replace(state, outputs=_one_per_ls(range(1, newest + 1)), run_end={} if ended else None)
        state = _after(state, harvest_plan.plan_harvests(state, policy, BY_LAST_LS))
        items = harvest_plan.plan_uploads(state, BY_LAST_LS)
        uploads += [(item.window.start, item.window.end, item.since - (RUN << 32)) for item in items]
        state = _uploaded(state, items)
    assert uploads == [(1, 10, 5), (1, 20, 15), (1, 30, 25), (1, 40, 35), (1, 47, 42)]


def _since_record(window, held):
    return HarvestRecord(WORKING_DIR / "harvestJob", {"window": list(window), "kind": "rolling",
                                                      "lumisections": list(held)})


@pytest.mark.parametrize(
    "calibration, run, upload_policy, record, since",
    [
        (CALIBRATION, RUN, BY_RUN, None, RUN),
        (CALIBRATION, str(RUN), BY_RUN, None, str(RUN)),  # prepare_harvesting_job's default, as it has always been
        ("BeamSpot", RUN, BY_RUN, None, None),
        ("BeamSpot", str(RUN), BY_FIRST_LS, _since_record((1246, 1255), range(1246, 1256)), RUN << 32 | 1246),
        (CALIBRATION, RUN, UploadPolicy(iov="first_harvested_ls", since_offset=5),
         _since_record((1246, 1255), range(1246, 1256)), RUN << 32 | 1241),
        # The last LS its files hold, one across the window's end included, not the window's end.
        (CALIBRATION, RUN, BY_LAST_LS, _since_record((1246, 1255), range(1246, 1259)), RUN << 32 | 1253),
        (CALIBRATION, RUN, BY_LAST_LS, _since_record((1246, 1255), ()), RUN << 32 | 1250),  # held unknown: its end
        (CALIBRATION, RUN, BY_LAST_LS, _since_record((1, 4), range(1, 5)), RUN << 32 | 1),  # at least LS 1
    ],
)
def test_since_is_the_run_or_an_lumisection_of_the_window_minus_the_offset(calibration, run, upload_policy, record,
                                                                          since):
    assert harvest_plan.since_for(calibration, run, upload_policy, record) == since


# --- the policy -------------------------------------------------------------------------------------------------------


def _config(**step_4_config):
    return {"calibration_name": CALIBRATION, "step_4_config": step_4_config}


EVERY_10_LS = HarvestPolicy(harvest_interval=HarvestInterval(min=10, max=10))


@pytest.mark.parametrize(
    "calibration, policy, upload_policy",
    [
        ("EcalPedestals", EVERY_10_LS, BY_LAST_LS),
        ("BeamSpot", HarvestPolicy(), UploadPolicy()),  # ByLumi: its harvester sets its IOVs itself
        ("SiStripBad", EVERY_10_LS, BY_LAST_LS),
    ],
)
def test_the_calibrations_spell_out_their_policies(isolated_env, calibration, policy, upload_policy):
    """Real window sizes are a physics decision, to be made per calibration: the run-based two harvest the whole run
    every 10 LS and upload it at the last LS harvested minus 5."""
    calib_config = config.load_calibration_config(calibration)
    assert {"harvest", "upload"} <= set(calib_config["step_4_config"])
    assert harvest_plan.policy_from_config(calib_config) == policy
    assert harvest_plan.upload_policy_from_config(calib_config) == upload_policy


def test_without_harvest_or_upload_blocks_the_policies_are_the_defaults():
    assert harvest_plan.policy_from_config(_config()) == HarvestPolicy()
    assert harvest_plan.upload_policy_from_config(_config()) == UploadPolicy()
    assert harvest_plan.policy_from_config(_config(harvest=None)).trigger_hook is harvest_hooks.always


def test_a_harvest_block_is_read_with_its_hook_imported():
    harvest = {"window_range": {"last_ls": 4}, "harvest_interval": {"min": 4, "max": 4, "grid": True},
               "min_available_percent": [50, 100], "trigger_hook": "ngt_calibration_loop.harvest_hooks:only_at_run_end",
               "max_parallel_harvest_jobs": 2, "max_parallel_harvest_plans": 3}
    policy = harvest_plan.policy_from_config(_config(harvest=harvest, upload={"iov": "first_harvested_ls"}))

    assert policy == _sized(4, 4, strict=True, min_available_percent=(50, 100),
                            trigger_hook=harvest_hooks.only_at_run_end, max_parallel_harvest_jobs=2,
                            max_parallel_harvest_plans=3)
    assert harvest_plan.policy_from_config(_config(harvest={"window_range": "from_run_start"})) == HarvestPolicy()
    assert harvest_plan.upload_policy_from_config(_config(upload={"iov": "first_harvested_ls"})) == BY_FIRST_LS


@pytest.mark.parametrize(
    "harvest_interval, expected",
    [
        ({}, HarvestInterval()),
        ({"min": 10}, HarvestInterval(min=10)),
        ({"unit": "processed_ls", "min": 10, "max": 30}, HarvestInterval(unit="processed_ls", min=10, max=30)),
        ({"min": 10, "grid": True}, HarvestInterval(min=10, grid=True)),
    ],
)
def test_a_harvest_interval_takes_the_defaults_for_the_keys_it_leaves_out(harvest_interval, expected):
    policy = harvest_plan.policy_from_config(_config(harvest={"harvest_interval": harvest_interval}))
    assert policy.harvest_interval == expected


@pytest.mark.parametrize(
    "harvest, key",
    [
        ({"window_range": None}, "window_range"),
        ({"window_range": "whole_run"}, "window_range"),
        ({"window_range": {"last_ls": 0}}, "window_range"),
        ({"window_range": {"last_ls": "10"}}, "window_range"),
        ({"window_range": {"last_ls": 4, "from_run_start": True}}, "window_range"),
        ({"harvest_interval": {"unit": "luminosity"}}, "harvest_interval.unit"),
        ({"harvest_interval": {"min": 0}}, "harvest_interval.min"),
        ({"harvest_interval": {"min": 2.5}}, "harvest_interval.min"),
        ({"harvest_interval": {"min": 10, "max": 5}}, "harvest_interval.max"),
        ({"harvest_interval": {"max": "10"}}, "harvest_interval.max"),
        ({"harvest_interval": {"grid": "yes"}}, "harvest_interval.grid"),
        ({"harvest_interval": {"grid": True, "unit": "processed_ls"}}, "harvest_interval.grid"),
        ({"harvest_interval": {"grid": True, "min": 10, "max": 20}}, "harvest_interval.grid"),
        ({"min_available_percent": []}, "min_available_percent"),
        ({"min_available_percent": [100, 50]}, "min_available_percent"),
        ({"min_available_percent": [50, 50]}, "min_available_percent"),
        ({"min_available_percent": [0, 100]}, "min_available_percent"),
        ({"min_available_percent": [50, 101]}, "min_available_percent"),
        ({"min_available_percent": [True]}, "min_available_percent"),
        ({"min_available_percent": 50}, "min_available_percent"),
        ({"run_end_window": 1}, "run_end_window"),
        ({"trigger_hook": "ngt_calibration_loop.harvest_hooks"}, "trigger_hook"),
        ({"trigger_hook": "ngt_calibration_loop.harvest_hooks:no_such_hook"}, "trigger_hook"),
        ({"trigger_hook": "no_such_module:always"}, "trigger_hook"),
        ({"trigger_hook": "ngt_calibration_loop.harvest_hooks:__doc__"}, "trigger_hook"),
        ({"max_parallel_harvest_jobs": 0}, "max_parallel_harvest_jobs"),
        ({"max_parallel_harvest_plans": 0}, "max_parallel_harvest_plans"),
        ({"max_parallel_harvest_plans": True}, "max_parallel_harvest_plans"),
        ({"min_period_seconds": -1}, "min_period_seconds"),
    ],
)
def test_a_wrong_harvest_value_names_the_calibration_and_the_key(harvest, key):
    with pytest.raises(HarvestPolicyError, match=rf"^EcalPedestals: step_4_config\.harvest\.{key} must be "):
        harvest_plan.policy_from_config(_config(harvest=harvest))


def test_an_upload_block_is_read():
    upload = {"iov": "last_harvested_ls", "since_offset": 5}
    assert harvest_plan.upload_policy_from_config(_config(upload=upload)) == BY_LAST_LS
    assert harvest_plan.upload_policy_from_config(_config(upload={"since_offset": 0})) == UploadPolicy()


@pytest.mark.parametrize(
    "upload, key",
    [
        ({"iov": "event"}, "iov"),
        ({"iov": "lumi"}, "iov"),  # first_harvested_ls now
        ({"min_period_seconds": -5}, "min_period_seconds"),
        ({"iov": "last_harvested_ls", "since_offset": -1}, "since_offset"),
        ({"iov": "last_harvested_ls", "since_offset": 2.5}, "since_offset"),
        ({"since_offset": 5}, "since_offset"),  # under iov run, the default
    ],
)
def test_a_wrong_upload_value_names_the_calibration_and_the_key(upload, key):
    with pytest.raises(HarvestPolicyError, match=rf"^EcalPedestals: step_4_config\.upload\.{key} must be "):
        harvest_plan.upload_policy_from_config(_config(upload=upload))


@pytest.mark.parametrize(
    "harvest, problem",
    [
        ({"sise": 10}, "harvest has no key sise"),
        ([1, 2], "harvest must be a mapping"),
        ({"trigger_interval": 10}, "harvest has no key trigger_interval"),  # before harvest_interval
        ({"harvest_interval": {"every": 10}}, "harvest.harvest_interval has no key every"),
        ({"harvest_interval": 10}, "harvest.harvest_interval must be a mapping"),
    ],
)
def test_a_harvest_block_with_an_unknown_key_or_no_mapping_is_wrong(harvest, problem):
    with pytest.raises(ValueError, match=rf"^EcalPedestals: step_4_config\.{problem}"):
        harvest_plan.policy_from_config(_config(harvest=harvest))


# --- the 2026-11-15 run -----------------------------------------------------------------------------------------------

# daq-dev, 2026-11-15, EcalPedestals run 403634: LS 1246-1259, one per file, all handed out by 21:52:11. Each LS with
# when its Step 3 finished, in seconds after the first did (21:51:12).
TIMELINE_20261115 = [(1249, 0.0), (1247, 0.1), (1248, 2.9), (1246, 9.0), (1250, 10.7), (1252, 70.9), (1251, 82.7),
                     (1253, 84.2), (1256, 165.0), (1257, 179.6), (1258, 195.6), (1259, 232.7), (1254, 292.8),
                     (1255, 391.9)]
RUN_END_WRITTEN_AT = 78.0  # 21:52:30
HARVEST_SECONDS, UPLOAD_SECONDS = 62, 3


def _as_on_20261115(finished_at):
    """Harvest results as on the day: a payload only from a harvest that has LS 1257 and 1258."""
    return lambda batch: _result(batch, payload={1257, 1258} <= batch.lumisections, finished_at=finished_at)


def _play_20261115(policy, upload_policy):
    """The harvest DAG, one run at a time: it starts once the last one is over, if a Step 3 finished or the run ended
    since it last planned; it plans and harvests (max_parallel_harvest_jobs at once, 62 s each), and the upload DAG
    uploads after them (3 s each). A harvest makes a payload only if it has LS 1257 and 1258, as on the day. Returns
    the LS each harvest and upload had."""
    raw = {ls: f"/eos/raw/run{RUN}_ls{ls:04d}.root" for ls, _ in TIMELINE_20261115}
    state = _state(handed_out={path: frozenset({ls}) for ls, path in raw.items()})
    events = sorted([finished for _, finished in TIMELINE_20261115] + [RUN_END_WRITTEN_AT])
    harvests, uploads, clock, planned_at = [], [], 0.0, None

    while True:
        waiting = [event for event in events if planned_at is None or event > planned_at]
        if not waiting:
            return harvests, uploads
        planned_at = max(clock, waiting[0])

        finished = [ls for ls, at in TIMELINE_20261115 if at <= planned_at]
        state = dataclasses.replace(state, outputs=_one_per_ls(finished), done=frozenset(raw[ls] for ls in finished),
                                    run_end={} if planned_at >= RUN_END_WRITTEN_AT else None)
        plan = harvest_plan.plan_harvests(state, policy, upload_policy)
        clock = planned_at + HARVEST_SECONDS * math.ceil(len(plan.batches) / policy.max_parallel_harvest_jobs)
        state = _after(state, plan, result=_as_on_20261115(finished_at=f"{clock:07.1f}"))
        harvests += [sorted(batch.lumisections) for batch in plan.batches]

        items = harvest_plan.plan_uploads(state, upload_policy)
        records = {record.job_dir: record for record in state.records}
        uploads += [records[item.job_dir].result["lumisections"] for item in items]
        state = _uploaded(state, items)
        clock += UPLOAD_SECONDS * len(items)


def test_the_20261115_run_with_the_default_policy():
    """On the day, its 14 files made 14 harvests, and 11 uploads of 4 different payloads in no set order."""
    harvests, uploads = _play_20261115(HarvestPolicy(), UploadPolicy())

    assert len(harvests) <= 8, harvests
    assert len({tuple(lumisections) for lumisections in harvests}) == len(harvests), "the same files harvested twice"
    assert 2 <= len(uploads) <= 5, uploads
    assert all(set(before) < set(after) for before, after in zip(uploads, uploads[1:])), uploads
    assert uploads[-1] == list(range(1246, 1260))


# --- a run's directory ------------------------------------------------------------------------------------------------


def _latched_run(isolated_env, started=None):
    """A run's directory as the primer leaves it: runStart.log, by default from now."""
    working_dir = isolated_env.data_dir / CALIBRATION / f"run{RUN}"
    working_dir.mkdir(parents=True)
    started = started or datetime.now(timezone.utc)
    (working_dir / "runStart.log").write_text(started.isoformat(), encoding="utf-8")
    return working_dir


def _step3_output(working_dir, ls, with_lineage=True):
    """A finished Step 3 job as Step 4 finds it: its witness and its output, with the lineage once Step 3 wrote it."""
    job_dir = working_dir / f"alcaPromptJob_run{RUN}_LS{ls:04d}To{ls:04d}"
    job_dir.mkdir()
    (job_dir / "ecalPedsStep3_job.txt").touch()
    output = job_dir / "PromptCalibProdEcalPedestals.root"
    output.write_bytes(b"(FAKE) ALCARECO output\n")
    if with_lineage:
        lineage.write(output, [ls], [f"/eos/raw/ls{ls}.root"])
    return output


def test_the_run_state_is_read_from_the_run_directory(isolated_env):
    working_dir = _latched_run(isolated_env)
    available, finishing = _step3_output(working_dir, 51), _step3_output(working_dir, 52, with_lineage=False)
    harvest_plan.record_handed_out(working_dir, "/eos/raw/ls51.root", {51})
    harvest_plan.record_handed_out(working_dir, "/eos/raw/ls52.root", [52])
    with open(working_dir / harvest_plan.HANDED_OUT_LOG_NAME, "a", encoding="utf-8") as log:
        log.write('["not", "an", "entry"]\n{"file": "/eos/raw/ls5')  # a stray line, then a crash mid-line
    harvest_plan.write_done_marker(working_dir, "/eos/raw/ls51.root", "ok")
    (working_dir / "harvestJob_run403634_LS0051To0051_0123456789").mkdir()  # the per-file Step 4's: no batch.json
    (working_dir / "runEnd.log").write_text(json.dumps({"reason": "final", "last_ls_oms": 60}), encoding="utf-8")

    state = harvest_plan.gather_run_state(CALIBRATION, RUN)
    assert state.working_dir == working_dir and state.run_number == RUN
    assert state.outputs == {str(available): frozenset({51})}
    assert state.pending_outputs == {str(finishing)}
    assert state.handed_out == {"/eos/raw/ls51.root": frozenset({51}), "/eos/raw/ls52.root": frozenset({52})}
    assert state.in_flight == {"/eos/raw/ls52.root"}
    assert state.ended and not state.final and state.last_run_ls == 60
    assert state.records == ()

    lineage.write(finishing, [52], ["/eos/raw/ls52.root"])
    harvest_plan.write_done_marker(working_dir, "/eos/raw/ls52.root", "failed")
    assert harvest_plan.gather_run_state(CALIBRATION, RUN).final


def test_a_step3_output_without_its_lineage_is_in_flight_only_when_nothing_was_handed_out():
    """With the file watcher's log, a file's done marker comes after its Step 3 and its lineage: an output still
    without lineage once every file is done is a Step 3 that died between the two, and mustn't hold the run open."""
    finishing = frozenset({_output(52)})
    without_log = _state(_one_per_ls([51]), pending_outputs=finishing, run_end={})
    assert without_log.in_flight == finishing and not without_log.final

    every_file_done = dataclasses.replace(without_log, handed_out={"/eos/raw/ls51.root": frozenset({51}),
                                                                   "/eos/raw/ls52.root": frozenset({52})},
                                          done=frozenset({"/eos/raw/ls51.root", "/eos/raw/ls52.root"}))
    assert every_file_done.in_flight == frozenset() and every_file_done.final


def test_a_planned_batch_is_recorded_where_step4_harvests_the_same_files(isolated_env):
    working_dir = _latched_run(isolated_env)
    for ls in (51, 52, 53):
        _step3_output(working_dir, ls)
    state = harvest_plan.gather_run_state(CALIBRATION, RUN)
    plan = harvest_plan.plan_harvests(state, HarvestPolicy(), UploadPolicy())
    harvest_plan.write_batches(state, plan)

    (batch,) = plan.batches
    job = step4.prepare_harvesting_job(step4.build_run_context(CALIBRATION, str(RUN)), batch.files)
    assert job.job_dir == batch.job_dir
    record = harvest_plan.read_record(batch.job_dir)
    assert (record.window, record.files, record.attempts, record.pending) == (batch.window, batch.files, 0, True)
    assert json.loads((working_dir / "harvest_state.json").read_text(encoding="utf-8"))["anchor"] == 51

    # Read back, a batch without its result is a harvest that failed, or never started: planned again, as it was.
    harvest_plan.record_harvest_start(batch.job_dir)
    again = harvest_plan.plan_harvests(harvest_plan.gather_run_state(CALIBRATION, RUN), HarvestPolicy(), UploadPolicy())
    assert [(retry.job_dir, retry.attempts, retry.fresh) for retry in again.batches] == [(batch.job_dir, 1, False)]
    assert not list(working_dir.rglob("*.partial"))


@pytest.mark.usefixtures("default_harvest_policies")
def test_a_calibrations_runs_are_planned_uploaded_and_closed(isolated_env):
    working_dir = _latched_run(isolated_env)
    closed = isolated_env.data_dir / CALIBRATION / "run403600"
    closed.mkdir()
    (closed / "runStart.log").write_text("2026-11-15T20:00:00+00:00", encoding="utf-8")
    (closed / "harvest_closed.json").write_text("{}", encoding="utf-8")
    _step3_output(closed, 51)
    _step3_output(working_dir, 51)
    assert harvest_plan.open_runs(CALIBRATION) == [RUN]

    ((run, job_dir),) = harvest_plan.plan_calibration(CALIBRATION)
    assert run == RUN
    harvest_plan.write_result(job_dir, Path(job_dir) / "NGTCalibEcalPedestals.db", "abc", {51})
    assert harvest_plan.pending_uploads(CALIBRATION) == [(RUN, job_dir)]
    harvest_plan.write_uploaded(job_dir, RUN, "abc")
    assert harvest_plan.pending_uploads(CALIBRATION) == []

    assert harvest_plan.close_finished_runs(CALIBRATION) == []  # the run hasn't ended
    (working_dir / "runEnd.log").touch()
    assert harvest_plan.plan_calibration(CALIBRATION) == []  # the run-end window holds what's harvested already
    assert harvest_plan.close_finished_runs(CALIBRATION) == [RUN]
    assert harvest_plan.open_runs(CALIBRATION) == []
    # Closed in a file of its own, which the harvest DAG's planning, rewriting harvest_state.json, can't undo.
    assert (working_dir / "harvest_closed.json").exists()
    assert "closed" not in json.loads((working_dir / "harvest_state.json").read_text(encoding="utf-8"))


@pytest.mark.usefixtures("default_harvest_policies")
def test_a_batch_says_which_pass_planned_it_for_the_next_one_to_ask_about(isolated_env):
    working_dir = _latched_run(isolated_env)
    _step3_output(working_dir, 51)
    ((_, job_dir),) = harvest_plan.plan_calibration(CALIBRATION, planned_by="run a")
    assert harvest_plan.read_record(job_dir).planned_by == "run a"
    assert harvest_plan.pending_planners(CALIBRATION) == {"run a"}

    assert harvest_plan.plan_calibration(CALIBRATION, planned_by="run b", live={"run a"}) == []  # still harvesting
    assert harvest_plan.plan_calibration(CALIBRATION, planned_by="run b") == [(RUN, job_dir)]  # run a is over
    assert harvest_plan.read_record(job_dir).planned_by == "run b"
    harvest_plan.write_result(job_dir, None, None, {51})
    assert harvest_plan.pending_planners(CALIBRATION) == set()


@pytest.mark.parametrize(
    "content, run_end",
    [("", {}), ("not json", {}), ('{"reason": "final", "last_ls_oms": 9}', {"reason": "final", "last_ls_oms": 9})],
)
def test_a_run_end_log_says_the_run_ended_whatever_it_holds(tmp_path, content, run_end):
    assert harvest_plan.read_run_end(tmp_path) is None
    (tmp_path / "runEnd.log").write_text(content, encoding="utf-8")
    assert harvest_plan.read_run_end(tmp_path) == run_end


def test_a_done_marker_is_named_like_the_files_step_results(tmp_path):
    marker = harvest_plan.done_marker_path(tmp_path, "/eos/raw/ls51.root")
    step_result = run_step.result_path(tmp_path, "step2_express", "/eos/raw/ls51.root")
    assert marker.parent == step_result.parent
    assert marker.name == step_result.name.replace("step2_express", "done")

    with pytest.raises(ValueError, match="status"):
        harvest_plan.write_done_marker(tmp_path, "/eos/raw/ls51.root", "maybe")


def test_a_handed_out_line_cut_short_by_a_crash_loses_only_itself(tmp_path):
    harvest_plan.record_handed_out(tmp_path, "/eos/raw/ls1.root", [1])
    with open(tmp_path / harvest_plan.HANDED_OUT_LOG_NAME, "a", encoding="utf-8") as log:
        log.write('{"file": "/eos/raw/ls2.ro')
    harvest_plan.record_handed_out(tmp_path, "/eos/raw/ls3.root", [3])

    assert harvest_plan.read_handed_out(tmp_path) == {"/eos/raw/ls1.root": frozenset({1}),
                                                      "/eos/raw/ls3.root": frozenset({3})}


def test_a_run_times_out_its_timeout_seconds_after_its_start(isolated_env):
    """step_4_config.timeoutSeconds, 8 h by default, as the original loops' Step 4 counts them."""
    _latched_run(isolated_env, started=datetime.now(timezone.utc) - timedelta(hours=9))
    assert harvest_plan.gather_run_state(CALIBRATION, RUN).timed_out


def test_a_run_that_ended_before_the_planner_or_the_file_watcher_saw_it_is_left_alone(isolated_env):
    """One from before them, the per-file Step 4's or the original loops': planned now, it would be uploaded again."""
    working_dir = _latched_run(isolated_env)
    _step3_output(working_dir, 51)
    (working_dir / "runEnd.log").touch()
    assert harvest_plan.open_runs(CALIBRATION) == []

    harvest_plan.record_handed_out(working_dir, "/eos/raw/ls51.root", [51])
    assert harvest_plan.open_runs(CALIBRATION) == [RUN]

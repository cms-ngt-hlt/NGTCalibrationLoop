"""Tests for ngt_calibration_loop.step2: run latching against OMS, incremental
LS discovery against EOS, the maxLatchTime/RunEnded escape hatches, and the
express job prep/launch/finalize cycle. All external services are mocked --
see conftest.py.

This is a 1:1 behavioral port of the old tests/fsm-loops/test_step2.py (which drove
NGTLoopStep2's transitions FSM); every case there has an equivalent here
exercising the plain-function ngt_calibration_loop.step2 API instead.
"""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import omsapi
import pytest
import yaml
from support.fake_subprocess import FakeEOS, make_fake_run

from ngt_calibration_loop import config, harvest_plan, oms, shell, step2

CALIBRATION = "EcalPedestals"  # minLsToProcess=50 per calibrationYAML/EcalPedestals.yaml
REPO_ROOT = Path(__file__).resolve().parents[2]


def _patch_calib_yaml(isolated_env, calibration, **step_2_config_overrides):
    """Merge `step_2_config_overrides` into the copied calibrationYAML/
    {calibration}.yaml -- e.g. maxLatchTimeHours, same as scenario-player/seed.py's
    cmd_setup patches it for the live-test setup (see step2.py's
    DEFAULT_MAX_LATCH_TIME_HOURS)."""
    path = isolated_env.calib_yaml_dir / f"{calibration}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_2_config"].update(step_2_config_overrides)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def make_run(run_number, start_time, end_time=None, last_ls=100):
    return {
        "run_number": run_number,
        "fill_type_runtime": "PROTONS",
        "l1_hlt_mode": "collisions2026",
        "stable_beam": True,
        "start_time": start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time": end_time.strftime("%Y-%m-%dT%H:%M:%SZ") if end_time else None,
        "last_lumisection_number": last_ls,
    }


# --- Config wiring -----------------------------------------------------------------


def test_step2_imports_without_an_oms_client():
    """A pod of a CMSSW image has neither omsapi nor requests. Step 2's job asks OMS nothing, and importing step2
    (which imports oms) mustn't need them: oms.py imports them where it queries."""
    code = "import sys; sys.modules['omsapi'] = None; sys.modules['requests'] = None; import ngt_calibration_loop.step2"
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    subprocess.run([sys.executable, "-c", code], env=env, check=True)


def test_config_wiring(isolated_env):
    calib_config = config.load_calibration_config(CALIBRATION)
    assert calib_config["step_2_config"]["minLsToProcess"] == 50
    ngt_params = config.load_ngt_parameters()
    assert ngt_params["DATA_BASE_PATH"] == str(isolated_env.data_dir)


# --- Run latching --------------------------------------------------------------------


def test_no_matching_oms_runs_returns_none(isolated_env):
    omsapi.configure_runs([])
    assert step2.find_new_run(CALIBRATION) is None


def test_latches_onto_live_run(isolated_env):
    start_time = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=1)
    omsapi.configure_runs([make_run(398600, start_time=start_time, end_time=None)])

    run_number = step2.find_new_run(CALIBRATION)

    assert run_number == 398600
    run_dir = Path(isolated_env.data_dir) / CALIBRATION / "run398600"
    assert run_dir.is_dir()
    assert (run_dir / "runStart.log").read_text(encoding="utf-8") == start_time.isoformat()

    ctx = step2.build_run_context(CALIBRATION, run_number)
    assert ctx.run_start_time == start_time
    assert "398/600/00000" in ctx.path_where_files_appear


def test_skips_run_that_already_has_a_working_dir(isolated_env):
    start_time = datetime.now(timezone.utc) - timedelta(hours=1)
    (Path(isolated_env.data_dir) / CALIBRATION / "run398600").mkdir(parents=True)
    omsapi.configure_runs([make_run(398600, start_time=start_time)])

    assert step2.find_new_run(CALIBRATION) is None


def test_skips_ended_run_below_min_ls_threshold(isolated_env):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [make_run(398601, start_time=now - timedelta(hours=2), end_time=now - timedelta(hours=1), last_ls=5)]
    )  # 5 < minLsToProcess (50)

    assert step2.find_new_run(CALIBRATION) is None


def test_latches_onto_ended_run_with_enough_ls(isolated_env):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [make_run(398602, start_time=now - timedelta(hours=2), end_time=now - timedelta(hours=1), last_ls=200)]
    )

    assert step2.find_new_run(CALIBRATION) == 398602


def test_picks_earliest_of_several_eligible_runs(isolated_env):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [
            make_run(398610, start_time=now - timedelta(hours=1), end_time=None),
            make_run(398605, start_time=now - timedelta(hours=2), end_time=None),
        ]
    )

    assert step2.find_new_run(CALIBRATION) == 398605  # earliest recent run, not the first in the list


def test_find_new_run_passes_over_the_runs_it_is_told_to_skip(isolated_env):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [make_run(398600, start_time=now - timedelta(hours=1)), make_run(398601, start_time=now - timedelta(minutes=5))]
    )
    calib_config = config.load_calibration_config(CALIBRATION)

    latched = oms.find_new_run(
        calib_config, str(isolated_env.data_dir), CALIBRATION, max_latch_time_hours=8, min_ls_to_process=50,
        skip={398600},
    )

    assert latched.run_number == 398601


def test_prime_run_latches_a_run_found_elsewhere_without_asking_oms(isolated_env):
    omsapi.set_failure(True)
    start_time = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=5)

    assert step2.prime_run(CALIBRATION, 398600, start_time) is True
    assert step2.build_run_context(CALIBRATION, 398600).run_start_time == start_time
    # Latched already: left as it is.
    assert step2.prime_run(CALIBRATION, 398600, start_time - timedelta(hours=1)) is False
    assert step2.build_run_context(CALIBRATION, 398600).run_start_time == start_time


def test_prime_run_skips_a_run_that_ended_too_short_for_the_calibration(isolated_env):
    start_time = datetime.now(timezone.utc) - timedelta(hours=2)

    assert step2.prime_run(CALIBRATION, 398601, start_time, ended=True, last_ls=10) is False  # < minLsToProcess (50)
    assert not (isolated_env.data_dir / CALIBRATION / "run398601").exists()
    assert step2.prime_run(CALIBRATION, 398601, start_time, ended=True, last_ls=200) is True
    assert step2.prime_run(CALIBRATION, 398602, start_time, ended=False, last_ls=10) is True  # still running


def test_new_run_available_oms_outage_propagates(isolated_env):
    """find_new_run only guards q.data().json() against JSONDecodeError; a
    lower-level failure in q.data() itself (e.g. the OMS host being
    unreachable) is not caught and propagates. This documents that current
    behavior rather than asserting it's desirable."""
    omsapi.set_failure(True)
    with pytest.raises(RuntimeError):
        step2.find_new_run(CALIBRATION)


def test_run_status_of_a_running_and_an_ended_run():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    omsapi.configure_runs(
        [
            make_run(398600, start_time=now - timedelta(hours=1), last_ls=42),
            make_run(398601, start_time=now - timedelta(hours=2), end_time=now, last_ls=100),
        ]
    )
    assert oms.run_status(398600) == oms.RunStatus(running=True, last_ls=42, end_time=None)
    assert oms.run_status(398601) == oms.RunStatus(running=False, last_ls=100, end_time=now)


def test_run_status_is_unknown_on_an_oms_outage_or_a_run_oms_doesnt_know():
    """OMS answering with no matching run must not crash on an unguarded response["data"][0]: like an outage, the
    run counts as ended, at LS 0."""
    omsapi.configure_runs([make_run(111111, start_time=datetime.now(timezone.utc))])
    assert oms.run_status(398600) == oms.UNKNOWN_RUN
    omsapi.set_failure(True)
    assert oms.run_status(111111) == oms.UNKNOWN_RUN


# --- LS discovery against (fake) EOS -----------------------------------------------


def test_check_ls_for_processing_discovers_new_files(isolated_env, fake_eos):
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])

    decision = step2.check_ls_for_processing(ctx)

    assert len(decision.ls_to_process) == 1
    assert decision.action == "batch"


def test_broken_eos_files_are_skipped(isolated_env, fake_eos):
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_broken_file(f"{directory}/run398600_ls0051_corrupt.root")

    decision = step2.check_ls_for_processing(ctx)

    assert decision.ls_to_process == set()
    assert decision.action == "wait"


def test_edmfileutil_reads_a_readable_file_once_per_process(isolated_env, fake_eos, monkeypatch):
    """The file watcher looks at every file of its run on every poll, and after the run's end at their lumisections
    too. A file that can't be read is tried again each time, until it can."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=now, last_ls=100)])
    ctx = step2.build_run_context(CALIBRATION, step2.find_new_run(CALIBRATION))
    done = fake_eos.add_file(f"{ctx.path_where_files_appear}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    broken = fake_eos.add_broken_file(f"{ctx.path_where_files_appear}/run398600_ls0099.root")
    (ctx.working_dir / step2.PROCESSED_LOG_NAME).write_text(done + "\n", encoding="utf-8")
    reads = []
    fake_run = subprocess.run  # the fake_eos fixture's

    def counting_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[0] == "edmFileUtil":
            reads.append(Path(cmd[1]).name)
        return fake_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", counting_run)

    for _ in range(3):
        assert step2.check_ls_for_processing(ctx).action == "wait"  # the files have LS 51 of OMS's 100
    assert (reads.count("run398600_ls0051.root"), reads.count("run398600_ls0099.root")) == (1, 3)

    fake_eos.add_file(broken, run_number=398600, ls_numbers=[99])  # readable now
    assert step2.check_ls_for_processing(ctx).ls_to_process == {broken}


def test_no_new_files_and_still_time_stays_waiting(isolated_env, fake_eos):
    ctx = _latch_live_run(398600)

    decision = step2.check_ls_for_processing(ctx)

    assert decision.action == "wait"


def test_enough_new_files_moves_to_batch(isolated_env, fake_eos):
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])

    decision = step2.check_ls_for_processing(ctx)

    assert decision.action == "batch"


# --- maxLatchTime / run-ended escape hatches ---------------------------------------


def test_expired_latch_time_forces_final_even_with_no_new_files(isolated_env, fake_eos):
    ctx = _latch_live_run(398600)
    ctx.run_start_time = datetime.now(timezone.utc) - timedelta(hours=9)  # > maxLatchTimeInHours (8)

    decision = step2.check_ls_for_processing(ctx)

    assert decision.action == "final"


def test_max_latch_time_hours_is_configurable_per_calibration(isolated_env, fake_eos):
    """The live-test setup (scenario-player/seed.py's cmd_setup) relies on this to make a
    calibration that never receives matching files give up in minutes instead
    of the production 8h default -- see step2.py's DEFAULT_MAX_LATCH_TIME_HOURS
    and scenario-player/seed.py's FAST_MAX_LATCH_TIME_HOURS."""
    _patch_calib_yaml(isolated_env, CALIBRATION, maxLatchTimeHours=0.001)  # ~3.6s

    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now, end_time=None)])
    run_number = step2.find_new_run(CALIBRATION)
    assert run_number == 398600

    ctx = step2.build_run_context(CALIBRATION, run_number)
    assert ctx.max_latch_time_hours == 0.001

    # 1 minute old: comfortably past the tiny 3.6s override, but still well
    # inside the 8h production default -- proves the override (not the
    # hardcoded default) is what's actually governing this decision.
    ctx.run_start_time = now - timedelta(minutes=1)
    decision = step2.check_ls_for_processing(ctx)
    assert decision.action == "final"


def test_a_check_with_nothing_to_process_asks_oms_once_and_says_when_the_run_ended(isolated_env, fake_eos, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=now, last_ls=100)])
    ctx = step2.build_run_context(CALIBRATION, step2.find_new_run(CALIBRATION))
    queries = []
    query = omsapi.OMSAPI.query
    monkeypatch.setattr(omsapi.OMSAPI, "query", lambda self, entity: queries.append(entity) or query(self, entity))

    decision = step2.check_ls_for_processing(ctx)  # no files yet, of OMS's 100 LS

    assert (decision.action, decision.run_end_time, decision.last_ls, queries) == ("wait", now, 100, ["runs"])


def test_run_ended_and_files_caught_up_forces_final(isolated_env, fake_eos):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=now, last_ls=100)])

    run_number = step2.find_new_run(CALIBRATION)
    assert run_number == 398600
    ctx = step2.build_run_context(CALIBRATION, run_number)

    directory = ctx.path_where_files_appear
    path = f"{directory}/run398600_ls0100.root"
    fake_eos.add_file(path, run_number=398600, ls_numbers=[100])
    # Simulate this file having already been processed in an earlier cycle, so the
    # only thing left to detect this round is "the run has ended and FU caught up".
    (Path(ctx.working_dir) / step2.PROCESSED_LOG_NAME).write_text(path + "\n", encoding="utf-8")

    decision = step2.check_ls_for_processing(ctx)

    assert decision.action == "final"


# --- Express job prep / launch / finalize -------------------------------------------


def test_prepare_and_launch_express_job_full_cycle(isolated_env, fake_eos, job_runner):
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])

    decision = step2.check_ls_for_processing(ctx)
    assert decision.action == "batch"

    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)
    assert job_spec is not None
    script_path = Path(ctx.working_dir) / job_spec.script_name
    assert script_path.exists()
    script = script_path.read_text(encoding="utf-8")
    assert "cmsDriver.py expressStep2" in script
    assert job_spec.output_file == "run398600_LS0051To0051_ecalPedsStep2.root"
    assert job_spec.script_name.startswith("cmsDriver_run398600_LS0051To0051_")

    step2.run_express_job(job_spec)
    assert len(job_runner) == 1
    assert job_runner[0]["script_name"] == job_spec.script_name
    assert job_runner[0]["cwd"] == str(ctx.working_dir)

    is_final = step2.finalize_cycle(ctx, job_spec, decision)
    assert is_final is False  # not the final batch, run keeps going

    processed = step2.load_already_processed(ctx.working_dir)
    assert any("run398600_ls0051.root" in p for p in processed)


def test_input_files_are_read_through_the_configured_prefix(isolated_env, monkeypatch, job_runner):
    """EOS through xrootd by default; ngtParameters.jsn's INPUT_URL_PREFIX `file:` reads a local or mounted file,
    such as a real file staged into the live-test setup's fake EOS directory."""
    params =json.loads(isolated_env.parameters_path.read_text(encoding="utf-8"))
    isolated_env.parameters_path.write_text(json.dumps(dict(params, INPUT_URL_PREFIX="file:")), encoding="utf-8")
    eos_files = FakeEOS()
    monkeypatch.setattr(subprocess, "run", make_fake_run(eos_files, prefix="file:"))
    ctx = _latch_live_run(398600)
    eos_files.add_file(f"{ctx.path_where_files_appear}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])

    decision = step2.check_ls_for_processing(ctx)
    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)

    script = (Path(ctx.working_dir) / job_spec.script_name).read_text(encoding="utf-8")
    assert f"--filein file:{ctx.path_where_files_appear}/run398600_ls0051.root " in script
    assert "root://" not in script
    assert job_spec.output_file == "run398600_LS0051To0051_ecalPedsStep2.root"  # edmFileUtil read it through file:


def test_step2_runs_every_event_unless_its_config_says_how_many(isolated_env, fake_eos):
    """step_2_config.max_events, for a short test: a scenario's calibration_config can set it."""
    ctx = _latch_live_run(398600)
    fake_eos.add_file(f"{ctx.path_where_files_appear}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    files = step2.check_ls_for_processing(ctx).ls_to_process
    script = (Path(ctx.working_dir) / step2.prepare_express_job(ctx, files).script_name).read_text(encoding="utf-8")
    assert " -n -1 " in script

    _patch_calib_yaml(isolated_env, CALIBRATION, max_events=500)
    ctx = step2.build_run_context(CALIBRATION, 398600)
    script = (Path(ctx.working_dir) / step2.prepare_express_job(ctx, files).script_name).read_text(encoding="utf-8")
    assert " -n 500 " in script


@pytest.mark.parametrize("overrides, expected", [
    ({"nThreads": 4, "nStreams": 2}, "--nThreads 4 --nStreams 2 "),
    ({"nThreads": None, "nStreams": None}, "--nThreads 8 --nStreams 8 "),  # left out: 8 each
])
def test_step2_takes_its_threads_and_streams_from_its_config(isolated_env, fake_eos, overrides, expected):
    """step_2_config.nThreads and nStreams, 8 each unless the calibration says otherwise."""
    path = isolated_env.calib_yaml_dir / f"{CALIBRATION}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    for key, value in overrides.items():
        if value is None:
            data["step_2_config"].pop(key, None)
        else:
            data["step_2_config"][key] = value
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    ctx = _latch_live_run(398600)
    fake_eos.add_file(f"{ctx.path_where_files_appear}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    files = step2.check_ls_for_processing(ctx).ls_to_process

    script = (Path(ctx.working_dir) / step2.prepare_express_job(ctx, files).script_name).read_text(encoding="utf-8")

    assert expected in script


def test_max_files_per_job_batches_one_at_a_time(isolated_env, fake_eos):
    """MAXIMUM_LS_PER_JOB is 1: with two new LS files available, only the
    lexicographically-first is included in a single express job; the other is
    left for a later cycle's check_ls_for_processing to pick up (it isn't
    marked processed, so it isn't lost)."""
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    fake_eos.add_file(f"{directory}/run398600_ls0052.root", run_number=398600, ls_numbers=[52])

    decision = step2.check_ls_for_processing(ctx)
    assert len(decision.ls_to_process) == 2

    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)

    assert len(job_spec.ls_batch) == 1
    assert step2.load_already_processed(ctx.working_dir) == set()  # not marked processed yet


def test_finalize_writes_run_end_and_summary_logs_when_final(isolated_env, fake_eos, job_runner):
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    ctx.run_start_time = datetime.now(timezone.utc) - timedelta(hours=9)  # forces final

    decision = step2.check_ls_for_processing(ctx)
    assert decision.action == "final"

    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)
    step2.run_express_job(job_spec)
    is_final = step2.finalize_cycle(ctx, job_spec, decision)
    assert is_final is True

    working_dir = Path(ctx.working_dir)
    assert json.loads((working_dir / "runEnd.log").read_text(encoding="utf-8"))["reason"] == "final"
    all_processed = (working_dir / "allLSProcessed.log").read_text(encoding="utf-8")
    assert "run398600_ls0051.root" in all_processed
    expected_outputs = (working_dir / "expectedOutputs.log").read_text(encoding="utf-8")
    assert "run398600_LS0051To0051_ecalPedsStep2.root" in expected_outputs


def test_the_run_end_says_why_and_when_with_the_facts_it_is_given(isolated_env):
    ctx = _latch_live_run(398600)

    written = step2.mark_run_ended(ctx, "end_grace_expired", last_ls_oms=120, files_handed_out=3)

    run_end = json.loads((Path(ctx.working_dir) / "runEnd.log").read_text(encoding="utf-8"))
    assert run_end == written
    assert (run_end["reason"], run_end["last_ls_oms"], run_end["files_handed_out"]) == ("end_grace_expired", 120, 3)
    assert datetime.fromisoformat(run_end["ended_at"]).utcoffset() == timedelta(0)
    assert harvest_plan.read_run_end(ctx.working_dir) == run_end
    assert not list(Path(ctx.working_dir).glob("*.partial"))


def test_a_run_ends_once_but_an_empty_run_end_is_written_over(isolated_env):
    """An empty runEnd.log is the original loops', or an older run's: it says only that the run ended."""
    ctx = _latch_live_run(398600)
    run_end_log = Path(ctx.working_dir) / "runEnd.log"
    run_end_log.touch()

    assert step2.mark_run_ended(ctx, "final")["reason"] == "final"
    assert step2.mark_run_ended(ctx, "latch_time_expired") is None
    assert json.loads(run_end_log.read_text(encoding="utf-8"))["reason"] == "final"


def test_no_job_prepared_when_no_ls_to_process(isolated_env, fake_eos, job_runner):
    ctx = _latch_live_run(398600)
    ctx.run_start_time = datetime.now(timezone.utc) - timedelta(hours=9)

    decision = step2.check_ls_for_processing(ctx)
    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)

    assert job_spec is None
    assert job_runner == []


def test_run_express_job_raises_on_failure_for_airflow_retry(isolated_env, fake_eos, job_runner):
    """The whole point of the migration: a failed launch must raise so the
    calling Airflow task fails (and is retried), instead of the old
    Popen-and-forget behavior which never even checked the exit code."""
    ctx = _latch_live_run(398600)
    directory = ctx.path_where_files_appear
    fake_eos.add_file(f"{directory}/run398600_ls0051.root", run_number=398600, ls_numbers=[51])
    decision = step2.check_ls_for_processing(ctx)
    job_spec = step2.prepare_express_job(ctx, decision.ls_to_process)

    job_runner.queue_failure()
    with pytest.raises(shell.JobScriptFailedError):
        step2.run_express_job(job_spec)


# --- helpers --------------------------------------------------------------------------


def _latch_and_get_run_number(run_number):
    start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    omsapi.configure_runs([make_run(run_number, start_time=start_time, end_time=None)])
    found = step2.find_new_run(CALIBRATION)
    assert found == run_number
    return found


def _latch_live_run(run_number):
    # Deliberately left configured in omsapi (not reset) after latching: later
    # checks (e.g. run_ended_and_files_are_ready) query OMS again for this same
    # run number, matching how a live cycle keeps polling OMS throughout a run.
    _latch_and_get_run_number(run_number)
    return step2.build_run_context(CALIBRATION, run_number)

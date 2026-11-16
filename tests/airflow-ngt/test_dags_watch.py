"""Tests for airflow_automation/airflow_dags/ngt_dags_watch.py + its triggers -- the AssetWatcher DAG
design: all-static assets driven by AssetWatchers, zero cron DAGs. See that
module's docstring and watch_asset_scheduling_design.md.

DagBag wiring integrity + direct unit tests of the watcher triggers' async
run() and the prime_run / process callables, with OMS / EOS / job-launching
and the AssetStateStore all faked. The step2->3->4 callables come from
airflow_dags._process_tasks and are covered here too, via the
`run_and_file_from_context` seam and a chain smoke test that drives one file
through all four of them.

Guarded by pytest.importorskip("airflow"), so it's skipped wherever
apache-airflow isn't installed and the rest of the suite still runs.
"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("airflow")

import omsapi  # noqa: E402
from airflow.models import DagBag  # noqa: E402
from airflow.sdk.exceptions import AirflowSkipException  # noqa: E402

AIRFLOW_DAGS_DIR = Path(__file__).resolve().parents[2] / "airflow_automation" / "airflow_dags"
if str(AIRFLOW_DAGS_DIR.parent) not in sys.path:  # so `import airflow_dags` resolves
    sys.path.insert(0, str(AIRFLOW_DAGS_DIR.parent))

import airflow_dags.ngt_dags_watch as watch  # noqa: E402
from airflow_dags import _process_tasks as pp  # noqa: E402
from airflow_dags import triggers as trig  # noqa: E402
from ngt_calibration_loop import step2 as step2_lib  # noqa: E402

CALIBRATIONS = ("SiStripBad", "EcalPedestals", "BeamSpot")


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


# --- fakes -------------------------------------------------------------------------


class _FakeAccessor:
    def __init__(self, store):
        self._store = store

    def get(self, key, default=None):
        return self._store.get(key, default)

    def set(self, key, value):
        self._store[key] = value

    def delete(self, key):
        self._store.pop(key, None)


class FakeAssetStateStore:
    """Stand-in for the AssetStateStoreAccessors the triggerer injects onto a
    BaseEventTrigger -- subscript by an Asset, get a per-asset accessor."""

    def __init__(self):
        self.by_name = {}

    def __getitem__(self, asset):
        name = getattr(asset, "name", asset)
        return _FakeAccessor(self.by_name.setdefault(name, {}))


def _drive(trigger, timeout=1.5, max_events=6):
    """Run trigger.run() to completion (or timeout). Returns the list of
    yielded payloads, or None if run() never returned within `timeout`
    (i.e. it's still polling -- the "nothing to do" outcome)."""

    async def _collect():
        out = []
        async for event in trigger.run():
            out.append(event.payload)
            if len(out) >= max_events:
                break
        return out

    try:
        return asyncio.run(asyncio.wait_for(_collect(), timeout))
    except asyncio.TimeoutError:
        return None


def _drive_restarting(trigger, rounds=6, timeout=1.5):
    """Call trigger.run() up to `rounds` times (the triggerer auto-restarts a
    watcher after each yield). Returns the concatenated payloads; stops early
    on a round that yields nothing / times out."""
    payloads = []
    for _ in range(rounds):
        got = _drive(trigger, timeout=timeout)
        if not got:  # None (timed out) or [] (returned without yielding)
            break
        payloads.extend(got)
    return payloads


def _seed_run(calibration, run_number, minutes_ago=5, end_time=None, last_ls=100):
    start_time = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    omsapi.configure_runs([make_run(run_number, start_time=start_time, end_time=end_time, last_ls=last_ls)])
    latched = step2_lib.find_new_run(calibration)
    assert latched == run_number
    return step2_lib.build_run_context(calibration, run_number)


def make_triggering(payload):
    ev = SimpleNamespace(
        extra={"from_trigger": True, "payload": dict(payload)},
        timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )
    return {"ngt://some/asset": [ev]}


# --- DAG wiring ------------------------------------------------------------------


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=str(AIRFLOW_DAGS_DIR))


def test_dagbag_has_no_import_errors(dagbag):
    assert dagbag.import_errors == {}


def test_all_watch_dags_present_and_asset_scheduled(dagbag):
    expected = {watch.RUN_PRIMER_DAG_ID} | {watch._process_dag_id(c) for c in CALIBRATIONS}
    assert expected <= set(dagbag.dags)
    for dag_id in expected:
        assert type(dagbag.dags[dag_id].timetable).__name__ == "AssetTriggeredTimetable"


def _sole_scheduled_asset(dag):
    # schedule=[Asset(...)] -> AssetTriggeredTimetable(AssetAll(Asset(...)))
    objects = dag.timetable.asset_condition.objects
    assert len(objects) == 1
    return objects[0]


def test_run_primer_watches_ngt_runs(dagbag):
    dag = dagbag.dags[watch.RUN_PRIMER_DAG_ID]
    assert [t.task_id for t in dag.topological_sort()] == ["prime_run"]
    asset = _sole_scheduled_asset(dag)
    assert asset.uri.rstrip("/") == "ngt://runs"
    assert [w.name for w in asset.watchers] == ["ngt_run_watch"]
    assert type(asset.watchers[0].trigger).__name__ == "RunWatcherTrigger"


def test_process_dags_watch_their_per_calibration_file_asset(dagbag):
    for calibration in CALIBRATIONS:
        dag = dagbag.dags[watch._process_dag_id(calibration)]
        assert [t.task_id for t in dag.topological_sort()] == [
            "step2_express", "step3_alca", "step4_harvest", "step4_upload",
        ]
        asset = _sole_scheduled_asset(dag)
        assert asset.uri.rstrip("/") == f"ngt://files/{calibration.lower()}"
        assert len(asset.watchers) == 1
        watcher_trigger = asset.watchers[0].trigger
        assert type(watcher_trigger).__name__ == "LumisectionFileWatcherTrigger"
        assert watcher_trigger.calibration == calibration
        # retry policy comes from _process_tasks.LAUNCH_RETRY_KWARGS/UPLOAD_RETRY_KWARGS
        assert dag.get_task("step2_express").retries == 3
        assert dag.get_task("step4_upload").retries == 5
        # Harvests of the same Step 3 outputs share a job directory: never two at once.
        assert dag.get_task("step4_harvest").max_active_tis_per_dag == 1
        # At max_active_runs, Airflow drops the asset events that arrive while it waits.
        assert dag.max_active_runs == watch.PROCESS_MAX_ACTIVE_RUNS >= 1000


def test_no_cron_dag_in_this_design(dagbag):
    for dag_id in {watch.RUN_PRIMER_DAG_ID} | {watch._process_dag_id(c) for c in CALIBRATIONS}:
        tt = dagbag.dags[dag_id].timetable
        assert getattr(tt, "delta", None) is None  # not a DeltaDataIntervalTimetable / cron


# --- RunWatcherTrigger -----------------------------------------------------------


def test_run_watcher_yields_for_a_new_run(isolated_env):
    omsapi.configure_runs([make_run(398601, start_time=datetime.now(timezone.utc) - timedelta(minutes=5))])
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    events = _drive(t)

    assert events is not None and len(events) == 1
    assert events[0]["run_number"] == 398601
    assert "run_start_time" in events[0]
    assert (events[0]["ended"], events[0]["last_ls"]) == (False, 100)
    assert "398601" in t.asset_state_store.by_name[trig.RUNS_ASSET_NAME]["seen_runs"]


def _raise_sistripbad_min_ls(isolated_env):
    """SiStripBad, the first calibration, with a minLsToProcess above BeamSpot's 1."""
    path = isolated_env.calib_yaml_dir / "SiStripBad.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_2_config"]["minLsToProcess"] = 100
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_run_watcher_announces_a_run_any_calibration_would_take(isolated_env):
    """It looks with the lowest minLsToProcess of the three, whichever calibration comes first: the primer applies each
    one's own."""
    _raise_sistripbad_min_ls(isolated_env)
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398601, start_time=now - timedelta(hours=1), end_time=now, last_ls=10)])
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    events = _drive(t)

    assert [(e["run_number"], e["ended"], e["last_ls"]) for e in events] == [(398601, True, 10)]  # BeamSpot's is 1


def test_run_watcher_gets_past_a_run_the_first_calibration_did_not_latch(isolated_env):
    """Run 398601 was announced and only BeamSpot took it, so SiStripBad has no directory for it."""
    _raise_sistripbad_min_ls(isolated_env)
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [
            make_run(398601, start_time=now - timedelta(hours=2), end_time=now - timedelta(hours=1), last_ls=10),
            make_run(398602, start_time=now - timedelta(minutes=5)),
        ]
    )
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.RUNS_ASSET_NAME] = {"seen_runs": ["398601"]}

    assert [e["run_number"] for e in _drive(t) or []] == [398602]


def test_run_watcher_skips_a_run_already_in_the_state_store(isolated_env):
    omsapi.configure_runs([make_run(398601, start_time=datetime.now(timezone.utc) - timedelta(minutes=5))])
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.RUNS_ASSET_NAME] = {"seen_runs": ["398601"]}

    assert _drive(t) is None  # keeps polling, never yields


def test_run_watcher_works_without_a_state_store_falling_back_to_disk(isolated_env):
    omsapi.configure_runs([make_run(398601, start_time=datetime.now(timezone.utc) - timedelta(minutes=5))])
    t = trig.RunWatcherTrigger(poll_interval=0.01)  # no asset_state_store set

    events = _drive(t)

    assert events is not None and events[0]["run_number"] == 398601
    fallback = isolated_env.data_dir / "_ngt_watch_runs_seen.log"
    assert fallback.exists() and "398601" in fallback.read_text()


def test_run_watcher_idle_when_no_run(isolated_env):
    omsapi.configure_runs([])
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    assert _drive(t) is None


def test_run_watcher_keeps_polling_through_an_oms_outage(isolated_env):
    """oms.find_new_run raises during an outage (tests/ngt-calib-lib/test_oms_faults.py pins that); the watcher
    must not -- a raising trigger is restarted straight away by the triggerer, a restart loop."""
    omsapi.configure_runs([make_run(398601, start_time=datetime.now(timezone.utc) - timedelta(minutes=5))])
    omsapi.set_failure("connection_error", times=None)
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    assert _drive(t) is None  # still polling, nothing raised


def test_run_watcher_announces_a_run_once_oms_answers_again(isolated_env, monkeypatch):
    logged = []
    log = SimpleNamespace(
        info=lambda msg, *args, **kwargs: logged.append(("info", msg)),
        warning=lambda msg, *args, **kwargs: logged.append(("warning", msg)),
    )
    monkeypatch.setattr(trig.RunWatcherTrigger, "log", property(lambda self: log))
    omsapi.configure_runs([make_run(398601, start_time=datetime.now(timezone.utc) - timedelta(minutes=5))])
    omsapi.set_failure("connection_error", times=3)
    t = trig.RunWatcherTrigger(poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    events = _drive(t)

    assert [e["run_number"] for e in events] == [398601]
    # One warning for the whole outage, not one per failed poll, and a line when it's over.
    warnings = [msg for level, msg in logged if level == "warning"]
    assert len(warnings) == 1 and "OMS query for new runs failed" in warnings[0]
    assert any("after 3 failed poll(s)" in msg for level, msg in logged if level == "info")


# --- LumisectionFileWatcherTrigger ---------------------------------------------


def test_file_watcher_yields_exactly_one_event_per_run_invocation(isolated_env, fake_eos):
    """Both files present at once must NOT be yielded in one run() call --
    Airflow coalesces same-instant asset events into one DagRun."""
    ctx = _seed_run("EcalPedestals", 398601)
    for ls in (51, 52):
        fake_eos.add_file(f"{ctx.path_where_files_appear}/run398601_ls00{ls}.root", run_number=398601, ls_numbers=[ls])

    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    first = _drive(t)
    assert first is not None and len(first) == 1  # exactly one, then run() returns
    assert Path(first[0]["file"]).name == "run398601_ls0051.root"
    assert first[0]["lumisections"] == [51]  # for the UI: a real file's name doesn't say

    # the triggerer would restart it; the next scan hands out the second file
    all_events = [first[0]] + (_drive(t) or [])
    assert {Path(e["file"]).name for e in all_events} == {"run398601_ls0051.root", "run398601_ls0052.root"}
    emitted = t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")]["emitted_run398601"]
    assert len(emitted) == 2


def test_file_watcher_skips_files_already_emitted(isolated_env, fake_eos):
    ctx = _seed_run("EcalPedestals", 398601)
    f1 = f"{ctx.path_where_files_appear}/run398601_ls0051.root"
    f2 = f"{ctx.path_where_files_appear}/run398601_ls0052.root"
    fake_eos.add_file(f1, run_number=398601, ls_numbers=[51])
    fake_eos.add_file(f2, run_number=398601, ls_numbers=[52])

    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")] = {"emitted_run398601": [str(Path(f1))]}

    events = _drive(t)

    assert events is not None and len(events) == 1
    assert Path(events[0]["file"]).name == "run398601_ls0052.root"


def test_file_watcher_finalizes_on_check_ls_final(isolated_env, fake_eos, monkeypatch):
    ctx = _seed_run("EcalPedestals", 398601)
    monkeypatch.setattr(
        step2_lib,
        "check_ls_for_processing",
        lambda _ctx: step2_lib.CycleDecision(action="final", ls_to_process=set(), still_have_time=False),
    )
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")] = {"emitted_run398601": ["/x.root"]}

    events = _drive(t)

    assert events == []  # run() returned, nothing yielded
    assert (ctx.working_dir / step2_lib.RUN_END_LOG_NAME).exists()
    assert "emitted_run398601" not in t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")]


def test_file_watcher_finalizes_when_oms_run_end_grace_expires(isolated_env, fake_eos):
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [make_run(398601, start_time=now - timedelta(minutes=5), end_time=now - timedelta(seconds=3), last_ls=100)]
    )
    run_number = step2_lib.find_new_run("EcalPedestals")
    ctx = step2_lib.build_run_context("EcalPedestals", run_number)
    # sanity: check_ls_for_processing itself would NOT finalize this yet
    assert step2_lib.check_ls_for_processing(ctx).action == "wait"

    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01, run_end_grace_seconds=1)
    t.asset_state_store = FakeAssetStateStore()

    assert _drive(t) == []
    assert (ctx.working_dir / step2_lib.RUN_END_LOG_NAME).exists()


def test_file_watcher_asks_oms_once_a_poll(isolated_env, fake_eos, monkeypatch):
    """For both step2's run-ended check and the grace."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398601, start_time=now - timedelta(minutes=5), end_time=now, last_ls=100)])
    step2_lib.find_new_run("EcalPedestals")
    queries = []
    query = omsapi.OMSAPI.query
    monkeypatch.setattr(omsapi.OMSAPI, "query", lambda self, entity: queries.append(entity) or query(self, entity))
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=60)  # one poll, then it sleeps

    assert _drive(t, timeout=0.5) is None  # no files yet, and well within the grace: still polling
    assert queries == ["runs"]


def test_file_watcher_idle_when_no_active_run_dir(isolated_env):
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    assert _drive(t) is None


def test_file_watcher_active_run_ignores_a_finalized_run_dir(isolated_env):
    ctx = _seed_run("EcalPedestals", 398601)
    (ctx.working_dir / step2_lib.RUN_END_LOG_NAME).touch()
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals")
    assert t._active_run() is None


# --- run primer callable ------------------------------------------------------


RUN_START = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)


def _run_event(**fields):
    """The context of a primer run woken by the run watcher's event for run 398601."""
    payload = {"run_number": 398601, "run_start_time": RUN_START.isoformat(), "ended": False, "last_ls": 100}
    return {"triggering_asset_events": make_triggering({**payload, **fields})}


def test_prime_run_latches_every_calibration_from_the_event_asking_oms_nothing(isolated_env, dagbag):
    """It's still retried (PRIME_RETRY_KWARGS): the run watcher announces a run once."""
    omsapi.set_failure(True)  # every OMS query raises

    watch._prime_run(**_run_event())

    for calibration in CALIBRATIONS:
        run_start = isolated_env.data_dir / calibration / "run398601" / step2_lib.RUN_START_LOG_NAME
        assert run_start.read_text(encoding="utf-8") == RUN_START.isoformat()
    assert dagbag.dags[watch.RUN_PRIMER_DAG_ID].get_task("prime_run").retries == pp.PRIME_RETRY_KWARGS["retries"] > 0


def test_prime_run_is_idempotent(isolated_env):
    watch._prime_run(**_run_event())
    watch._prime_run(**_run_event())  # must not raise on the second call


def test_prime_run_leaves_out_a_calibration_an_ended_run_is_too_short_for(isolated_env):
    watch._prime_run(**_run_event(ended=True, last_ls=10))  # EcalPedestals' minLsToProcess is 50, the others' 1

    latched = {c for c in CALIBRATIONS if (isolated_env.data_dir / c / "run398601").exists()}
    assert latched == {"SiStripBad", "BeamSpot"}


def test_prime_run_skips_without_a_run_event(isolated_env):
    with pytest.raises(AirflowSkipException):
        watch._prime_run(**{"triggering_asset_events": {}})


# --- run_and_file_from_context (the _process_tasks input seam) ---------------


def test_run_and_file_from_context_reads_dag_run_conf():
    ctx = {"dag_run": SimpleNamespace(conf={"run_number": "398601", "file": "/eos/x.root"})}
    assert pp.run_and_file_from_context(ctx) == ("398601", "/eos/x.root")


def test_run_and_file_from_context_reads_triggering_asset_event():
    ctx = {"triggering_asset_events": make_triggering({"run_number": "398601", "file": "/eos/x.root"})}
    assert pp.run_and_file_from_context(ctx) == ("398601", "/eos/x.root")


def test_run_and_file_from_context_skips_when_neither_present():
    with pytest.raises(AirflowSkipException):
        pp.run_and_file_from_context({"dag_run": SimpleNamespace(conf={})})


# --- steps in pods of their own (NGT_STEP_POD_TEMPLATE) ------------------------


def test_step_pods_get_the_same_run_and_file_the_python_tasks_read():
    dag_run = SimpleNamespace(conf={"run_number": "398601", "file": "/eos/x.root"})
    assert watch._run_and_file(dag_run, {}) == ("398601", "/eos/x.root")
    events = make_triggering({"run_number": "398601", "file": "/eos/y.root"})
    assert watch._run_and_file(SimpleNamespace(conf={}), events) == ("398601", "/eos/y.root")


def test_steps_run_in_pods_from_the_template_when_the_deployment_gives_one(monkeypatch):
    pytest.importorskip("airflow.providers.cncf.kubernetes")
    template = {"apiVersion": "v1", "kind": "Pod", "spec": {"containers": [{"name": "base", "image": "cmssw"}]}}
    monkeypatch.setattr(watch, "STEP_POD_TEMPLATE", template)

    dag = watch._build_process_dag("EcalPedestals")
    kinds = {task.task_id: type(task).__name__ for task in dag.tasks}
    assert kinds == {
        "step2_express": "KubernetesPodOperator",
        "step3_alca": "KubernetesPodOperator",
        "step4_harvest": "KubernetesPodOperator",
        "step4_upload": "PythonOperator",
    }
    step2 = dag.get_task("step2_express")
    assert step2.pod_template_dict == template
    assert step2.arguments[:3] == ["step2_express", "--calibration", "EcalPedestals"]
    assert "ngt_run_and_file" in step2.arguments[4] and "ngt_run_and_file" in step2.arguments[6]
    assert list(step2.skip_on_exit_code) == [99]
    assert step2.retries == pp.LAUNCH_RETRY_KWARGS["retries"]
    assert dag.get_task("step4_harvest").max_active_tis_per_dag == 1


# --- thin chain smoke test through the shared _process_tasks callables ------


def test_watch_process_chain_runs_one_file_from_an_asset_event(isolated_env, fake_eos, job_runner):
    ctx2 = _seed_run("EcalPedestals", 398601)
    input_file = f"{ctx2.path_where_files_appear}/run398601_ls0051.root"
    fake_eos.add_file(input_file, run_number=398601, ls_numbers=[51])

    context = {
        "triggering_asset_events": make_triggering({"run_number": "398601", "file": input_file}),
    }

    step2_output = pp.make_step_callable("step2_express", "EcalPedestals")(**context)["step2_output"]
    assert len(job_runner) == 1
    Path(step2_output).write_bytes(b"(FAKE) RECO output\n")

    pp.make_step_callable("step3_alca", "EcalPedestals")(**context)
    alca_job_dir = next(p for p in ctx2.working_dir.iterdir() if p.name.startswith("alcaPromptJob_"))
    (alca_job_dir / "ecalPedsStep3_job.txt").touch()
    (alca_job_dir / "PromptCalibProdEcalPedestals.root").write_bytes(b"(FAKE) ALCARECO output\n")

    pp.make_step_callable("step4_harvest", "EcalPedestals")(**context)
    pp.make_step_callable("step4_upload", "EcalPedestals")(**context)
    assert len(job_runner) == 4
    assert job_runner[-1]["script_name"] == "UPLOAD.sh"
    assert (ctx2.working_dir / step2_lib.PROCESSED_LOG_NAME).exists()


def test_watch_process_step2_skips_an_already_processed_file(isolated_env, fake_eos, job_runner):
    ctx2 = _seed_run("EcalPedestals", 398601)
    input_file = f"{ctx2.path_where_files_appear}/run398601_ls0051.root"
    fake_eos.add_file(input_file, run_number=398601, ls_numbers=[51])
    (ctx2.working_dir / step2_lib.PROCESSED_LOG_NAME).write_text(str(Path(input_file)) + "\n", encoding="utf-8")

    context = {
        "triggering_asset_events": make_triggering({"run_number": "398601", "file": input_file}),
    }
    with pytest.raises(AirflowSkipException):
        pp.make_step_callable("step2_express", "EcalPedestals")(**context)
    assert len(job_runner) == 0


def _make_alca_output(working_dir, name):
    """One finished Step 3 job dir, as _step4_harvest's file scan sees it."""
    job_dir = working_dir / name
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "ecalPedsStep3_job.txt").touch()
    (job_dir / "PromptCalibProdEcalPedestals.root").write_bytes(b"(FAKE) ALCARECO output\n")
    return job_dir / "PromptCalibProdEcalPedestals.root"


def test_step4_upload_uploads_the_job_the_harvest_produced_not_a_recomputed_one(
    isolated_env, job_runner
):
    """Found live. The job dir is a hash of the harvest's input set, and that
    set grows as Step 3 keeps producing ALCARECO files. _step4_upload used to
    recompute it, so when a new file landed between the two tasks it resolved
    to a *different* directory -- one whose harvest had not run, leaving
    uploadConditions.py with no payload to read (it recorded one covering no
    lumisections), or worse one holding another harvest's payload. The upload
    must take the harvested set from the harvest's own result instead.
    """
    ctx2 = _seed_run("EcalPedestals", 398601)
    _make_alca_output(ctx2.working_dir, "alcaPromptJob_aaaaaaaaaa")
    context = {
        "triggering_asset_events": make_triggering({"run_number": "398601", "file": "irrelevant"}),
    }

    pp.make_step_callable("step4_harvest", "EcalPedestals")(**context)
    harvest_dir = job_runner[-1]["cwd"]
    assert job_runner[-1]["script_name"] == "HARVESTING.sh"

    # Step 3 delivers another ALCARECO file before the upload task runs, which
    # is what used to move the upload onto a different job directory.
    _make_alca_output(ctx2.working_dir, "alcaPromptJob_bbbbbbbbbb")

    pp.make_step_callable("step4_upload", "EcalPedestals")(**context)

    assert job_runner[-1]["script_name"] == "UPLOAD.sh"
    assert job_runner[-1]["cwd"] == harvest_dir, (
        "the upload ran in a different job directory than the harvest that produced its payload"
    )


def test_step4_upload_skips_when_the_harvest_recorded_nothing(isolated_env, job_runner):
    """No harvested set from the harvest means no payload exists to upload --
    skip rather than fall back to recomputing one, which is the bug above."""
    ctx2 = _seed_run("EcalPedestals", 398601)
    _make_alca_output(ctx2.working_dir, "alcaPromptJob_cccccccccc")
    context = {
        "triggering_asset_events": make_triggering({"run_number": "398601", "file": "irrelevant"}),
    }

    with pytest.raises(AirflowSkipException):
        pp.make_step_callable("step4_upload", "EcalPedestals")(**context)
    assert len(job_runner) == 0


def test_step4_harvest_skips_when_nothing_new(isolated_env):
    run_dir = isolated_env.data_dir / "EcalPedestals" / "run398601"
    run_dir.mkdir(parents=True)
    context = {
        "triggering_asset_events": make_triggering({"run_number": "398601", "file": "irrelevant"}),
    }
    with pytest.raises(AirflowSkipException):
        pp.make_step_callable("step4_harvest", "EcalPedestals")(**context)

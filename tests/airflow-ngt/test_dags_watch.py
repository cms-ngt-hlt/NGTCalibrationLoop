"""Tests for airflow_automation/airflow_dags/ngt_dags_watch.py + its triggers -- the AssetWatcher DAG
design: all-static assets driven by AssetWatchers, zero cron DAGs. See that
module's docstring and watch_asset_scheduling_design.md.

DagBag wiring integrity + direct unit tests of the watcher triggers' async
run() and of the tasks' callables, with OMS / EOS / job-launching, the
AssetStateStore and the Task SDK's task instance all faked. The process and
harvest DAGs' callables come from airflow_dags._process_tasks and are covered
here too, via the `run_and_file_from_context` seam and a chain test that drives
two files through the process DAG's tasks and the harvest and upload DAGs' after each.

Guarded by pytest.importorskip("airflow"), so it's skipped wherever
apache-airflow isn't installed and the rest of the suite still runs.
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("airflow")

import omsapi  # noqa: E402
from airflow.models import DagBag  # noqa: E402
from airflow.sdk import AssetAll, AssetAny, DeltaTriggerTimetable  # noqa: E402
from airflow.sdk.exceptions import AirflowFailException, AirflowSkipException  # noqa: E402
from airflow.sdk.execution_time.context import OutletEventAccessors  # noqa: E402
from airflow.serialization.serialized_objects import DagSerialization  # noqa: E402

AIRFLOW_DAGS_DIR = Path(__file__).resolve().parents[2] / "airflow_automation" / "airflow_dags"
if str(AIRFLOW_DAGS_DIR.parent) not in sys.path:  # so `import airflow_dags` resolves
    sys.path.insert(0, str(AIRFLOW_DAGS_DIR.parent))

import airflow_dags.ngt_dags_watch as watch  # noqa: E402
from airflow_dags import _process_tasks as pp  # noqa: E402
from airflow_dags import triggers as trig  # noqa: E402
from ngt_calibration_loop import step4  # noqa: E402
from ngt_calibration_loop import harvest_plan, lineage, run_step  # noqa: E402
from ngt_calibration_loop import step2 as step2_lib  # noqa: E402

CALIBRATIONS = ("SiStripBad", "EcalPedestals", "BeamSpot")
WATCH_DAG_IDS = {watch.RUN_PRIMER_DAG_ID} | {
    dag_id(calibration)
    for calibration in CALIBRATIONS
    for dag_id in (watch._process_dag_id, watch._harvest_dag_id, watch._upload_dag_id)
}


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


class FakeTaskInstance:
    """Stand-in for the Task SDK's RuntimeTaskInstance, as the callables use it: the XComs of the DAG run, shared
    between its tasks' instances, the states of its other tasks, and those of the DAG's other runs (one it doesn't
    know raises, as Airflow's would)."""

    def __init__(self, task_id, xcoms=None, task_states=None, run_id="asset_triggered__2026-11-19", dagrun_states=None):
        self.dag_id, self.run_id, self.task_id = "ngt_watch_x", run_id, task_id
        self.xcoms = {} if xcoms is None else xcoms
        self.task_states = task_states or {}
        self.dagrun_states = dagrun_states or {}

    def get_dagrun_state(self, dag_id, run_id):
        assert dag_id == self.dag_id
        return self.dagrun_states[run_id]

    def xcom_push(self, key, value):
        self.xcoms[(self.task_id, key)] = value

    def xcom_pull(self, task_ids, key):
        return self.xcoms.get((task_ids, key))

    def get_task_states(self, dag_id, run_ids, task_ids):
        assert (dag_id, run_ids) == (self.dag_id, [self.run_id])
        return {self.run_id: {task: state for task, state in self.task_states.items() if task in task_ids}}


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
    assert WATCH_DAG_IDS <= set(dagbag.dags)
    for dag_id in WATCH_DAG_IDS:
        retrying = dag_id.startswith(("ngt_watch_harvest_", "ngt_watch_upload_"))
        expected = "AssetOrTimeSchedule" if retrying else "AssetTriggeredTimetable"
        assert type(dagbag.dags[dag_id].timetable).__name__ == expected, dag_id


def _scheduled_assets(dag):
    """What a DAG's asset condition is (AssetAll, AssetAny), and its assets."""
    condition = dag.timetable.asset_condition
    return type(condition).__name__, list(condition.objects)


def _sole_scheduled_asset(dag):
    # schedule=[Asset(...)] -> AssetTriggeredTimetable(AssetAll(Asset(...)))
    _, objects = _scheduled_assets(dag)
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
        assert [t.task_id for t in dag.topological_sort()] == ["step2_express", "step3_alca", "announce"]
        asset = _sole_scheduled_asset(dag)
        assert asset.uri.rstrip("/") == f"ngt://files/{calibration.lower()}"
        assert len(asset.watchers) == 1
        watcher_trigger = asset.watchers[0].trigger
        assert type(watcher_trigger).__name__ == "LumisectionFileWatcherTrigger"
        assert watcher_trigger.calibration == calibration
        # retry policy comes from _process_tasks.LAUNCH_RETRY_KWARGS
        assert dag.get_task("step2_express").retries == 3
        # However Steps 2 and 3 went, the file's pass is over, which the harvest DAG waits for.
        announce = dag.get_task("announce")
        assert announce.trigger_rule == "all_done"
        assert [outlet.uri for outlet in announce.outlets] == [f"ngt://alcaprompt/{calibration.lower()}"]
        assert announce.retries == pp.BOOKKEEPING_RETRY_KWARGS["retries"] > 0
        # On 3.3, a DAG at max_active_runs drops the asset events that arrive while it waits; on 3.4 they queue.
        assert dag.max_active_runs == watch.PROCESS_MAX_ACTIVE_RUNS == (32 if watch.BATCH_ASSET_EVENTS else 1000)


def test_harvest_dags_are_woken_by_a_file_done_or_a_run_ended_and_plan_one_at_a_time(dagbag):
    for calibration in CALIBRATIONS:
        cal = calibration.lower()
        dag = dagbag.dags[watch._harvest_dag_id(calibration)]
        order = [t.task_id for t in dag.topological_sort()]
        assert [task_id for task_id in order if task_id != "report_failures"] == ["plan_harvests", "harvest", "close_runs"]
        # As many runs at once as the calibration's policy says (the YAMLs ship the default, 1), planning in turn.
        policy = harvest_plan.policy_from_config({})
        assert (dag.max_active_runs, dag.catchup) == (policy.max_parallel_harvest_plans, False)
        assert dag.get_task("plan_harvests").max_active_tis_per_dag == 1

        # And every RETRY_MINUTES, for a harvest an earlier run left: after a run's end, no event may come.
        kind, assets = _scheduled_assets(dag)
        assert (kind, [asset.uri for asset in assets]) == ("AssetAny", [f"ngt://alcaprompt/{cal}", f"ngt://run-ends/{cal}"])
        assert dag.timetable.timetable == DeltaTriggerTimetable(timedelta(minutes=watch.RETRY_MINUTES))
        (watcher,) = assets[1].watchers
        assert (watcher.name, type(watcher.trigger).__name__) == (f"ngt_{cal}_run_end_watch", "RunEndWatcherTrigger")
        assert watcher.trigger.calibration == calibration

        # A harvest per batch planned, as many at once across the runs as the calibration's policy says, each one
        # announcing itself to the upload DAG as soon as it's done.
        harvest = dag.get_task("harvest")
        assert (harvest.max_active_tis_per_dag, harvest.retries) == (policy.max_parallel_harvest_jobs,
                                                                     pp.LAUNCH_RETRY_KWARGS["retries"])
        assert [outlet.uri for outlet in harvest.outlets] == [f"ngt://payloads/{cal}"]
        assert {task.task_id: task.trigger_rule for task in dag.tasks if task.trigger_rule != "all_success"} == {
            "close_runs": "all_done", "report_failures": "one_failed",
        }

        # A DAG run's state is its leaves': report_failures, beside close_runs, fails it if a harvest did.
        report_failures = dag.get_task("report_failures")
        assert (report_failures.upstream_task_ids, report_failures.retries) == ({"harvest"}, 0)
        assert {task.task_id for task in dag.leaves} == {"close_runs", "report_failures"}
        with pytest.raises(AirflowFailException, match="failed"):
            pp.fail_the_dag_run()


def test_upload_dags_are_woken_by_a_payload_and_now_and_then_and_run_one_at_a_time(dagbag):
    for calibration in CALIBRATIONS:
        cal = calibration.lower()
        dag = dagbag.dags[watch._upload_dag_id(calibration)]
        order = [t.task_id for t in dag.topological_sort()]
        assert [task_id for task_id in order if task_id != "report_failures"] == ["plan_uploads", "upload", "close_runs"]
        assert (dag.max_active_runs, dag.catchup) == (1, False)

        # Each harvest's event, and every RETRY_MINUTES besides, for the uploads an earlier run left.
        assert [asset.uri for asset in dag.timetable.asset_condition.objects] == [f"ngt://payloads/{cal}"]
        assert dag.timetable.timetable == DeltaTriggerTimetable(timedelta(minutes=watch.RETRY_MINUTES))
        assert watch.RETRY_MINUTES == 30

        upload = dag.get_task("upload")
        assert (upload.max_active_tis_per_dagrun, upload.retries) == (1, pp.UPLOAD_RETRY_KWARGS["retries"])
        assert {task.task_id: task.trigger_rule for task in dag.tasks if task.trigger_rule != "all_success"} == {
            "close_runs": "all_done", "report_failures": "one_failed",
        }
        report_failures = dag.get_task("report_failures")
        assert (report_failures.upstream_task_ids, report_failures.retries) == ({"upload"}, 0)
        assert {task.task_id for task in dag.leaves} == {"close_runs", "report_failures"}


def test_without_retry_minutes_the_harvest_and_upload_dags_are_woken_by_events_alone(monkeypatch):
    monkeypatch.setattr(watch, "RETRY_MINUTES", 0)
    harvest_dag = watch._build_harvest_dag("EcalPedestals")
    upload_dag = watch._build_upload_dag("EcalPedestals")

    assert type(harvest_dag.timetable).__name__ == type(upload_dag.timetable).__name__ == "AssetTriggeredTimetable"
    assert [asset.uri for asset in harvest_dag.timetable.asset_condition.objects] == [
        "ngt://alcaprompt/ecalpedestals", "ngt://run-ends/ecalpedestals"]
    assert [asset.uri for asset in upload_dag.timetable.asset_condition.objects] == ["ngt://payloads/ecalpedestals"]


def test_every_dag_is_woken_by_assets_and_only_the_harvest_and_upload_dags_by_a_timer_too(dagbag):
    for dag_id in WATCH_DAG_IDS:
        timetable = dagbag.dags[dag_id].timetable
        assert timetable.asset_condition is not None, dag_id
        on_a_timer_too = type(timetable).__name__ == "AssetOrTimeSchedule"
        assert on_a_timer_too == dag_id.startswith(("ngt_watch_harvest_", "ngt_watch_upload_")), dag_id


def _patch_harvest_policy(isolated_env, **harvest):
    """EcalPedestals' step_4_config.harvest, with these keys changed."""
    path = isolated_env.calib_yaml_dir / "EcalPedestals.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_4_config"]["harvest"].update(harvest)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_each_dag_says_how_its_runs_take_their_events_the_harvest_dags_as_their_policy_says(isolated_env, monkeypatch):
    """What Airflow 3.4 acts on: a run per event for the primer and the process DAGs; for a harvest DAG one run for all
    those queued meanwhile, at most one per min_period_seconds. Its harvests at once are max_parallel_harvest_jobs, its
    runs at once max_parallel_harvest_plans."""
    _patch_harvest_policy(isolated_env, max_parallel_harvest_jobs=2, max_parallel_harvest_plans=3,
                          min_period_seconds=120)
    stated = []
    schedule = watch._asset_schedule
    monkeypatch.setattr(watch, "_asset_schedule", lambda condition, **how: stated.append(how) or schedule(condition, **how))

    watch._build_run_primer_dag()
    watch._build_process_dag("EcalPedestals")
    harvest_dag = watch._build_harvest_dag("EcalPedestals")

    assert stated == [{"batch": False, "min_period": 0}, {"batch": False, "min_period": 0}, {"batch": True, "min_period": 120}]
    assert (harvest_dag.get_task("harvest").max_active_tis_per_dag, harvest_dag.max_active_runs) == (2, 3)


@pytest.mark.skipif(not watch.BATCH_ASSET_EVENTS, reason="needs Airflow 3.4's batch_asset_events")
def test_on_airflow_3_4_each_dags_runs_take_their_events_as_it_says_serialized_too(dagbag):
    """A run per event for the primer and the process DAGs, one for every event queued for a harvest DAG: read back
    from the DAGs' serialized form too, as the scheduler reads them (3.4.0b1 read a missing setting as batching)."""
    expected = {watch.RUN_PRIMER_DAG_ID: False}
    for calibration in CALIBRATIONS:
        expected.update({watch._process_dag_id(calibration): False, watch._harvest_dag_id(calibration): True,
                         watch._upload_dag_id(calibration): True})

    for dag_id, batch in expected.items():
        dag = dagbag.dags[dag_id]
        assert dag.timetable.batch_asset_events is batch, dag_id
        serialized = DagSerialization.from_dict(DagSerialization.to_dict(dag))
        assert serialized.timetable.batch_asset_events is batch, dag_id


@pytest.mark.skipif(watch.AssetAndTimeSchedule is None, reason="needs Airflow 3.4's AssetAndTimeSchedule")
def test_on_airflow_3_4_min_period_seconds_rate_limits_the_harvest_dag(isolated_env):
    """At most one harvest DAG run per period, and only once an event came: an AssetAndTimeSchedule, without catchup,
    which would run the periods a quiet spell missed back to back."""
    _patch_harvest_policy(isolated_env, min_period_seconds=120)
    dag = watch._build_harvest_dag("EcalPedestals")

    assert (type(dag.timetable).__name__, dag.catchup) == ("AssetAndTimeSchedule", False)
    serialized = DagSerialization.from_dict(DagSerialization.to_dict(dag))
    assert type(serialized.timetable).__name__ == "AssetAndTimeSchedule"
    assert [asset.uri for asset in serialized.timetable.asset_condition.objects] == [
        "ngt://alcaprompt/ecalpedestals", "ngt://run-ends/ecalpedestals"]


def _patch_upload_policy(isolated_env, **upload):
    """EcalPedestals' step_4_config.upload, with these keys changed."""
    path = isolated_env.calib_yaml_dir / "EcalPedestals.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_4_config"]["upload"].update(upload)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


@pytest.mark.skipif(watch.AssetAndTimeSchedule is None, reason="needs Airflow 3.4's AssetAndTimeSchedule")
def test_on_airflow_3_4_upload_min_period_seconds_rate_limits_the_upload_dag_instead_of_its_timer(isolated_env):
    _patch_upload_policy(isolated_env, min_period_seconds=300)
    dag = watch._build_upload_dag("EcalPedestals")

    assert (type(dag.timetable).__name__, dag.catchup) == ("AssetAndTimeSchedule", False)
    assert [asset.uri for asset in dag.timetable.asset_condition.objects] == ["ngt://payloads/ecalpedestals"]


def test_the_dags_parse_with_the_default_policy_where_no_calibration_yaml_can_be_read(tmp_path, monkeypatch, caplog):
    """As a dag-processor that isn't told where the YAMLs are: a warning, not an import error for every DAG here."""
    monkeypatch.setenv("NGT_CALIBRATION_YAML_DIR", str(tmp_path / "nowhere"))

    assert DagBag(dag_folder=str(AIRFLOW_DAGS_DIR)).import_errors == {}
    harvest = watch._build_harvest_dag("EcalPedestals").get_task("harvest")
    assert harvest.max_active_tis_per_dag == harvest_plan.policy_from_config({}).max_parallel_harvest_jobs
    assert "EcalPedestals's harvest policy can't be read" in caplog.text
    assert watch._build_upload_dag("EcalPedestals").max_active_runs == 1
    assert "EcalPedestals's upload policy can't be read" in caplog.text


# --- _asset_schedule: Airflow 3.4's scheduling, where it's there ------------------


def test_asset_schedule_without_airflow_3_4_is_the_condition_alone(monkeypatch, caplog):
    monkeypatch.setattr(watch, "AssetAndTimeSchedule", None)
    monkeypatch.setattr(watch, "BATCH_ASSET_EVENTS", False)
    asset = watch.FILE_ASSETS["EcalPedestals"]
    either = AssetAny(watch.ALCAPROMPT_ASSETS["EcalPedestals"], watch.RUN_END_ASSETS["EcalPedestals"])

    assert watch._asset_schedule([asset], batch=False, min_period=0) == [asset]
    assert not caplog.text
    # No rate limit: a warning, and a run whenever an event comes.
    assert watch._asset_schedule(either, batch=True, min_period=120) is either
    assert "min_period_seconds 120 needs Airflow 3.4" in caplog.text


def test_asset_schedule_with_airflow_3_4_says_how_runs_take_their_events(monkeypatch):
    made = []

    def timetable(kind):
        return lambda **kwargs: made.append((kind, kwargs)) or kind

    monkeypatch.setattr(watch, "BATCH_ASSET_EVENTS", True)
    monkeypatch.setattr(watch, "AssetTriggeredTimetable", timetable("asset-triggered"))
    monkeypatch.setattr(watch, "AssetAndTimeSchedule", timetable("asset-and-time"))
    asset = watch.FILE_ASSETS["EcalPedestals"]
    either = AssetAny(watch.ALCAPROMPT_ASSETS["EcalPedestals"], watch.RUN_END_ASSETS["EcalPedestals"])

    assert watch._asset_schedule([asset], batch=False, min_period=0) == "asset-triggered"
    assert watch._asset_schedule(either, batch=True, min_period=0) == "asset-triggered"
    assert watch._asset_schedule(either, batch=True, min_period=120) == "asset-and-time"
    assert made == [
        ("asset-triggered", {"assets": AssetAll(asset), "batch_asset_events": False}),
        ("asset-triggered", {"assets": either, "batch_asset_events": True}),
        ("asset-and-time", {"timetable": DeltaTriggerTimetable(timedelta(seconds=120)), "assets": either}),
    ]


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


def test_file_watcher_notes_a_file_as_handed_out_before_its_event(isolated_env, fake_eos):
    """For the harvest planner, which counts the file in flight from then on, and the run as not over."""
    ctx = _seed_run("EcalPedestals", 398601)
    fake_eos.add_file(f"{ctx.path_where_files_appear}/run398601_ls0051.root", run_number=398601, ls_numbers=[51])
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    async def _first_event():
        async for event in t.run():
            # run() is held at its yield: what's on disk now was written before the event.
            return event.payload, harvest_plan.read_handed_out(ctx.working_dir)

    event, handed_out = asyncio.run(asyncio.wait_for(_first_event(), 1.5))

    assert handed_out == {event["file"]: {51}}


RUN_END_TIME = datetime(2026, 11, 19, 9, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    "decision, record",
    [
        (
            {"still_have_time": True, "run_end_time": RUN_END_TIME, "last_ls": 60},
            {"reason": "files_caught_up", "oms_end_time": RUN_END_TIME.isoformat(), "last_ls_oms": 60},
        ),
        ({"still_have_time": False}, {"reason": "latch_time_expired"}),
    ],
    ids=["files-caught-up", "latch-time-expired"],
)
def test_file_watcher_finalizes_on_check_ls_final_saying_why(isolated_env, fake_eos, monkeypatch, decision, record):
    ctx = _seed_run("EcalPedestals", 398601)
    monkeypatch.setattr(
        step2_lib,
        "check_ls_for_processing",
        lambda _ctx: step2_lib.CycleDecision(action="final", ls_to_process=set(), **decision),
    )
    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")] = {"emitted_run398601": ["/x.root"]}

    events = _drive(t)

    assert events == []  # run() returned, nothing yielded
    run_end = harvest_plan.read_run_end(ctx.working_dir)
    assert run_end.pop("ended_at")
    assert run_end == {**record, "files_handed_out": 1}  # the one in its watermark, which goes
    assert "emitted_run398601" not in t.asset_state_store.by_name[trig.files_asset_name("EcalPedestals")]


def test_file_watcher_finalizes_when_oms_run_end_grace_expires(isolated_env, fake_eos):
    now = datetime.now(timezone.utc)
    end_time = now - timedelta(seconds=3)
    omsapi.configure_runs([make_run(398601, start_time=now - timedelta(minutes=5), end_time=end_time, last_ls=100)])
    run_number = step2_lib.find_new_run("EcalPedestals")
    ctx = step2_lib.build_run_context("EcalPedestals", run_number)
    # sanity: check_ls_for_processing itself would NOT finalize this yet
    assert step2_lib.check_ls_for_processing(ctx).action == "wait"

    t = trig.LumisectionFileWatcherTrigger("EcalPedestals", poll_interval=0.01, run_end_grace_seconds=1)
    t.asset_state_store = FakeAssetStateStore()

    assert _drive(t) == []
    run_end = harvest_plan.read_run_end(ctx.working_dir)
    assert (run_end["reason"], run_end["last_ls_oms"], run_end["files_handed_out"]) == ("end_grace_expired", 100, 0)
    assert run_end["oms_end_time"] == end_time.replace(microsecond=0).isoformat()  # OMS's, to the second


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


# --- RunEndWatcherTrigger ------------------------------------------------------------


def _ended_run(isolated_env, run_number, run_end=""):
    """An EcalPedestals run whose runEnd.log says `run_end`."""
    working_dir = isolated_env.data_dir / "EcalPedestals" / f"run{run_number}"
    working_dir.mkdir(parents=True)
    (working_dir / step2_lib.RUN_START_LOG_NAME).write_text(RUN_START.isoformat(), encoding="utf-8")
    (working_dir / step2_lib.RUN_END_LOG_NAME).write_text(run_end, encoding="utf-8")


def test_run_end_watcher_announces_each_ended_run_once_with_what_its_run_end_says(isolated_env):
    _ended_run(isolated_env, 398601, json.dumps({"reason": "files_caught_up", "last_ls_oms": 100}))
    _ended_run(isolated_env, 398602)  # empty, as the original loops write it
    t = trig.RunEndWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()

    # One per run() invocation, as the triggerer restarts it after each.
    assert _drive(t) == [{"run_number": 398601, "reason": "files_caught_up", "last_ls_oms": 100}]
    assert _drive(t) == [{"run_number": 398602}]
    assert _drive(t) is None  # both announced: it keeps polling
    announced = t.asset_state_store.by_name[trig.run_ends_asset_name("EcalPedestals")]["announced_runs"]
    assert announced == ["398601", "398602"]


def test_run_end_watcher_passes_over_a_run_announced_already_and_one_still_going(isolated_env):
    _ended_run(isolated_env, 398601)
    _seed_run("EcalPedestals", 398602)  # latched, no runEnd.log
    t = trig.RunEndWatcherTrigger("EcalPedestals", poll_interval=0.01)
    t.asset_state_store = FakeAssetStateStore()
    t.asset_state_store.by_name[trig.run_ends_asset_name("EcalPedestals")] = {"announced_runs": ["398601"]}

    assert _drive(t) is None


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
        "announce": "PythonOperator",
    }
    step2 = dag.get_task("step2_express")
    assert step2.pod_template_dict == template
    assert step2.arguments[:3] == ["step2_express", "--calibration", "EcalPedestals"]
    assert "ngt_run_and_file" in step2.arguments[4] and "ngt_run_and_file" in step2.arguments[6]
    assert list(step2.skip_on_exit_code) == [99]
    assert step2.retries == pp.LAUNCH_RETRY_KWARGS["retries"]

    # The harvests too, one pod per batch, mapped over what plan_harvests returns: their command lines (below).
    harvest_dag = watch._build_harvest_dag("EcalPedestals")
    harvest = harvest_dag.get_task("harvest")
    assert harvest.operator_class.__name__ == "KubernetesPodOperator"
    assert harvest.partial_kwargs["pod_template_dict"] == template
    assert harvest.partial_kwargs["skip_on_exit_code"] == run_step.EXIT_NOTHING_TO_DO
    assert harvest.max_active_tis_per_dag == harvest_plan.policy_from_config({}).max_parallel_harvest_jobs
    assert harvest.upstream_task_ids == {"plan_harvests"}
    assert [outlet.uri for outlet in harvest.outlets] == ["ngt://payloads/ecalpedestals"]
    upload = watch._build_upload_dag("EcalPedestals").get_task("upload")
    assert upload.operator_class.__name__ == "PythonOperator"


@pytest.mark.usefixtures("default_harvest_policies")
def test_in_a_pod_a_planned_harvest_is_run_steps_command_line(isolated_env, job_runner):
    """What a harvest's pod runs, `python3 -m ngt_calibration_loop.run_step <its arguments>`, harvests the batch."""
    ctx = _seed_run("EcalPedestals", 398601)
    _step3_outputs(ctx.working_dir, 51)

    (planned,) = pp.make_plan_harvests_callable("EcalPedestals", pods=True)(ti=FakeTaskInstance("plan_harvests"))
    arguments = planned["arguments"]
    job_dir = Path(arguments[arguments.index("--batch") + 1])
    _harvester_writes(job_dir)

    assert arguments[:5] == ["harvest_batch", "--calibration", "EcalPedestals", "--run", "398601"]
    assert run_step.main(arguments) == 0
    assert harvest_plan.read_record(job_dir).payload == str(job_dir / "NGTCalibEcalPedestals.db")


@pytest.mark.usefixtures("default_harvest_policies")
def test_plan_harvests_leaves_a_batch_to_the_dag_run_still_harvesting_it(isolated_env, caplog):
    """harvest.max_parallel_harvest_plans above 1: run b plans while run a, which planned LS 51's batch, may still
    harvest it."""
    ctx = _seed_run("EcalPedestals", 398601)
    _step3_outputs(ctx.working_dir, 51)
    plan_harvests = pp.make_plan_harvests_callable("EcalPedestals", pods=False)
    (planned,) = plan_harvests(ti=FakeTaskInstance("plan_harvests", run_id="run a"))
    assert harvest_plan.read_record(planned["op_kwargs"]["job_dir"]).planned_by == "run a"

    assert plan_harvests(ti=FakeTaskInstance("plan_harvests", run_id="run b", dagrun_states={"run a": "running"})) == []
    # Over, it's planned again; and so it is if Airflow can't say, with a warning.
    assert plan_harvests(ti=FakeTaskInstance("plan_harvests", run_id="run b", dagrun_states={"run a": "failed"})) == [
        planned]
    assert plan_harvests(ti=FakeTaskInstance("plan_harvests", run_id="run c")) == [planned]
    assert "The state of ngt_watch_x's run run b can't be read" in caplog.text


@pytest.mark.usefixtures("default_harvest_policies")
def test_a_retried_plan_harvests_harvests_what_its_failed_try_planned(isolated_env, monkeypatch):
    """Its first try wrote the batch, then failed: the retry, in the same DAG run, which is running, has it to harvest."""
    ctx = _seed_run("EcalPedestals", 398601)
    _step3_outputs(ctx.working_dir, 51)
    plan_harvests = pp.make_plan_harvests_callable("EcalPedestals", pods=False)
    ti = FakeTaskInstance("plan_harvests", run_id="run a", dagrun_states={"run a": "running"})
    write_batches = harvest_plan.write_batches

    def _write_then_fail(*args, **kwargs):
        write_batches(*args, **kwargs)
        raise OSError("the data volume went away")

    monkeypatch.setattr(harvest_plan, "write_batches", _write_then_fail)
    with pytest.raises(OSError):
        plan_harvests(ti=ti)
    monkeypatch.setattr(harvest_plan, "write_batches", write_batches)

    (planned,) = plan_harvests(ti=ti)
    assert harvest_plan.read_record(planned["op_kwargs"]["job_dir"]).planned_by == "run a"


# --- the process, harvest and upload DAGs' callables, chained -------------------------


ALCAPROMPT = watch.ALCAPROMPT_ASSETS["EcalPedestals"]
PAYLOADS = watch.PAYLOAD_ASSETS["EcalPedestals"]


def _process_file(ctx, fake_eos, ls):
    """A process DAG run, the file watcher's for the file of LS `ls` of run 398601: Steps 2 and 3, with the outputs
    their jobs would write, then announce. Returns announce's event's extra."""
    input_file = f"{ctx.path_where_files_appear}/run398601_ls{ls:04d}.root"
    fake_eos.add_file(input_file, run_number=398601, ls_numbers=[ls])
    harvest_plan.record_handed_out(ctx.working_dir, input_file, [ls])
    payload = {"run_number": "398601", "file": input_file, "lumisections": [ls]}
    context = {"triggering_asset_events": make_triggering(payload)}

    step2_output = pp.make_step_callable("step2_express", "EcalPedestals")(**context)["step2_output"]
    Path(step2_output).write_bytes(b"(FAKE) RECO output\n")
    step3_job_dir = pp.make_step_callable("step3_alca", "EcalPedestals")(**context)["step3_job_dir"]
    _make_alca_output(Path(step3_job_dir).parent, Path(step3_job_dir).name)

    outlet_events = OutletEventAccessors()
    ti = FakeTaskInstance("announce", task_states={"step3_alca": "success"})
    pp.make_announce_callable("EcalPedestals", ALCAPROMPT)(**context, ti=ti, outlet_events=outlet_events)
    return outlet_events[ALCAPROMPT].extra


def _run_harvest_and_upload_dags():
    """An EcalPedestals harvest DAG run in the worker, its tasks' callables in their order, each harvest's job leaving
    a payload of its own; then the upload DAG run its harvests' events wake. Returns what each task did: payloads, each
    harvest's event's extra; closed, the runs either DAG's close_runs closed."""
    planned = pp.make_plan_harvests_callable("EcalPedestals", pods=False)(ti=FakeTaskInstance("plan_harvests"))
    payloads = []
    for batch in planned:
        _harvester_writes(Path(batch["op_kwargs"]["job_dir"]))
        outlet_events = OutletEventAccessors()
        pp.make_harvest_callable("EcalPedestals", PAYLOADS)(**batch["op_kwargs"], outlet_events=outlet_events)
        payloads.append(outlet_events[PAYLOADS].extra)
    closed = harvest_plan.close_finished_runs("EcalPedestals")

    uploads = pp.make_plan_uploads_callable("EcalPedestals")()
    for upload in uploads:
        pp.make_batch_callable("upload_batch", "EcalPedestals")(**upload["op_kwargs"])
    closed += harvest_plan.close_finished_runs("EcalPedestals")
    return SimpleNamespace(planned=planned, payloads=payloads, uploads=uploads, closed=closed)


@pytest.mark.usefixtures("default_harvest_policies")
def test_two_files_through_the_process_and_harvest_dags_harvested_and_uploaded_once_each(
        isolated_env, fake_eos, job_runner):
    ctx = _seed_run("EcalPedestals", 398601)

    announced = _process_file(ctx, fake_eos, 51)
    first = _run_harvest_and_upload_dags()
    again = _run_harvest_and_upload_dags()  # woken once more, with nothing new
    _process_file(ctx, fake_eos, 52)
    second = _run_harvest_and_upload_dags()
    step2_lib.mark_run_ended(ctx, "files_caught_up")
    last = _run_harvest_and_upload_dags()  # by the run's end: nothing left to do, and the run closes

    assert announced == {"run": 398601, "file": announced["file"], "status": "ok", "lumisections": [51]}
    assert [(payload["window"], payload["lumisections"]) for payload in first.payloads] == [([51, 51], [51])]
    assert (again.planned, again.payloads, again.uploads, again.closed) == ([], [], [], [])
    assert [(payload["window"], payload["lumisections"]) for payload in second.payloads] == [([51, 52], [51, 52])]
    assert (last.planned, last.payloads, last.uploads, last.closed) == ([], [], [], [398601])
    # Each payload harvested once and uploaded once, in its own job directory.
    job_dirs = [first.payloads[0]["job_dir"], second.payloads[0]["job_dir"]]
    assert [call["cwd"] for call in job_runner if call["script_name"] == "HARVESTING.sh"] == job_dirs
    assert [call["cwd"] for call in job_runner if call["script_name"] == "UPLOAD.sh"] == job_dirs
    assert harvest_plan.plan_calibration("EcalPedestals") == []  # closed, for good


@pytest.mark.parametrize(
    "step3_state, status",
    [("success", "ok"), ("skipped", "skipped"), ("upstream_failed", "failed"), ("failed", "failed")],
)
def test_announce_marks_the_file_done_however_step_3_went_and_says_how(isolated_env, step3_state, status):
    ctx = _seed_run("EcalPedestals", 398601)
    harvest_plan.record_handed_out(ctx.working_dir, "/eos/raw/run398601_ls0051.root", [51])
    step2_lib.mark_run_ended(ctx, "files_caught_up")
    assert harvest_plan.close_finished_runs("EcalPedestals") == []  # its one file is in flight
    payload = {"run_number": "398601", "file": "/eos/raw/run398601_ls0051.root", "lumisections": [51]}
    outlet_events = OutletEventAccessors()
    ti = FakeTaskInstance("announce", task_states={"step2_express": "success", "step3_alca": step3_state})

    pp.make_announce_callable("EcalPedestals", ALCAPROMPT)(
        triggering_asset_events=make_triggering(payload), ti=ti, outlet_events=outlet_events
    )

    assert outlet_events[ALCAPROMPT].extra == {"run": 398601, "file": payload["file"], "status": status,
                                               "lumisections": [51]}
    marker = harvest_plan.done_marker_path(ctx.working_dir, payload["file"])
    assert json.loads(marker.read_text(encoding="utf-8"))["status"] == status
    assert harvest_plan.close_finished_runs("EcalPedestals") == [398601]  # its pass is over: the run can close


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
    """One finished Step 3 job dir, as the harvest planner's scan finds it: its witness file and its output."""
    job_dir = working_dir / name
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "ecalPedsStep3_job.txt").touch()
    (job_dir / "PromptCalibProdEcalPedestals.root").write_bytes(b"(FAKE) ALCARECO output\n")
    return job_dir / "PromptCalibProdEcalPedestals.root"


def _step3_outputs(working_dir, *lumisections):
    """A finished Step 3 job for each of these LS of run 398601, with the lineage Step 3 writes for its output."""
    for ls in lumisections:
        output = _make_alca_output(working_dir, f"alcaPromptJob_run398601_LS{ls:04d}To{ls:04d}")
        lineage.write(output, [ls], [f"/eos/raw/run398601_ls{ls:04d}.root"])


def _harvester_writes(job_dir):
    """The payload HARVESTING.sh leaves in its job directory, which the job runner doesn't run: bytes of its own."""
    Path(job_dir, "NGTCalibEcalPedestals.db").write_bytes(f"(FAKE) payload of {Path(job_dir).name}".encode())


@pytest.mark.usefixtures("default_harvest_policies")
def test_an_upload_takes_its_payload_from_the_batch_planned_even_once_step_3_made_more(isolated_env, job_runner):
    """Found live with the per-file Step 4: its upload worked out the harvest's job directory again from the Step 3
    outputs there by then, and with one more it named a directory whose harvest hadn't run. A planned batch's upload
    is given its job directory."""
    ctx = _seed_run("EcalPedestals", 398601)
    _step3_outputs(ctx.working_dir, 51)
    (planned,) = pp.make_plan_harvests_callable("EcalPedestals", pods=False)(ti=FakeTaskInstance("plan_harvests"))
    job_dir = planned["op_kwargs"]["job_dir"]
    _harvester_writes(job_dir)
    pp.make_batch_callable("harvest_batch", "EcalPedestals")(**planned["op_kwargs"])

    _step3_outputs(ctx.working_dir, 52)  # before the upload
    (upload,) = pp.make_plan_uploads_callable("EcalPedestals")()
    pp.make_batch_callable("upload_batch", "EcalPedestals")(**upload["op_kwargs"])

    assert [(call["script_name"], call["cwd"]) for call in job_runner] == [("HARVESTING.sh", job_dir),
                                                                           ("UPLOAD.sh", job_dir)]


@pytest.mark.usefixtures("default_harvest_policies")
def test_a_batch_harvested_without_a_payload_says_so_and_makes_no_upload(isolated_env, job_runner):
    ctx = _seed_run("EcalPedestals", 398601)
    _step3_outputs(ctx.working_dir, 51)
    (planned,) = pp.make_plan_harvests_callable("EcalPedestals", pods=False)(ti=FakeTaskInstance("plan_harvests"))
    job_runner.queue_failure(returncode=step4.NO_PAYLOAD_EXIT_CODE, match="HARVESTING")
    outlet_events = OutletEventAccessors()

    result = pp.make_harvest_callable("EcalPedestals", PAYLOADS)(**planned["op_kwargs"], outlet_events=outlet_events)

    assert result["payload"] is None  # an outcome, not a skip: the batch is done, and its event says so
    assert (outlet_events[PAYLOADS].extra["payload"], outlet_events[PAYLOADS].extra["window"]) == (None, [51, 51])
    assert pp.make_plan_uploads_callable("EcalPedestals")() == []
    with pytest.raises(AirflowSkipException, match="has no payload to upload"):  # its upload, cleared by hand
        pp.make_batch_callable("upload_batch", "EcalPedestals")(**planned["op_kwargs"])
    assert [call["script_name"] for call in job_runner] == ["HARVESTING.sh"]

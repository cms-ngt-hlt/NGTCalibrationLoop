"""What the process and harvest DAGs' tasks call (`ngt_dags_watch.py`), and the retry settings and constants the DAGs
share: in a module of its own, unit-testable without parsing a DAG (tests/airflow-ngt/test_dags_watch.py). What each
step does is the library's (`ngt_calibration_loop/run_step.py`, which also runs it outside Airflow), and so is what the
harvest DAG plans (`ngt_calibration_loop/harvest_plan.py`): a task here only finds its DAG run's file or batch, turns
"nothing to do" into a skip, and puts what happened on an Asset event.

It defines no DAGs, so that a DAG file can import it without Airflow's DagBag collecting that file's DAGs twice.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

from airflow.sdk.exceptions import AirflowFailException, AirflowSkipException

from airflow_dags.triggers import DEFAULT_RUN_END_GRACE_SECONDS
from ngt_calibration_loop import harvest_plan, run_step

FILE_POLL_INTERVAL_SECONDS = float(os.environ.get("NGT_FILE_POLL_SECONDS", 5))
# How long a file watcher keeps waiting once OMS says its run has ended: run-end relative, unlike step2's
# max_latch_time_hours (triggers.LumisectionFileWatcherTrigger). airflow_env.sh makes it short for the live tests.
RUN_END_GRACE_SECONDS = float(
    os.environ.get("NGT_RUN_END_GRACE_SECONDS", DEFAULT_RUN_END_GRACE_SECONDS)
)
DAG_START_DATE = datetime(2024, 1, 1, tzinfo=timezone.utc)
DEFAULT_ARGS = {"owner": "ngt-calibration"}

# Applied to every task that actually launches a CMSSW job (step2/3's own job,
# step4's harvest) -- same policy regardless of step.
LAUNCH_RETRY_KWARGS = dict(
    retries=3, retry_delay=timedelta(minutes=2), retry_exponential_backoff=True, execution_timeout=timedelta(hours=2)
)
# Decoupled from the above so a transient condDB upload failure retries on its
# own without redoing ALCAHARVEST.
UPLOAD_RETRY_KWARGS = dict(
    retries=5, retry_delay=timedelta(minutes=1), retry_exponential_backoff=True, execution_timeout=timedelta(minutes=30)
)
# The run watcher announces a run once, so a prime_run that fails (on the data
# volume, say) is retried rather than losing the run.
PRIME_RETRY_KWARGS = dict(
    retries=5, retry_delay=timedelta(seconds=30), retry_exponential_backoff=True, execution_timeout=timedelta(minutes=10)
)
# The harvest's bookkeeping on the data volume: a file's done marker, without which its run never ends, and the plans.
# Seconds of work, retried soon rather than at the next DAG run.
BOOKKEEPING_RETRY_KWARGS = dict(
    retries=3, retry_delay=timedelta(seconds=30), retry_exponential_backoff=True, execution_timeout=timedelta(minutes=10)
)
# The states of a harvest DAG run that may still be harvesting the batches it planned.
LIVE_DAG_RUN_STATES = ("queued", "running")


def latest_event_payload(context):
    """The payload of the newest Asset event that triggered this DAG run, {} if none did. A watcher's TriggerEvent
    payload lands under the event's extra["payload"] (Trigger.submit_event)."""
    events_by_asset = context.get("triggering_asset_events") or {}
    all_events = [event for events in events_by_asset.values() for event in events]
    if not all_events:
        return {}

    def _ts(event):
        return getattr(event, "timestamp", None) or datetime.min.replace(tzinfo=timezone.utc)

    extra = dict(getattr(max(all_events, key=_ts), "extra", None) or {})
    return extra["payload"] if isinstance(extra.get("payload"), dict) else extra


def run_and_file_from_context(context):
    """``(run_number, file_path)`` for a per-file process task: from ``dag_run.conf`` if it has both, so that one file
    can be re-processed by hand, else from the triggering Asset event, which LumisectionFileWatcherTrigger gives
    ``{"run_number", "file"}``. With neither (a bare manual trigger), there's nothing to act on: a skip."""
    dag_run = context.get("dag_run")
    conf = getattr(dag_run, "conf", None) or {}
    if "file" in conf and "run_number" in conf:
        return str(conf["run_number"]), str(conf["file"])

    payload = latest_event_payload(context)
    if not payload:
        raise AirflowSkipException("no dag_run.conf and no triggering Asset event -- nothing to process")
    return str(payload["run_number"]), str(payload["file"])


def _run_step(step_function, *args):
    """One of run_step's steps, with nothing to do as a skip."""
    try:
        return step_function(*args)
    except run_step.NothingToDo as exc:
        raise AirflowSkipException(str(exc)) from exc


def make_step_callable(step, calibration):
    """The python_callable of the process DAGs' task `step`, one of run_step.STEPS: the library's step for this DAG
    run's file. Its result, which it also leaves on disk for the next step, becomes the task's return value; nothing
    to do becomes a skip."""

    def _call_step(**context):
        run_number, file_path = run_and_file_from_context(context)
        return _run_step(run_step.STEPS[step], calibration, run_number, file_path)

    return _call_step


def make_announce_callable(calibration, asset):
    """The python_callable of the process DAGs' last task, `announce`, which runs however Steps 2 and 3 went: it marks
    the file's pass over (run_step.mark_file_done), which the harvest planner waits for before a run is over, and puts
    {run, file, status, lumisections} on the calibration's ngt://alcaprompt `asset`, which wakes its harvest DAG.
    status is "ok" if Step 3 succeeded, "skipped" if it was skipped, else "failed"."""

    def _announce(**context):
        run_number, file_path = run_and_file_from_context(context)
        status = _file_status(context["ti"])
        run_step.mark_file_done(calibration, run_number, file_path, status)

        lumisections = latest_event_payload(context).get("lumisections") or []
        context["outlet_events"][asset].extra = {"run": int(run_number), "file": file_path, "status": status,
                                                 "lumisections": lumisections}
        logging.info(f"[{calibration} run {run_number}] {file_path}: {status}")

    return _announce


def _file_status(ti):
    """How this DAG run's file went, from Step 3's state: asked through the Task SDK, as task code can't query
    Airflow's database. A failed Step 2 leaves Step 3 upstream_failed, and a skipped one skips it."""
    states = ti.get_task_states(dag_id=ti.dag_id, run_ids=[ti.run_id], task_ids=["step3_alca"])
    state = states.get(ti.run_id, {}).get("step3_alca")
    return {"success": "ok", "skipped": "skipped"}.get(state, "failed")


def batch_kwargs(step, calibration, run_number, job_dir, pods=False):
    """The arguments of a mapped task for one planned batch: with `pods`, its pod's command line (run_step's), else
    its PythonOperator's op_kwargs, for make_batch_callable."""
    if pods:
        return {"arguments": [step, "--calibration", calibration, "--run", str(run_number), "--batch", str(job_dir)]}
    return {"op_kwargs": {"run_number": run_number, "job_dir": str(job_dir)}}


def make_plan_harvests_callable(calibration, pods):
    """The python_callable of the harvest DAG's first task: plans and records the calibration's harvests
    (harvest_plan.plan_calibration), each batch named after this DAG run, and returns the mapped harvest's arguments,
    one batch each (batch_kwargs), [] if there's nothing to harvest. A batch that another of the DAG's runs planned,
    and is still harvesting (harvest.max_parallel_harvest_plans above 1), is left to it: Airflow says which runs are
    still going, asked through the Task SDK. This run's own, from a try of this task that failed, are this run's to
    harvest."""

    def _plan_harvests(**context):
        ti = context["ti"]
        live = {run_id for run_id in harvest_plan.pending_planners(calibration)
                if run_id != ti.run_id and _still_going(ti, run_id)}
        batches = harvest_plan.plan_calibration(calibration, planned_by=ti.run_id, live=live)
        return [batch_kwargs("harvest_batch", calibration, run, job_dir, pods) for run, job_dir in batches]

    return _plan_harvests


def _still_going(ti, run_id):
    """Whether one of the DAG's runs is still queued or running. One that Airflow can't say anything about, as a run
    deleted from its history, is over, so that its batches are planned again rather than never: if it was in fact
    still harvesting one, two harvests then share its job directory."""
    try:
        return ti.get_dagrun_state(dag_id=ti.dag_id, run_id=run_id) in LIVE_DAG_RUN_STATES
    except Exception as exc:
        logging.warning(f"The state of {ti.dag_id}'s run {run_id} can't be read ({exc}): taken as over")
        return False


def make_harvest_callable(calibration, asset):
    """The python_callable of the harvest DAG's mapped harvest, in the worker: run_step.harvest_batch for the batch
    its op_kwargs name. Its outlet, the calibration's ngt://payloads `asset`, wakes the upload DAG as soon as it's
    done, and says what it made: {run, window, job_dir, lumisections, sha256, payload}, payload None if none. Nothing
    to do (a batch given up) is a skip, without an event. In a pod, a harvest makes the same event, without the extra."""

    def _harvest(run_number, job_dir, **context):
        result = _run_step(run_step.harvest_batch, calibration, run_number, job_dir)
        window = harvest_plan.read_record(job_dir).window
        context["outlet_events"][asset].extra = {
            "run": int(run_number), "window": [window.start, window.end], "job_dir": str(job_dir),
            "lumisections": result.get("lumisections", []), "sha256": result.get("sha256"),
            "payload": result.get("payload"),
        }
        return result

    return _harvest


def make_batch_callable(step, calibration):
    """The python_callable of a mapped task `step` of the harvest or upload DAG, one of run_step.BATCH_STEPS, for the
    batch its op_kwargs name: the library's step, whose result becomes the task's return value; nothing to do becomes
    a skip."""

    def _call_batch_step(run_number, job_dir):
        return _run_step(run_step.BATCH_STEPS[step], calibration, run_number, job_dir)

    return _call_batch_step


def fail_the_dag_run():
    """The harvest and upload DAGs' report_failures, which runs only once a harvest or an upload failed (trigger rule
    one_failed): it fails, so that the DAG run does. A DAG run's state is its leaves', and close_runs, which runs
    however the rest went, would otherwise show a run whose harvest or upload failed as a success."""
    raise AirflowFailException("a harvest or an upload of this DAG run failed: see its log")


def make_plan_uploads_callable(calibration):
    """The python_callable of the upload DAG's plan_uploads: the mapped upload's op_kwargs (batch_kwargs), one for each
    payload of the calibration's open runs to upload now (harvest_plan.pending_uploads), by run and IOV, whichever
    harvest made it and whatever event woke this run: one whose upload failed in an earlier run is tried again."""

    def _plan_uploads():
        pending = harvest_plan.pending_uploads(calibration)
        return [batch_kwargs("upload_batch", calibration, run, job_dir) for run, job_dir in pending]

    return _plan_uploads

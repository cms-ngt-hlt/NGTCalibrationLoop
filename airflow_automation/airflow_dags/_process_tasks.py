"""What the process DAGs' tasks call (`ngt_dags_watch.py`), and the retry settings and constants the DAGs share: in a
module of its own, unit-testable without parsing a DAG (tests/airflow-ngt/test_dags_watch.py). What each step does is
the library's (`ngt_calibration_loop/run_step.py`, which also runs it outside Airflow): a task here only finds its DAG
run's file and turns "nothing to do" into a skip.

It defines no DAGs, so that a DAG file can import it without Airflow's DagBag collecting that file's DAGs twice.
"""

import os
from datetime import datetime, timedelta, timezone

from airflow.sdk.exceptions import AirflowSkipException

from airflow_dags.triggers import DEFAULT_RUN_END_GRACE_SECONDS
from ngt_calibration_loop import run_step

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
# ngt_dags_watch.py's prime_run queries OMS again (step2.find_new_run, per
# calibration), and by then the run watcher has marked the run as seen and won't
# announce it again -- so a prime_run lost to a passing OMS outage loses the run.
# Short first retries: the run has to still look eligible in OMS when one succeeds.
PRIME_RETRY_KWARGS = dict(
    retries=5, retry_delay=timedelta(seconds=30), retry_exponential_backoff=True, execution_timeout=timedelta(minutes=10)
)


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


def make_step_callable(step, calibration):
    """The python_callable of the process DAGs' task `step`, one of run_step.STEPS: the library's step for this DAG
    run's file. Its result, which it also leaves on disk for the next step, becomes the task's return value; nothing
    to do becomes a skip."""

    def _call_step(**context):
        run_number, file_path = run_and_file_from_context(context)
        try:
            return run_step.STEPS[step](calibration, run_number, file_path)
        except run_step.NothingToDo as exc:
            raise AirflowSkipException(str(exc)) from exc

    return _call_step

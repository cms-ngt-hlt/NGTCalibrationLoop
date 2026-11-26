"""Airflow DAG design for the NGT calibration loop: event-driven, every Asset static, no DAG on a timer alone (the
harvest and upload DAGs also wake on one, to retry what an earlier run of theirs left). The full write-up, with the
Airflow 3 Asset machinery it's built on and why per-run assets aren't an option: watch_asset_scheduling_design.md.

13 static Assets, 7 of them with an AssetWatcher, and 10 DAGs:

- Asset("ngt://runs") with AssetWatcher(RunWatcherTrigger): polls OMS for a new collisions run, the same query for
  every calibration, and yields one event per new run.

- ngt_watch_run_primer, schedule=[Asset("ngt://runs")]: latches each calibration onto the run the event names
  (step2.prime_run, which asks OMS nothing), creating DATA_BASE_PATH/<cal>/run<N>/runStart.log, unless the run had
  ended shorter than that calibration's minLsToProcess. That directory is what sets the file watchers to work: an
  AssetWatcher can't be started by an event, so they always run, idle until a run directory appears.

- Asset("ngt://files/<cal>") with AssetWatcher(LumisectionFileWatcherTrigger), x3: watches its calibration's active
  run (the newest run directory with runStart.log and no runEnd.log) through step2.check_ls_for_processing, and
  yields one event per new input file, noted first in the run's handed-out log. Once the run is over it writes
  runEnd.log, saying why, and goes idle.

- ngt_watch_process_<cal>, schedule=[Asset("ngt://files/<cal>")], x3: the event's file through step2_express >>
  step3_alca, each the library's step (_process_tasks.make_step_callable), or, with a pod template, in pods of their
  own (_step_task); then, however they went, announce: marks the file's pass over for the harvest planner, and says
  so on Asset("ngt://alcaprompt/<cal>").

- Asset("ngt://run-ends/<cal>") with AssetWatcher(RunEndWatcherTrigger), x3: one event per run whose runEnd.log has
  appeared, with what it says.

- ngt_watch_harvest_<cal>, schedule=AssetAny(Asset("ngt://alcaprompt/<cal>"), Asset("ngt://run-ends/<cal>")), and
  every RETRY_MINUTES besides, x3, as many runs at once as its step_4_config.harvest.max_parallel_harvest_plans says
  (1 by default): plan_harvests >> harvest >> close_runs. It plans the calibration's harvests from what's on disk (ngt_calibration_loop/harvest_plan.py, as its
  step_4_config.harvest says: windows of lumisections, thresholds, a hook), one plan at a time, and harvests each
  window planned, at most max_parallel_harvest_jobs at once and in pods with a pod template. Each harvest says on
  Asset("ngt://payloads/<cal>") that it's done, as soon as it is.

- ngt_watch_upload_<cal>, schedule=Asset("ngt://payloads/<cal>"), and every RETRY_MINUTES besides, x3, one
  run at a time: plan_uploads >> upload >> close_runs. It goes through every payload of the calibration still to
  upload, in ascending order of IOV (harvest_plan.plan_uploads), uploads those that aren't behind the one before
  them, one at a time, and closes the runs that are over.

The watchers run in the triggerer, and only while their DAG is unpaused.
"""

import inspect
import logging
import os
from datetime import datetime, timedelta

import yaml
from airflow import sdk
from airflow.providers.standard.operators.python import PythonOperator
from airflow.sdk import DAG, Asset, AssetAll, AssetAny, AssetOrTimeSchedule, AssetWatcher, DeltaTriggerTimetable
from airflow.sdk.definitions.timetables.assets import AssetTriggeredTimetable
from airflow.sdk.exceptions import AirflowSkipException

from airflow_dags import _process_tasks as pp
from airflow_dags import triggers
from ngt_calibration_loop import config, harvest_plan, run_step, step2

# Airflow 3.4's asset scheduling, found by what the SDK has rather than by its version (_asset_schedule): a schedule
# that also waits for a time (None before 3.4), and whether a run takes every event queued for its DAG or one.
AssetAndTimeSchedule = getattr(sdk, "AssetAndTimeSchedule", None)
BATCH_ASSET_EVENTS = "batch_asset_events" in inspect.signature(AssetTriggeredTimetable).parameters

CALIBRATIONS = triggers.CALIBRATIONS

RUN_PRIMER_DAG_ID = "ngt_watch_run_primer"
# How many files a process DAG has in flight at once. On 3.4, a bound: the events past it wait in Airflow's queue, a
# run each. On 3.3, more than a run's files ever in flight at once: there a DAG at its limit makes one run of the events
# queued up to its turn, and those that came meanwhile wake nothing (daq-dev, 2026-11-15: the last 3 of 14 files).
PROCESS_MAX_ACTIVE_RUNS = 32 if BATCH_ASSET_EVENTS else 1000

# Steps 2, 3 and 4's harvests run in the worker, as the library's step runner, unless the deployment gives a pod
# template: the YAML of a Pod, in NGT_STEP_POD_TEMPLATE (multipod-helm's values-step-pods.yaml). Then each runs in a
# pod of its own built from it (KubernetesPodOperator), as the step runner's command line: in another image, such as
# a CMSSW one, if the template says so. Read when the DAGs are parsed, so a change takes a restart.
STEP_POD_TEMPLATE = yaml.safe_load(os.environ.get("NGT_STEP_POD_TEMPLATE") or "null")


def _process_dag_id(calibration):
    return f"ngt_watch_process_{calibration.lower()}"


def _harvest_dag_id(calibration):
    return f"ngt_watch_harvest_{calibration.lower()}"


def _upload_dag_id(calibration):
    return f"ngt_watch_upload_{calibration.lower()}"


# --- the static assets + their watchers ------------------------------------------------

RUNS_ASSET = Asset(
    name=triggers.RUNS_ASSET_NAME,
    uri=triggers.RUNS_ASSET_URI,
    watchers=[
        AssetWatcher(name="ngt_run_watch", trigger=triggers.RunWatcherTrigger(poll_interval=pp.FILE_POLL_INTERVAL_SECONDS))
    ],
)

FILE_ASSETS = {
    calibration: Asset(
        name=triggers.files_asset_name(calibration),
        uri=triggers.files_asset_uri(calibration),
        watchers=[
            AssetWatcher(
                name=f"ngt_{calibration.lower()}_file_watch",
                trigger=triggers.LumisectionFileWatcherTrigger(
                    calibration,
                    poll_interval=pp.FILE_POLL_INTERVAL_SECONDS,
                    run_end_grace_seconds=pp.RUN_END_GRACE_SECONDS,
                ),
            )
        ],
    )
    for calibration in CALIBRATIONS
}

# A file's pass is over, from the process DAGs' announce: one of the harvest DAGs' two wake-ups.
ALCAPROMPT_ASSETS = {
    calibration: Asset(name=triggers.alcaprompt_asset_name(calibration), uri=triggers.alcaprompt_asset_uri(calibration))
    for calibration in CALIBRATIONS
}

# A run's end, the other, which no file may follow: a watcher of its own, as a watcher's event goes to every Asset its
# trigger is attached to.
RUN_END_ASSETS = {
    calibration: Asset(
        name=triggers.run_ends_asset_name(calibration),
        uri=triggers.run_ends_asset_uri(calibration),
        watchers=[
            AssetWatcher(
                name=f"ngt_{calibration.lower()}_run_end_watch",
                trigger=triggers.RunEndWatcherTrigger(calibration, poll_interval=pp.FILE_POLL_INTERVAL_SECONDS),
            )
        ],
    )
    for calibration in CALIBRATIONS
}

# A harvest done, from each of the harvest DAGs' harvests: the upload DAGs' wake-up.
PAYLOAD_ASSETS = {
    calibration: Asset(name=triggers.payloads_asset_name(calibration), uri=triggers.payloads_asset_uri(calibration))
    for calibration in CALIBRATIONS
}


def _asset_schedule(condition, *, batch, min_period):
    """A DAG's schedule on an Asset condition (an Asset, an AssetAny, or a list, as DAG(schedule=[...]) takes it),
    with how its runs take the events queued for it. Both settings need Airflow 3.4, and on 3.3 it's the condition
    alone:
    - batch: whether one run takes every event queued while the DAG waited, or each event gets a run. On 3.3 a DAG
      that waited makes one run of the events queued up to its turn, and those that came meanwhile wake nothing (see
      PROCESS_MAX_ACTIVE_RUNS);
    - min_period, in seconds, above 0: at most one run per period, and only once an event has come
      (AssetAndTimeSchedule, whose run takes every event queued). Its DAG needs catchup=False, else the periods missed
      in a quiet spell would run back to back after it; even so, the first two runs after one can come close
      together. On 3.3 it's ignored, with a warning."""
    if min_period > 0:
        if AssetAndTimeSchedule is not None:
            return AssetAndTimeSchedule(timetable=DeltaTriggerTimetable(timedelta(seconds=min_period)),
                                        assets=_one_condition(condition))
        logging.warning(f"min_period_seconds {min_period} needs Airflow 3.4's AssetAndTimeSchedule: ignored, a run "
                        "starts whenever an event comes")
    if BATCH_ASSET_EVENTS:
        return AssetTriggeredTimetable(assets=_one_condition(condition), batch_asset_events=batch)
    return condition


def _one_condition(condition):
    """A list of Assets as DAG(schedule=[...]) takes it, all of them, as the one condition a timetable takes."""
    return AssetAll(*condition) if isinstance(condition, (list, tuple)) else condition


# How often a harvest or upload DAG also wakes without an event, in minutes, to retry what an earlier run of it left:
# a harvest or an upload that failed, or a run whose files in flight timed out. After a run's end, no event may come
# for hours. 0: only on events. Read when the DAGs are parsed.
RETRY_MINUTES = float(os.environ.get("NGT_RETRY_MINUTES", 30))


def _retrying_schedule(condition, min_period):
    """A harvest or upload DAG's schedule: a run once an event comes, one for all those queued meanwhile (3.4), and
    every RETRY_MINUTES besides (AssetOrTimeSchedule). With a min_period, at most one run per period instead, and only
    once an event came (_asset_schedule): a rate limit and a timer are two timetables."""
    if min_period > 0 or RETRY_MINUTES <= 0:
        return _asset_schedule(condition, batch=True, min_period=min_period)
    batching = {"batch_asset_events": True} if BATCH_ASSET_EVENTS else {}
    return AssetOrTimeSchedule(timetable=DeltaTriggerTimetable(timedelta(minutes=RETRY_MINUTES)),
                               assets=_one_condition(condition), **batching)


# --- run primer DAG task -----------------------------------------------------------


def _prime_run(**context):
    run = pp.latest_event_payload(context)
    if not run:
        raise AirflowSkipException("not triggered by the run watcher's event -- no run to prime")
    run_number = int(run["run_number"])
    run_start_time = datetime.fromisoformat(run["run_start_time"])

    latched = [
        calibration
        for calibration in CALIBRATIONS
        if step2.prime_run(calibration, run_number, run_start_time, run.get("ended", False), run.get("last_ls"))
    ]
    logging.info(f"Run {run_number}: latched {', '.join(latched) or 'nothing new'} for the file watchers")


# --- DAG assembly ----------------------------------------------------------------------


def _build_run_primer_dag():
    with DAG(
        dag_id=RUN_PRIMER_DAG_ID,
        description="Woken by Asset(ngt://runs): create the per-calibration working dirs so the file watchers can start",
        schedule=_asset_schedule([RUNS_ASSET], batch=False, min_period=0),
        start_date=pp.DAG_START_DATE,
        catchup=False,
        max_active_runs=1,
        default_args=pp.DEFAULT_ARGS,
        tags=["ngt", "watch", "run-primer"],
    ) as dag:
        PythonOperator(task_id="prime_run", python_callable=_prime_run, **pp.PRIME_RETRY_KWARGS)
    return dag


def _run_and_file(dag_run, triggering_asset_events):
    """The run and file this DAG run is for, as the step pods' arguments: what the PythonOperators read themselves."""
    return pp.run_and_file_from_context({"dag_run": dag_run, "triggering_asset_events": triggering_asset_events})


def _pod_operator_class():
    # Only where pods are wanted: elsewhere the image needn't have Airflow's Kubernetes provider.
    from airflow.providers.cncf.kubernetes.operators.pod import (  # pylint: disable=import-outside-toplevel
        KubernetesPodOperator,
    )

    return KubernetesPodOperator


def _step_pod_kwargs():
    """A step pod's settings, all but its task's own: the template's container runs
    `python3 -m ngt_calibration_loop.run_step "$@"` in whatever environment it sets up, the task's arguments being the
    "$@", and its exit code 99, nothing to do, is the task's skip."""
    return dict(
        pod_template_dict=STEP_POD_TEMPLATE,
        in_cluster=True,
        skip_on_exit_code=run_step.EXIT_NOTHING_TO_DO,
        get_logs=True,
        on_finish_action="delete_succeeded_pod",  # a failed one stays, to look at
        startup_timeout_seconds=600,  # a first pull of a CMSSW image, or a node to free up
        **pp.LAUNCH_RETRY_KWARGS,
    )


def _step_task(calibration, task_id):
    if STEP_POD_TEMPLATE is None:
        return PythonOperator(
            task_id=task_id, python_callable=pp.make_step_callable(task_id, calibration), **pp.LAUNCH_RETRY_KWARGS
        )

    return _pod_operator_class()(
        task_id=task_id,
        arguments=[
            task_id,
            "--calibration",
            calibration,
            "--run",
            "{{ ngt_run_and_file(dag_run, triggering_asset_events)[0] }}",
            "--file",
            "{{ ngt_run_and_file(dag_run, triggering_asset_events)[1] }}",
        ],
        **_step_pod_kwargs(),
    )


def _harvest_task(calibration, max_parallel_harvest_jobs):
    """The harvest DAG's harvest, to be mapped over the batches plan_harvests planned: run_step's harvest_batch, in the
    worker or in a step pod, at most max_parallel_harvest_jobs at once across the DAG's runs. Batches can run side by
    side: each has a job directory of its own, named after its files. Each one done puts an event on its outlet, the
    calibration's ngt://payloads Asset, which wakes the upload DAG then and there."""
    payloads = PAYLOAD_ASSETS[calibration]
    if STEP_POD_TEMPLATE is None:
        return PythonOperator.partial(task_id="harvest", python_callable=pp.make_harvest_callable(calibration, payloads),
                                      outlets=[payloads], max_active_tis_per_dag=max_parallel_harvest_jobs,
                                      **pp.LAUNCH_RETRY_KWARGS)
    return _pod_operator_class().partial(task_id="harvest", outlets=[payloads],
                                         max_active_tis_per_dag=max_parallel_harvest_jobs, **_step_pod_kwargs())


def _harvest_policy(calibration):
    """The calibration's harvest policy (step_4_config.harvest), for what its harvest DAG takes from it when it's
    parsed: how many runs and harvests at once, and the rate limit. If it can't be read here, as where the
    dag-processor isn't told where the calibration YAMLs are, the defaults, with a warning, rather than every DAG of
    this file failing to import: plan_harvests reads it again each time, and fails there if it's wrong."""
    return _parse_time_policy(calibration, "harvest", harvest_plan.policy_from_config)


def _upload_policy(calibration):
    """The calibration's upload policy (step_4_config.upload), for its upload DAG's rate limit, as _harvest_policy."""
    return _parse_time_policy(calibration, "upload", harvest_plan.upload_policy_from_config)


def _parse_time_policy(calibration, block, policy_from_config):
    try:
        return policy_from_config(config.load_calibration_config(calibration))
    except Exception as exc:
        logging.warning(f"{calibration}'s {block} policy can't be read while the DAGs are parsed ({exc}): the defaults "
                        "instead")
        return policy_from_config({})  # a calibration that says nothing: the defaults


def _build_process_dag(calibration):
    with DAG(
        dag_id=_process_dag_id(calibration),
        description=f"Woken by Asset(ngt://files/{calibration.lower()}): run one {calibration} input file through "
        f"Step 2 and 3, then announce it on Asset(ngt://alcaprompt/{calibration.lower()}) for the harvest DAG",
        schedule=_asset_schedule([FILE_ASSETS[calibration]], batch=False, min_period=0),
        start_date=pp.DAG_START_DATE,
        catchup=False,
        # A run per file, which on 3.3 only holds while the DAG is never at its limit: see PROCESS_MAX_ACTIVE_RUNS.
        # The scheduler's parallelism and max_active_tasks bound what runs at once.
        max_active_runs=PROCESS_MAX_ACTIVE_RUNS,
        default_args=pp.DEFAULT_ARGS,
        tags=["ngt", "watch", "process", calibration],
        user_defined_macros={"ngt_run_and_file": _run_and_file},
    ) as dag:
        step2_express = _step_task(calibration, "step2_express")
        step3_alca = _step_task(calibration, "step3_alca")
        # However they went: until it's done, the harvest planner counts the file in flight, and its run as not over.
        announce = PythonOperator(
            task_id="announce",
            python_callable=pp.make_announce_callable(calibration, ALCAPROMPT_ASSETS[calibration]),
            trigger_rule="all_done",
            outlets=[ALCAPROMPT_ASSETS[calibration]],
            **pp.BOOKKEEPING_RETRY_KWARGS,
        )
        step2_express >> step3_alca >> announce
    return dag


def _build_harvest_dag(calibration):
    policy = _harvest_policy(calibration)
    cal = calibration.lower()
    with DAG(
        dag_id=_harvest_dag_id(calibration),
        description=f"Woken by Asset(ngt://alcaprompt/{cal}) or Asset(ngt://run-ends/{cal}): plan {calibration}'s "
        f"harvests from what's on disk and harvest them, each announced on Asset(ngt://payloads/{cal}) once done",
        schedule=_retrying_schedule(AssetAny(ALCAPROMPT_ASSETS[calibration], RUN_END_ASSETS[calibration]),
                                    policy.min_period_seconds),
        start_date=pp.DAG_START_DATE,
        catchup=False,
        # harvest.max_parallel_harvest_plans, 1 by default: above 1, a run plans and harvests while an earlier one still
        # harvests. Plans stay one at a time, and a batch an earlier run that's still going planned is left to it.
        max_active_runs=policy.max_parallel_harvest_plans,
        default_args=pp.DEFAULT_ARGS,
        tags=["ngt", "watch", "harvest", calibration],
    ) as dag:
        plan_harvests = PythonOperator(
            task_id="plan_harvests",
            python_callable=pp.make_plan_harvests_callable(calibration, pods=STEP_POD_TEMPLATE is not None),
            max_active_tis_per_dag=1,  # each plans from what the one before it left
            **pp.BOOKKEEPING_RETRY_KWARGS,
        )
        harvest = _harvest_task(calibration, policy.max_parallel_harvest_jobs).expand_kwargs(plan_harvests.output)
        # A run with nothing to upload, as one without a payload, closes here; one with uploads, in the upload DAG.
        close_runs = PythonOperator(
            task_id="close_runs",
            python_callable=harvest_plan.close_finished_runs,
            op_args=[calibration],
            trigger_rule="all_done",
            **pp.BOOKKEEPING_RETRY_KWARGS,
        )
        # Airflow's "watcher" pattern: a DAG run's state is its leaves', and close_runs runs however the rest went. This
        # one runs only once a harvest failed, and fails, so that the DAG run shows failed; else it's skipped.
        report_failures = PythonOperator(
            task_id="report_failures", python_callable=pp.fail_the_dag_run, trigger_rule="one_failed", retries=0
        )
        plan_harvests >> harvest >> close_runs
        harvest >> report_failures
    return dag


def _build_upload_dag(calibration):
    cal = calibration.lower()
    with DAG(
        dag_id=_upload_dag_id(calibration),
        description=f"Woken by Asset(ngt://payloads/{cal}), or now and then: upload the {calibration} payloads that "
        "aren't behind the one before them, by IOV, and close the runs that are over",
        schedule=_retrying_schedule([PAYLOAD_ASSETS[calibration]], _upload_policy(calibration).min_period_seconds),
        start_date=pp.DAG_START_DATE,
        catchup=False,
        # One at a time: each run plans from every payload waiting by then, and what came meanwhile wakes the next.
        max_active_runs=1,
        default_args=pp.DEFAULT_ARGS,
        tags=["ngt", "watch", "upload", calibration],
    ) as dag:
        plan_uploads = PythonOperator(
            task_id="plan_uploads",
            python_callable=pp.make_plan_uploads_callable(calibration),
            **pp.BOOKKEEPING_RETRY_KWARGS,
        )
        # In the worker: the fake conditions DB is the Airflow image's, and a real upload goes nowhere from a cluster.
        # One at a time, in plan_uploads' order, by IOV, each checked again just before it goes.
        upload = PythonOperator.partial(
            task_id="upload",
            python_callable=pp.make_batch_callable("upload_batch", calibration),
            max_active_tis_per_dagrun=1,
            **pp.UPLOAD_RETRY_KWARGS,
        ).expand_kwargs(plan_uploads.output)
        close_runs = PythonOperator(
            task_id="close_runs",
            python_callable=harvest_plan.close_finished_runs,
            op_args=[calibration],
            trigger_rule="all_done",
            **pp.BOOKKEEPING_RETRY_KWARGS,
        )
        report_failures = PythonOperator(
            task_id="report_failures", python_callable=pp.fail_the_dag_run, trigger_rule="one_failed", retries=0
        )
        plan_uploads >> upload >> close_runs
        upload >> report_failures
    return dag


globals()[RUN_PRIMER_DAG_ID] = _build_run_primer_dag()
for _calibration in CALIBRATIONS:
    globals()[_process_dag_id(_calibration)] = _build_process_dag(_calibration)
    globals()[_harvest_dag_id(_calibration)] = _build_harvest_dag(_calibration)
    globals()[_upload_dag_id(_calibration)] = _build_upload_dag(_calibration)

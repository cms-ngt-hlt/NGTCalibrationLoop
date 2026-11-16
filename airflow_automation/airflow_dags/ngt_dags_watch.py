"""Airflow DAG design for the NGT calibration loop: event-driven, every Asset static, no cron DAG. The full write-up,
with the Airflow 3 Asset machinery it's built on and why per-run assets aren't an option:
watch_asset_scheduling_design.md.

Four static Assets, four AssetWatchers, four DAGs:

- Asset("ngt://runs") with AssetWatcher(RunWatcherTrigger): polls OMS for a new collisions run, the same query for
  every calibration, and yields one event per new run.

- ngt_watch_run_primer, schedule=[Asset("ngt://runs")]: step2.find_new_run for each calibration, which creates
  DATA_BASE_PATH/<cal>/run<N>/runStart.log. That directory is what sets the file watchers to work: an AssetWatcher
  can't be started by an event, so they always run, idle until a run directory appears. Retried
  (_process_tasks.PRIME_RETRY_KWARGS): find_new_run raises during an OMS outage, and the run watcher won't announce
  the run again.

- Asset("ngt://files/<cal>") with AssetWatcher(LumisectionFileWatcherTrigger), x3: watches its calibration's active
  run (the newest run directory with runStart.log and no runEnd.log) through step2.check_ls_for_processing, and
  yields one event per new input file. Once the run is over it writes runEnd.log and goes idle.

- ngt_watch_process_<cal>, schedule=[Asset("ngt://files/<cal>")], x3: the event's file through step2_express >>
  step3_alca >> step4_harvest >> step4_upload, each the library's step (_process_tasks.make_step_callable), or, with a
  pod template, steps 2, 3 and the harvest in pods of their own (_step_task).

The watchers run in the triggerer, and only while their DAG is unpaused.
"""

import logging
import os

import yaml
from airflow.providers.standard.operators.python import PythonOperator
from airflow.sdk import DAG, Asset, AssetWatcher

from airflow_dags import _process_tasks as pp
from airflow_dags import triggers
from ngt_calibration_loop import run_step, step2

CALIBRATIONS = triggers.CALIBRATIONS

RUN_PRIMER_DAG_ID = "ngt_watch_run_primer"
# More than a run's files ever in flight at once (see _build_process_dag).
PROCESS_MAX_ACTIVE_RUNS = 1000

# Steps 2, 3 and 4's harvest run in the worker, as the library's step runner, unless the deployment gives a pod
# template: the YAML of a Pod, in NGT_STEP_POD_TEMPLATE (multipod-helm's values-step-pods.yaml). Then each runs in a
# pod of its own built from it (KubernetesPodOperator), as the step runner's command line: in another image, such as
# a CMSSW one, if the template says so. Read when the DAGs are parsed, so a change takes a restart.
STEP_POD_TEMPLATE = yaml.safe_load(os.environ.get("NGT_STEP_POD_TEMPLATE") or "null")


def _process_dag_id(calibration):
    return f"ngt_watch_process_{calibration.lower()}"


# --- the four static assets + their watchers -----------------------------------------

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


# --- run primer DAG task -----------------------------------------------------------


def _prime_run(**context):
    announced_run = pp.latest_event_payload(context).get("run_number")

    created = []
    for calibration in CALIBRATIONS:
        latched = step2.find_new_run(calibration)  # None if the run's directory is already there
        if latched is not None:
            created.append((calibration, latched))

    if created:
        logging.info(
            f"Primed run {announced_run}: created working dirs for "
            f"{', '.join(f'{c} run {r}' for c, r in created)} -- file watchers will pick them up"
        )
    else:
        logging.info(f"Run {announced_run} already primed for all calibrations (working dirs present) -- nothing to do")


# --- DAG assembly ----------------------------------------------------------------------


def _build_run_primer_dag():
    with DAG(
        dag_id=RUN_PRIMER_DAG_ID,
        description="Woken by Asset(ngt://runs): create the per-calibration working dirs so the file watchers can start",
        schedule=[RUNS_ASSET],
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


def _step_task(calibration, task_id, **kwargs):
    if STEP_POD_TEMPLATE is None:
        return PythonOperator(
            task_id=task_id, python_callable=pp.make_step_callable(task_id, calibration), **pp.LAUNCH_RETRY_KWARGS, **kwargs
        )

    # Only where pods are wanted: elsewhere the image needn't have Airflow's Kubernetes provider.
    from airflow.providers.cncf.kubernetes.operators.pod import (  # pylint: disable=import-outside-toplevel
        KubernetesPodOperator,
    )

    return KubernetesPodOperator(
        task_id=task_id,
        pod_template_dict=STEP_POD_TEMPLATE,
        in_cluster=True,
        # The template's container runs `python3 -m ngt_calibration_loop.run_step "$@"` in whatever environment it
        # sets up; these are the "$@".
        arguments=[
            task_id,
            "--calibration",
            calibration,
            "--run",
            "{{ ngt_run_and_file(dag_run, triggering_asset_events)[0] }}",
            "--file",
            "{{ ngt_run_and_file(dag_run, triggering_asset_events)[1] }}",
        ],
        skip_on_exit_code=run_step.EXIT_NOTHING_TO_DO,
        get_logs=True,
        on_finish_action="delete_succeeded_pod",  # a failed one stays, to look at
        startup_timeout_seconds=600,  # a first pull of a CMSSW image, or a node to free up
        **pp.LAUNCH_RETRY_KWARGS,
        **kwargs,
    )


def _build_process_dag(calibration):
    with DAG(
        dag_id=_process_dag_id(calibration),
        description=f"Woken by Asset(ngt://files/{calibration.lower()}): run one {calibration} input file "
        "through Step 2, 3 and 4 (Step 4 over every file accumulated for the run so far)",
        schedule=[FILE_ASSETS[calibration]],
        start_date=pp.DAG_START_DATE,
        catchup=False,
        # Never at its limit: there, a DAG woken by an Asset waits, and Airflow then makes one run for the events up to
        # its queue entry and drops those that came meanwhile (3.3.1; daq-dev, 2026-11-15: the last 3 of 14 files).
        # The scheduler's parallelism and max_active_tasks bound what runs at once.
        max_active_runs=PROCESS_MAX_ACTIVE_RUNS,
        default_args=pp.DEFAULT_ARGS,
        tags=["ngt", "watch", "process", calibration],
        user_defined_macros={"ngt_run_and_file": _run_and_file},
    ) as dag:
        step2_express = _step_task(calibration, "step2_express")
        step3_alca = _step_task(calibration, "step3_alca")
        # One harvest at a time per calibration: two that see the same Step 3 outputs share a job directory (step4.py
        # names it after them), and at once they'd write the same payload file. One file per lumisection ends several
        # Step 3s within seconds of each other (daq-dev, 2026-11-15).
        step4_harvest = _step_task(calibration, "step4_harvest", max_active_tis_per_dag=1)
        # The fake conditions DB is the Airflow image's, and a real upload goes nowhere from a cluster: in the worker.
        step4_upload = PythonOperator(
            task_id="step4_upload",
            python_callable=pp.make_step_callable("step4_upload", calibration),
            **pp.UPLOAD_RETRY_KWARGS,
        )
        step2_express >> step3_alca >> step4_harvest >> step4_upload
    return dag


globals()[RUN_PRIMER_DAG_ID] = _build_run_primer_dag()
for _calibration in CALIBRATIONS:
    globals()[_process_dag_id(_calibration)] = _build_process_dag(_calibration)

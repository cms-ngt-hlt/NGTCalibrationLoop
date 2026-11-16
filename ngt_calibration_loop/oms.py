"""OMS REST API queries used to latch onto and monitor LHC runs.

Ported from NGTLoopStep2.py's NewRunAvailable/DAQIsRunning/LastLSRunNumber
methods as stateless functions, the last two as one query (run_status). Uses
the same `omsapi` import as before, so tests still substitute tests/stubs/omsapi
and production still uses the real oms-api-client copied in next to these
scripts (see README.md).

`omsapi` and `requests` are imported where OMS is queried, not when this module
is: step2 imports it, and a step that never asks OMS anything (Step 2's job, run
in a pod of a CMSSW image, say) shouldn't need an OMS client installed.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

OMS_BASE_URL = "https://cmsoms.cms/agg/api"


def _client():
    from omsapi import OMSAPI  # pylint: disable=import-outside-toplevel

    return OMSAPI(OMS_BASE_URL, "v1", cert_verify=False)


@dataclass
class LatchedRun:
    run_number: int
    run_start_time: datetime
    ended: bool
    last_ls: Optional[int]  # None early in a run


@dataclass(frozen=True)
class RunStatus:
    running: bool
    last_ls: int
    end_time: Optional[datetime]


# What run_status says when OMS can't be asked, or doesn't know the run: what the original loop assumed.
UNKNOWN_RUN = RunStatus(running=False, last_ls=0, end_time=None)


def run_status(run_number):
    """What OMS says about one run, in one query: whether it's still running, its last lumisection, and when it
    ended. UNKNOWN_RUN, ended at LS 0, if OMS can't be asked or doesn't know the run."""
    omsapi = _client()
    q = omsapi.query("runs")
    q.filter("run_number", run_number)
    try:
        response = q.data().json()
    except Exception as e:
        logging.warning(f"OMS query for run {run_number} failed: {e}. Assuming it ended, at LS 0.")
        return UNKNOWN_RUN
    if not response.get("data"):
        logging.warning(f"OMS has no run {run_number}. Assuming it ended, at LS 0.")
        return UNKNOWN_RUN

    attributes = response["data"][0]["attributes"]
    end_time = attributes.get("end_time")
    status = RunStatus(
        running=end_time is None,
        last_ls=int(attributes.get("last_lumisection_number") or 0),
        end_time=datetime.fromisoformat(end_time.replace("Z", "+00:00")) if end_time else None,
    )
    logging.info(f"Run {run_number} in OMS: {status}")
    return status


def run_end_time(run_number):
    """Query OMS for a run's end_time, parsed to a datetime -- or None if the
    run is still running, can't be found, or OMS is unreachable. The Airflow
    file watcher's run-end grace period starts from it."""
    omsapi = _client()
    q = omsapi.query("runs")
    q.filter("run_number", run_number)
    try:
        response = q.data().json()
    except Exception as e:
        logging.warning(f"OMS query for run {run_number}'s end_time failed: {e}.")
        return None
    if not response.get("data"):
        return None
    end_time_raw = response["data"][0]["attributes"].get("end_time")
    if not end_time_raw:
        return None
    return datetime.fromisoformat(end_time_raw.replace("Z", "+00:00"))


def find_new_run(  # pylint: disable=too-many-arguments
    calib_config, data_base_path, calibration_name, max_latch_time_hours, min_ls_to_process, *, skip=()
):
    """Search OMS for a new PROTONS/collisions run to latch onto.

    Iterates over the 50 most recent runs matching the configured fill type and
    L1/HLT mode, selecting the earliest eligible run that is either currently
    active or recently ended with enough lumisections and no existing working
    directory. Returns a LatchedRun, or None if nothing eligible was found.
    The run numbers in `skip` are passed over as if latched: the Airflow run
    watcher's, which announces runs this calibration may not latch.
    """
    import requests  # pylint: disable=import-outside-toplevel

    logging.info("Looking for the most recent PROTONS run...")
    omsapi = _client()
    q = omsapi.query("runs")

    oms_args = calib_config["step_2_config"]
    fill_type = oms_args["filltype"]
    l1_hlt_mode = oms_args["l1hltmode"]

    q.filter("fill_type_runtime", fill_type)
    q.filter("l1_hlt_mode", l1_hlt_mode)
    q.filter("stable_beam", True)

    q.sort("run_number", asc=False).paginate(page=1, per_page=50)
    query_response = q.data()

    try:
        query_response.raise_for_status()
        response = query_response.json()
    except requests.exceptions.JSONDecodeError as e:
        logging.error(f"Failed to fetch JSON from OMS API: {e}")
        logging.error(f"Status Code: {query_response.status_code}")
        logging.error(f"Query response text: {query_response.text}")
        return None

    if "data" not in response or not response["data"]:
        logging.info("No PROTONS *collisions* runs found in OMS. Waiting.")
        return None

    now_utc = datetime.now(timezone.utc)
    found = None
    for candidate_run in reversed(response["data"]):
        run_info = candidate_run["attributes"]
        run_number = run_info.get("run_number")
        is_running = run_info.get("end_time") is None
        last_ls = run_info.get("last_lumisection_number")
        run_start_time = datetime.fromisoformat(run_info.get("start_time").replace("Z", "+00:00"))
        delta = now_utc - run_start_time
        is_recent_run = int(delta.total_seconds()) < int(max_latch_time_hours * 60 * 60)
        run_dir = Path(data_base_path) / calibration_name / f"run{run_number}"
        run_dir_missing = run_number not in skip and not run_dir.exists()

        if is_running and is_recent_run and run_dir_missing:
            logging.info(f"Found running run {run_number}, and no runDir for it {run_dir}")
            found = LatchedRun(run_number, run_start_time, ended=False, last_ls=last_ls)
            break

        if last_ls is None:
            continue

        run_ready = not is_running and last_ls >= min_ls_to_process
        run_to_be_processed = is_recent_run and run_dir_missing
        if run_ready and run_to_be_processed:
            logging.info(f"Found ended run {run_number}, and no runDir for it {run_dir}")
            found = LatchedRun(run_number, run_start_time, ended=True, last_ls=last_ls)
            break

    if found is None:
        logging.info("No new run available: no running recent run with missing runDir found.")
        return None

    logging.info(f"LATCHED run: {found.run_number}, last LS: {found.last_ls}")
    return found

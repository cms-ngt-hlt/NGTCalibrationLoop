"""Step 4 (ALCARECO -> Conditions) processing logic, ported from
NGTLoopStep4.py's FSM.

Two changes beyond the general stateless/idempotent-naming pattern shared
with step3.py:

- The harvesting cmsRun job and the uploadConditions.py call used to be one
  bash script launched by one Popen. They're now two separate functions
  (run_harvesting_job / upload_conditions), so that each can be a task with a
  retry policy of its own -- a transient condDB upload failure retries without
  re-running ALCAHARVEST.
- "Already processed" here does NOT gate what gets harvested (Step 4
  deliberately re-harvests *everything* available, every cycle -- more
  statistics improve the payload even for already-uploaded conditions, see
  NGTLoopStep4.py's CheckFilesForProcessing). It only gates whether there's
  anything *new* worth triggering another harvest cycle over (`waiting`
  below), so the processed-log is overwritten with the full current set each
  cycle rather than appended to.

The FSM's run-directory scan (`find_new_run`) is only needed by the original FSM
and lives in original_fsm_only/step4.py.
"""

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import config, harvest_plan, lineage, shell

MINIMUM_FILES_PER_BATCH = 1
# Overridable per calibration (step_4_config.timeoutSeconds) -- see
# step2.py's DEFAULT_MAX_LATCH_TIME_HOURS for why a live-test setup needs that.
DEFAULT_TIMEOUT_SECONDS = 8 * 60 * 60

PROCESSED_LOG_NAME = "allStep3FilesProcessed.log"
RUN_END_LOG_NAME = "runEnd.log"
RUN_START_LOG_NAME = "runStart.log"
# HARVESTING.sh's exit code when cmsRun succeeded but the harvester wrote an empty payload: it had too few entries
# for its thresholds (ECAL's pedestals from one file of run 403634: 16.5% of EB's channels, below its 30%).
NO_PAYLOAD_EXIT_CODE = 3
# ngtParameters.jsn's UPLOAD_COMMAND, by default whichever uploadConditions.py PATH finds. A test setup gives its
# stand-in's absolute path: where CMSSW is real, a cmsenv puts the release's own first on PATH.
DEFAULT_UPLOAD_COMMAND = "uploadConditions.py"
# prepare_harvesting_job's since when it's given none: the run's, see there.
_RUN_SINCE = object()


class NoPayload(Exception):
    """The harvest ran, but its harvester found too little to write a payload. Not a failure: the next harvest of the
    run, over more data, may write one."""


@dataclass
class RunContext:
    calibration_name: str
    run_number: str
    start_time: datetime
    working_dir: Path
    calib_config: dict
    ngt_params: dict
    cmssw_path: str
    cond_auth_path: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


@dataclass
class CycleDecision:
    action: str  # "batch" | "final" | "wait"
    files_to_process: set


@dataclass
class JobSpec:
    job_dir: Path
    script_name: str
    final_db_name: str
    metadata_filename: str
    input_files: set
    lumisections: Optional[frozenset] = None  # what input_files hold, from their lineage; None if unknown
    upload_command: str = DEFAULT_UPLOAD_COMMAND


def _path_where_files_appear(ngt_params, calibration_name):
    data_base_path = ngt_params.get("DATA_BASE_PATH", "/data/ngt")
    return os.path.join(data_base_path, calibration_name) + "/"


def build_run_context(calibration_name, run_number):
    ngt_params = config.load_ngt_parameters()
    calib_config = config.load_calibration_config(calibration_name)
    working_dir = Path(_path_where_files_appear(ngt_params, calibration_name)) / f"run{run_number}"

    start_log = working_dir / RUN_START_LOG_NAME
    if start_log.exists():
        start_time = datetime.fromisoformat(start_log.read_text(encoding="utf-8").strip())
    else:
        logging.info("We didn't find a runStart.log file... setting run start to NOW")
        start_time = datetime.now(timezone.utc)
        start_log.write_text(start_time.isoformat(), encoding="utf-8")

    cmssw_path = config.release_area(ngt_params) or calib_config["step_4_config"]["cmssw_base_path"]
    cond_auth_path = os.path.expanduser(ngt_params.get("COND_AUTH_PATH", "/nfshome0/sakura"))
    os.environ["COND_AUTH_PATH"] = cond_auth_path

    return RunContext(
        calibration_name=calibration_name,
        run_number=run_number,
        start_time=start_time,
        working_dir=working_dir,
        calib_config=calib_config,
        ngt_params=ngt_params,
        cmssw_path=cmssw_path,
        cond_auth_path=cond_auth_path,
        timeout_seconds=calib_config["step_4_config"].get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS),
    )


def _run_is_not_complete(working_dir):
    return not (Path(working_dir) / RUN_END_LOG_NAME).exists()


def _still_have_time(start_time, timeout_seconds):
    diff = datetime.now(timezone.utc) - start_time
    return diff.total_seconds() <= timeout_seconds


def load_already_processed(working_dir):
    log_path = Path(working_dir) / PROCESSED_LOG_NAME
    if not log_path.exists():
        return set()
    return {line.strip() for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()}


def _available_files(ctx: RunContext):
    """The run's Step 3 outputs, by their witness files: harvest_plan's scan, which its planner shares."""
    return harvest_plan.step3_outputs(ctx.working_dir, ctx.calib_config)


def check_files_for_processing(ctx: RunContext):
    """Mirrors CheckFilesForProcessing's "reprocess everything" quirk: whether
    there's something new (`waiting`) is judged against the incremental
    delta, but the batch that actually gets (re-)harvested is always the full
    available set, and `enough files` is judged against that full set too."""
    already_processed = {Path(p) for p in load_already_processed(ctx.working_dir)}
    available = _available_files(ctx)
    new_files = available - already_processed
    waiting = len(new_files) > 0

    files_to_process = available
    enough_files = len(files_to_process) >= MINIMUM_FILES_PER_BATCH

    if waiting and files_to_process and enough_files:
        return CycleDecision(action="batch", files_to_process=files_to_process)

    if _run_is_not_complete(ctx.working_dir) and _still_have_time(ctx.start_time, ctx.timeout_seconds):
        return CycleDecision(action="wait", files_to_process=files_to_process)

    return CycleDecision(action="final", files_to_process=files_to_process)


def harvest_job_dir(ctx: RunContext, files_to_process):
    """Where the harvest of these files goes, without writing anything: (job directory, the files that still exist,
    their LS from lineage, or None if one has none), the directory named after those files. None if none exists."""
    input_files = {f for f in files_to_process if Path(f).exists()}
    if not input_files:
        return None
    lumisections = lineage.lumisections_of(input_files)
    job_dir = Path(ctx.working_dir) / lineage.job_dir_name("harvestJob", ctx.run_number, input_files, lumisections)
    return job_dir, input_files, lumisections


def prepare_harvesting_job(ctx: RunContext, files_to_process, since=_RUN_SINCE) -> Optional[JobSpec]:
    """Validate pending files still exist and, if any survive, write the
    upload metadata JSON and the HARVESTING.sh cmsDriver script (cmsRun
    ALCAHARVEST only -- the upload is a separate step, see upload_conditions).
    Returns None if nothing to process.

    `since` is what the metadata says, None (no since) included. By default it's the run's, as the original loops
    have it: harvest_plan.since_for under the default upload policy, the run number, or None for BeamSpot. A planned
    batch's comes from its calibration's upload policy (run_step.harvest_batch)."""
    found = harvest_job_dir(ctx, files_to_process)
    if found is None:
        return None
    job_dir, input_files, lumisections = found
    job_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(job_dir, 0o777)

    conf_step4 = ctx.calib_config["step_4_config"]
    conf_driver = conf_step4["cms_driver"]
    conf_upload = conf_step4["upload_metadata"]

    if since is _RUN_SINCE:
        since = harvest_plan.since_for(ctx.calibration_name, ctx.run_number, harvest_plan.UploadPolicy())

    metadata = {
        "destinationDatabase": conf_upload["destinationDatabase"],
        "destinationTags": conf_upload["destinationTags"],
        "inputTag": conf_upload["inputTag"],
        "since": since,
        "userText": conf_upload["userText"],
    }
    metadata_filename = conf_step4["metadata_filename"]
    (job_dir / metadata_filename).write_text(json.dumps(metadata, indent=4), encoding="utf-8")

    python_filename = f"run{ctx.run_number}{conf_driver['python_filename_affix']}.py"
    filein_paths = ",".join("file:" + str(p) for p in input_files)
    python_config_mods = "\n".join(conf_driver["python_config_mods"])
    final_db_name = conf_step4["final_db_name"]

    ngt_params = ctx.ngt_params
    harvesting_script = job_dir / "HARVESTING.sh"
    with harvesting_script.open("w", encoding="utf-8") as f:
        f.write(
            f"""#!/bin/bash -ex

export SCRAM_ARCH={ngt_params["SCRAM_ARCH"]}
cd {ctx.cmssw_path}/{ngt_params["CMSSW_VERSION"]}/src || exit 1
cmsenv
cd -

cmsDriver.py expressStep4 --conditions {ngt_params["GLOBAL_TAG"]} \\
-s {conf_driver["step"]} --scenario {conf_driver["scenario"]} --data \\
--filein {filein_paths} -n -1 --no_exec --python_filename {python_filename}

cat <<@EOF>> {python_filename}
{python_config_mods}
@EOF

if ! cmsRun {python_filename}; then
  echo "cmsRun failed"
  exit 1
fi
if [ ! -f promptCalibConditions.db ]; then
  echo "cmsRun wrote no promptCalibConditions.db"
  exit 1
fi
# A harvester with too few entries for its thresholds leaves an empty payload: nothing to upload, and no failure.
if [ ! -s promptCalibConditions.db ]; then
  echo "No payload: promptCalibConditions.db is empty"
  exit {NO_PAYLOAD_EXIT_CODE}
fi
mv promptCalibConditions.db {final_db_name}
if [ -f "{metadata_filename}" ]; then echo "Metadata file exists!"; else echo "Metadata file missing"; fi
"""
        )

    return JobSpec(
        job_dir=job_dir,
        script_name="HARVESTING.sh",
        final_db_name=final_db_name,
        metadata_filename=metadata_filename,
        input_files=input_files,
        lumisections=None if lumisections is None else frozenset(lumisections),
        upload_command=ngt_params.get("UPLOAD_COMMAND", DEFAULT_UPLOAD_COMMAND),
    )


def run_harvesting_job(job_spec: JobSpec):
    """Run HARVESTING.sh (ALCAHARVEST only) to completion, then record the
    payload's lineage, if its inputs' was known. Raises NoPayload if the
    harvester wrote an empty payload, and shell.JobScriptFailedError on any other
    failure, so the Airflow task retries."""
    try:
        result = shell.run_job_script(
            job_spec.script_name, job_spec.job_dir, stdout_log="stdout.log", stderr_log="stderr.log"
        )
    except shell.JobScriptFailedError as exc:
        if exc.returncode == NO_PAYLOAD_EXIT_CODE:
            raise NoPayload(
                f"the harvester in {job_spec.job_dir} wrote an empty payload: too few entries for its thresholds"
            ) from exc
        raise
    if job_spec.lumisections is not None:
        lineage.write(Path(job_spec.job_dir) / job_spec.final_db_name, job_spec.lumisections, job_spec.input_files)
    return result


def upload_conditions(job_spec: JobSpec):
    """Upload the harvested conditions DB, as its own step with its own retry
    policy -- decoupled from run_harvesting_job so a transient condDB failure
    doesn't force re-running ALCAHARVEST."""
    upload_script = job_spec.job_dir / "UPLOAD.sh"
    upload_script.write_text(
        f"""#!/bin/bash -ex

{job_spec.upload_command} {job_spec.final_db_name}
""",
        encoding="utf-8",
    )
    return shell.run_job_script(
        "UPLOAD.sh", job_spec.job_dir, stdout_log="upload_stdout.log", stderr_log="upload_stderr.log"
    )


def upload_harvested(ctx: RunContext, job_dir):
    """Upload the payload an earlier harvest left in job_dir, without preparing that harvest again: its HARVESTING.sh
    and metadata stay as it wrote them. upload_conditions needs only the payload's name and the command."""
    conf_step4 = ctx.calib_config["step_4_config"]
    job_spec = JobSpec(
        job_dir=Path(job_dir),
        script_name="HARVESTING.sh",
        final_db_name=conf_step4["final_db_name"],
        metadata_filename=conf_step4["metadata_filename"],
        input_files=set(),  # what the harvest's were doesn't matter to its upload
        upload_command=ctx.ngt_params.get("UPLOAD_COMMAND", DEFAULT_UPLOAD_COMMAND),
    )
    return upload_conditions(job_spec)


def finalize_cycle(ctx: RunContext, job_spec: Optional[JobSpec], decision: CycleDecision):
    """Overwrite (not append -- see module docstring) the processed-log with
    the full set harvested this cycle."""
    if job_spec is not None:
        log_path = Path(ctx.working_dir) / PROCESSED_LOG_NAME
        log_path.write_text(
            "\n".join(str(p) for p in sorted(job_spec.input_files, key=str)) + "\n",
            encoding="utf-8",
        )

    return decision.action == "final"

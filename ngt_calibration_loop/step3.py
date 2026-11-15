"""Step 3 (RECO -> ALCARECO) processing logic, ported from NGTLoopStep3.py's FSM.

Stateless, same rationale as step2.py. One additional change beyond the
incremental-processed-log pattern: ALCA job directories are named from a hash
of their input file set instead of a monotonically incrementing in-memory
counter (`self.alcaJobNumber`), because Airflow retries a failed task by
re-executing the same callable -- a counter would mint a new (duplicate) job
directory on every retry, where a content hash reproduces the same one.

What only the original FSM needed -- scanning for un-latched run directories and
the witness-file-driven batch/wait/final decision -- lives in
original_fsm_only/step3.py; the DAGs hand each process task its run and files.
"""

import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import config, lineage, shell

# same as NGTLoopStep3.py's (8 hours, like Step 4's);
# overridable per calibration (step_3_config.timeoutSeconds) -- see step2.py's
# DEFAULT_MAX_LATCH_TIME_HOURS for why a live-test setup needs that.
DEFAULT_TIMEOUT_SECONDS = 8 * 60 * 60

PROCESSED_LOG_NAME = "allStep2FilesProcessed.log"
RUN_END_LOG_NAME = "runEnd.log"
RUN_START_LOG_NAME = "runStart.log"


@dataclass
class RunContext:
    calibration_name: str
    run_number: str
    start_time: datetime
    working_dir: Path
    calib_config: dict
    ngt_params: dict
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS


@dataclass
class CycleDecision:
    action: str  # "batch" | "final" | "wait"
    files_to_process: set


@dataclass
class JobSpec:
    job_dir: Path
    script_name: str
    witness_file: str
    input_files: set
    output_file: Optional[str] = None  # the ALCARECO file Step 4 harvests, in job_dir
    lumisections: Optional[frozenset] = None  # what input_files hold, from their lineage; None if unknown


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
        # Weird, how come we don't have a runStart.log? Fall back to now, and
        # persist it so later cycles (fresh DAG runs) see a stable value
        # instead of drifting "now" forward every cycle.
        logging.info("We didn't find a runStart.log file... setting run start to NOW")
        start_time = datetime.now(timezone.utc)
        start_log.write_text(start_time.isoformat(), encoding="utf-8")

    return RunContext(
        calibration_name=calibration_name,
        run_number=run_number,
        start_time=start_time,
        working_dir=working_dir,
        calib_config=calib_config,
        ngt_params=ngt_params,
        timeout_seconds=calib_config["step_3_config"].get("timeoutSeconds", DEFAULT_TIMEOUT_SECONDS),
    )


def _job_dir_name(input_files):
    key = "|".join(sorted(str(p) for p in input_files))
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return f"alcaPromptJob_{digest}"


def prepare_alca_prompt_job(ctx: RunContext, files_to_process) -> Optional[JobSpec]:
    """Validate pending files still exist (a witness file can appear before its
    root file is fully flushed) and, if any survive, write the ALCAOUTPUT.sh
    cmsDriver script, which on success deletes its inputs and runs the
    calibration's cleanup_command. Returns None if nothing to process."""
    input_files = {f for f in files_to_process if Path(f).exists()}
    if not input_files:
        return None

    job_dir = Path(ctx.working_dir) / _job_dir_name(input_files)
    job_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(job_dir, 0o777)

    conf = ctx.calib_config["step_3_config"]["cms_driver"]
    python_filename = f"run{ctx.run_number}{conf['python_filename_affix']}.py"
    witness_file = conf["step_3_witness_suffix"]
    log_filename = python_filename.replace(".py", ".log")
    # The process Step 2's job ran as, unless the calibration says otherwise: where its output's trigger results are.
    trigger_results_process = conf.get("triggerResultsProcess", ctx.calib_config["step_2_config"]["process"])

    filein_paths = ",".join("file:" + str(p) for p in input_files)

    python_config_mods = ""
    if conf.get("python_config_mods"):
        mods = "\n".join(conf["python_config_mods"])
        python_config_mods = f"cat <<@EOF>> {python_filename}\n{mods}\n@EOF\n"

    rm_express_files = "\n".join(f"  rm {p}\n  rm -f {lineage.path_of(p)}" for p in input_files)
    # Read now: the job deletes its inputs, their lineage with them.
    lumisections = lineage.lumisections_of(input_files)
    # What the job leaves that nothing reads, such as EcalPedestals' 600 MB EcalTestPulsesRaw.root. A failure there
    # only goes in the log: by then the job's inputs are gone, so failing it would leave nothing to retry with.
    cleanup = conf.get("cleanup_command", "").strip()
    if cleanup:
        cleanup = f"  {{\n{cleanup}\n  }} || echo 'cleanup_command failed' >> {log_filename}"

    ngt_params = ctx.ngt_params
    area = config.release_area(ngt_params) or ctx.working_dir  # without one, the area Step 2 made in the run's directory
    alca_job_file = job_dir / "ALCAOUTPUT.sh"
    with alca_job_file.open("w", encoding="utf-8") as f:
        f.write(
            f"""#!/bin/bash -ex

export SCRAM_ARCH={ngt_params["SCRAM_ARCH"]}
cd {area}/{ngt_params["CMSSW_VERSION"]}/src || exit 1
cmsenv
cd -

cmsDriver.py expressStep3 --conditions {ngt_params["GLOBAL_TAG"]} \\
-s {conf["step"]} --datatier ALCARECO --eventcontent ALCARECO \\
--triggerResultsProcess {trigger_results_process} --nThreads 8 --nStreams 8 -n -1 \\
--filein {filein_paths} --no_exec --python_filename {python_filename}

{python_config_mods}
if cmsRun {python_filename} > {log_filename} 2>&1; then
  touch {witness_file}
  # Step 3 succeeded, now deleting Step 2 input files
{rm_express_files}
{cleanup}
else
  echo 'cmsRun failed' >> {log_filename}
  exit 1
fi
"""
        )

    return JobSpec(
        job_dir=job_dir,
        script_name="ALCAOUTPUT.sh",
        witness_file=witness_file,
        input_files=input_files,
        output_file=ctx.calib_config.get("step_4_config", {}).get("step_3_root_filename"),
        lumisections=None if lumisections is None else frozenset(lumisections),
    )


def run_alca_prompt_job(job_spec: JobSpec):
    """Run the prepared ALCAOUTPUT.sh script to completion (blocking), then record
    its output's lineage, if its inputs' was known. Raises
    shell.JobScriptFailedError on failure so the Airflow task retries."""
    result = shell.run_job_script(
        job_spec.script_name, job_spec.job_dir, stdout_log="stdout.log", stderr_log="stderr.log"
    )
    if job_spec.lumisections is not None and job_spec.output_file:
        lineage.write(Path(job_spec.job_dir) / job_spec.output_file, job_spec.lumisections, job_spec.input_files)
    return result


def finalize_cycle(ctx: RunContext, job_spec: Optional[JobSpec], decision: CycleDecision):
    """Durably record a successfully-launched batch. The same log this appends
    to (allStep2FilesProcessed.log) is also the "processed so far" summary the
    original FSM only wrote once, at final cleanup -- here it's simply
    complete-by-construction once the final cycle appends its own batch."""
    if job_spec is not None:
        log_path = Path(ctx.working_dir) / PROCESSED_LOG_NAME
        with open(log_path, "a", encoding="utf-8") as f:
            for file_path in sorted(job_spec.input_files, key=str):
                f.write(str(file_path) + "\n")

    return decision.action == "final"

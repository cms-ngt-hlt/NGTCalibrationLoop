"""Step 2 (RAW -> RECO) processing logic, ported from NGTLoopStep2.py's FSM.

Every function here is stateless: instead of an FSM instance accumulating
`self.setOfLSProcessed` etc. across an in-process while-loop, "already
processed" state is durable on disk (allLSProcessed.log, appended after each
successful launch) and re-read at the top of every cycle. This is what makes
it safe for each cycle to be a fresh Airflow DAG run.

Two hardcoded thresholds are carried over unchanged from the original FSM
(they were never wired to calibration YAML config there either):
`MINIMUM_LS_PER_BATCH` (a batch is "ready" once >=1 new LS file is seen) and
`MAXIMUM_LS_PER_JOB` (only 1 LS file is included per express job, even if
more are waiting -- see NGTLoopStep2.py's PrepareExpressJobs comment "new
logic to avoid gigantic cmsRun jobs").
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import config, eos, lineage, oms, shell

MINIMUM_LS_PER_BATCH = 1
MAXIMUM_LS_PER_JOB = 1
# What Step 2's cmsRun runs with unless the calibration says (step_2_config.nThreads and nStreams).
DEFAULT_N_THREADS = 8
DEFAULT_N_STREAMS = 8

# How long to keep latching onto and waiting on a run before giving up on it, whatever its file counts
# (_still_have_time). Overridable per calibration (step_2_config.maxLatchTimeHours): scenario-player/seed.py's setup
# shortens it, so that a run that never gets a calibration's files reaches "final" in minutes.
DEFAULT_MAX_LATCH_TIME_HOURS = 8.0

PROCESSED_LOG_NAME = "allLSProcessed.log"
EXPECTED_OUTPUTS_LOG_NAME = "expectedOutputs.log"
RUN_END_LOG_NAME = "runEnd.log"
RUN_START_LOG_NAME = "runStart.log"


@dataclass
class RunContext:
    calibration_name: str
    run_number: int
    run_start_time: datetime
    path_where_files_appear: str
    working_dir: Path
    calib_config: dict
    ngt_params: dict
    max_latch_time_hours: float = DEFAULT_MAX_LATCH_TIME_HOURS
    min_ls_to_process: int = 1


@dataclass
class CycleDecision:
    action: str  # "batch" | "final" | "wait"
    ls_to_process: set
    still_have_time: bool
    run_end_time: Optional[datetime] = None  # OMS's, if the decision asked it: every "wait" has
    last_ls: Optional[int] = None  # OMS's last lumisection, the same way


@dataclass
class JobSpec:
    working_dir: Path
    script_name: str
    output_file: str
    witness_file: str
    ls_batch: set
    lumisections: frozenset = frozenset()  # what edmFileUtil reported for ls_batch: the output's lineage


def find_new_run(calibration_name):
    """Look for a new run to latch onto via OMS, and if found, latch it (prime_run). Returns the run_number, or None."""
    ngt_params = config.load_ngt_parameters()
    calib_config = config.load_calibration_config(calibration_name)
    data_base_path = ngt_params.get("DATA_BASE_PATH", "/data/ngt")
    min_ls_to_process = calib_config["step_2_config"]["minLsToProcess"]
    max_latch_time_hours = calib_config["step_2_config"].get("maxLatchTimeHours", DEFAULT_MAX_LATCH_TIME_HOURS)

    latched = oms.find_new_run(
        calib_config, data_base_path, calibration_name,
        max_latch_time_hours=max_latch_time_hours, min_ls_to_process=min_ls_to_process,
    )
    if latched is None or not prime_run(calibration_name, latched.run_number, latched.run_start_time):
        return None
    return latched.run_number


def prime_run(calibration_name, run_number, run_start_time, ended=False, last_ls=None):
    """Latch a run found in OMS, here or elsewhere (the Airflow run watcher): create its working directory and
    runStart.log. False, latching nothing, if it's latched already, or had ended with fewer lumisections than this
    calibration's minLsToProcess (oms.find_new_run's rule for an ended run). Asks OMS nothing."""
    ngt_params = config.load_ngt_parameters()
    min_ls_to_process = config.load_calibration_config(calibration_name)["step_2_config"]["minLsToProcess"]
    if ended and (last_ls or 0) < min_ls_to_process:
        logging.info(
            f"Not latching run {run_number}: it ended with {last_ls} LS, "
            f"fewer than {calibration_name}'s minLsToProcess ({min_ls_to_process})"
        )
        return False

    working_dir = Path(ngt_params.get("DATA_BASE_PATH", "/data/ngt")) / calibration_name / f"run{run_number}"
    if (working_dir / RUN_START_LOG_NAME).exists():
        return False
    working_dir.mkdir(parents=True, exist_ok=True)
    (working_dir / RUN_START_LOG_NAME).write_text(run_start_time.isoformat(), encoding="utf-8")
    logging.info(f"Started processing run {run_number}!")
    return True


def build_run_context(calibration_name, run_number):
    """Reconstruct everything a processing cycle needs from disk/config -- the
    equivalent of the FSM's accumulated instance state, rebuilt fresh each
    cycle since there's no long-lived process to carry it in memory."""
    ngt_params = config.load_ngt_parameters()
    calib_config = config.load_calibration_config(calibration_name)
    data_base_path = ngt_params.get("DATA_BASE_PATH", "/data/ngt")
    working_dir = Path(data_base_path) / calibration_name / f"run{run_number}"

    run_start_line = (working_dir / RUN_START_LOG_NAME).read_text(encoding="utf-8")
    run_start_time = datetime.fromisoformat(run_start_line)

    run_str = str(run_number)
    current_run_str = f"{run_str[:3]}/{run_str[3:]}" if len(run_str) == 6 else run_str
    file_in_path = calib_config.get("file_in_path")
    path_where_files_appear = file_in_path + current_run_str + "/00000"

    return RunContext(
        calibration_name=calibration_name,
        run_number=run_number,
        run_start_time=run_start_time,
        path_where_files_appear=path_where_files_appear,
        working_dir=working_dir,
        calib_config=calib_config,
        ngt_params=ngt_params,
        max_latch_time_hours=calib_config["step_2_config"].get(
            "maxLatchTimeHours", DEFAULT_MAX_LATCH_TIME_HOURS
        ),
        min_ls_to_process=calib_config["step_2_config"]["minLsToProcess"],
    )


def _still_have_time(run_start_time, max_latch_time_hours):
    delta = datetime.now(timezone.utc) - run_start_time
    return delta.total_seconds() < (max_latch_time_hours * 60 * 60)


def _run_has_ended_and_files_are_ready(status, available):
    """OMS has the run ended, and the files available reach its last lumisection, give or take 4%."""
    if status.running:
        return False
    last_ls_available = max((ls for lumisections in available.values() for ls in lumisections), default=0)
    return abs(status.last_ls - last_ls_available) <= int(status.last_ls * 0.04)


def load_already_processed(working_dir):
    log_path = Path(working_dir) / PROCESSED_LOG_NAME
    if not log_path.exists():
        return set()
    return {line.strip() for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()}


def check_ls_for_processing(ctx: RunContext):
    """Decide what this cycle should do: launch a batch, launch the final
    batch, or keep waiting. Mirrors CheckLSForProcessing + the
    ContinueAfterCheckLS transition conditions (WeStillHaveTime,
    ThereAreLSWaiting/ThereAreEnoughLS, RunHasEndedAndFilesAreReady), in the
    same precedence order as the original transition list. Only the last asks
    OMS about the run, once, and the decision says when OMS has it ending, and
    its last lumisection."""
    already_processed = load_already_processed(ctx.working_dir)
    available = eos.available_files(ctx.path_where_files_appear)
    ls_to_process = set(available) - already_processed

    still_have_time = _still_have_time(ctx.run_start_time, ctx.max_latch_time_hours)
    enough_ls = len(ls_to_process) >= MINIMUM_LS_PER_BATCH

    if not still_have_time:
        return CycleDecision(action="final", ls_to_process=ls_to_process, still_have_time=False)

    if ls_to_process and enough_ls:
        return CycleDecision(action="batch", ls_to_process=ls_to_process, still_have_time=True)

    status = oms.run_status(ctx.run_number)
    action = "final" if _run_has_ended_and_files_are_ready(status, available) else "wait"
    return CycleDecision(action=action, ls_to_process=ls_to_process, still_have_time=True,
                         run_end_time=status.end_time, last_ls=status.last_ls)


def prepare_express_job(ctx: RunContext, ls_to_process) -> Optional[JobSpec]:
    """Write the cmsDriver bash script for the Express step-2 job covering up
    to MAXIMUM_LS_PER_JOB of the given lumisections. Returns None if there's
    nothing to process (mirrors PrepareExpressJobs' early return)."""
    if not ls_to_process:
        return None

    if len(ls_to_process) > MAXIMUM_LS_PER_JOB:
        express_ls = set(sorted(ls_to_process)[:MAXIMUM_LS_PER_JOB])
    else:
        express_ls = set(ls_to_process)

    ls_numbers = set()
    for file_path in express_ls:
        ls_numbers.update(eos.lumisections(str(file_path)))

    min_ls = min(ls_numbers, default=None)
    max_ls = max(ls_numbers, default=None)
    step_args = ctx.calib_config["step_2_config"]
    output_affix = step_args["output_filename_affix"]
    n_threads = step_args.get("nThreads", DEFAULT_N_THREADS)
    n_streams = step_args.get("nStreams", DEFAULT_N_STREAMS)

    # A hash of the inputs, not random, as step3.py's and step4.py's job directories: a retry rewrites the same script
    # rather than leaving the last one's behind.
    temp_affix = hashlib.sha1(
        "|".join(str(p) for p in sorted(express_ls, key=str)).encode("utf-8")
    ).hexdigest()[:10]
    affix = f"LS{min_ls:04d}To{max_ls:04d}"
    temp_script_name = f"cmsDriver_run{ctx.run_number}_{affix}_{temp_affix}.sh"
    log_filename = f"run{ctx.run_number}_{affix}_step2.log"
    temp_output_filename = "output_" + temp_affix + ".root"
    output_filename = f"run{ctx.run_number}_{affix}{output_affix}.root"
    python_filename = f"run{ctx.run_number}_{affix}{output_affix}.py"
    witness_file = f"run{ctx.run_number}_{affix}{output_affix}_job.txt"
    filein_paths = ",".join(eos.input_prefix() + str(p) for p in express_ls)

    ngt_params = ctx.ngt_params
    scram_arch = ngt_params["SCRAM_ARCH"]
    cmssw_version = ngt_params["CMSSW_VERSION"]
    global_tag = ngt_params["GLOBAL_TAG"]
    area = config.release_area(ngt_params)
    release = f"cd {area}/{cmssw_version}/src" if area else f"cmsrel {cmssw_version}\ncd {cmssw_version}/src"

    script_path = Path(ctx.working_dir) / temp_script_name
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(
            f"""#!/bin/bash -ex

export SCRAM_ARCH={scram_arch}
{release} || exit 1
cmsenv
cd -

cmsDriver.py expressStep2 --conditions {global_tag} \\
-s {step_args["step"]} --datatier {step_args["datatier"]} \\
--eventcontent {step_args["eventcontent"]} --data --process {step_args["process"]} \\
"""
        )
        if "procModifier" in step_args:
            f.write(f"""--procModifier {step_args["procModifier"]} """)
        f.write(
            f"""--scenario {step_args["scenario"]} \\
--era {step_args["era"]} \\
--nThreads {n_threads} --nStreams {n_streams} -n {step_args.get("max_events", -1)} \\
--filein {filein_paths} --fileout file:{temp_output_filename} --no_exec \\
--python_filename {python_filename}

if cmsRun {python_filename} > {log_filename} 2>&1; then
  mv {temp_output_filename} {output_filename}
  touch {witness_file}
else
  echo 'cmsRun failed' >> {log_filename}
  exit 1
fi

rm {temp_script_name}
"""
        )

    logging.info(f"Prepared file {temp_script_name}")
    return JobSpec(
        working_dir=ctx.working_dir,
        script_name=temp_script_name,
        output_file=output_filename,
        witness_file=witness_file,
        ls_batch=express_ls,
        lumisections=frozenset(ls_numbers),
    )


def run_express_job(job_spec: JobSpec):
    """Run the prepared express job script to completion (blocking), then record
    its output's lineage. Raises shell.JobScriptFailedError on failure, which is
    what lets the Airflow task calling this retry per its own retry policy."""
    result = shell.run_job_script(job_spec.script_name, job_spec.working_dir)
    lineage.write(Path(job_spec.working_dir) / job_spec.output_file, job_spec.lumisections, job_spec.ls_batch)
    return result


def finalize_cycle(ctx: RunContext, job_spec: Optional[JobSpec], decision: CycleDecision):
    """Durably record a successfully-launched batch, and mark the run ended
    (mark_run_ended) if this was the final cycle. Called only after
    run_express_job succeeds (or was skipped because there was nothing to
    process)."""
    if job_spec is not None:
        log_path = Path(ctx.working_dir) / PROCESSED_LOG_NAME
        with open(log_path, "a", encoding="utf-8") as f:
            for ls in sorted(job_spec.ls_batch):
                f.write(str(ls) + "\n")
        outputs_path = Path(ctx.working_dir) / EXPECTED_OUTPUTS_LOG_NAME
        with open(outputs_path, "a", encoding="utf-8") as f:
            f.write("file:" + str(Path(ctx.working_dir) / job_spec.output_file) + "\n")

    if decision.action == "final":
        mark_run_ended(ctx, "final")

    return decision.action == "final"


def mark_run_ended(ctx: RunContext, reason, **facts):
    """Record that the run is over for this calibration, and why: runEnd.log, written atomically as one JSON object,
    {"reason", "ended_at", **facts}. The facts are JSON values; the harvest planner reads last_ls_oms
    (harvest_plan.read_run_end). Everything else that reads runEnd.log only tests that it exists.

    A run ends once: a runEnd.log already there is kept, unless it's empty, as the original loops' (and an older
    run's) are. Returns what was written, or None if it was kept."""
    path = Path(ctx.working_dir) / RUN_END_LOG_NAME
    if path.exists() and path.stat().st_size > 0:
        logging.info(f"Run {ctx.run_number} has ended already: {RUN_END_LOG_NAME} kept as it is")
        return None

    record = {"reason": reason, "ended_at": datetime.now(timezone.utc).isoformat(), **facts}
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(record) + "\n", encoding="utf-8")
    partial.replace(path)
    logging.info(f"Processing of run {ctx.run_number} has ended ({reason}): wrote {RUN_END_LOG_NAME}")
    return record

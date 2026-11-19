"""Step 4's original-FSM-only logic, split out of ngt_calibration_loop/step4.py --
see this package's __init__ for why. Ported from NGTLoopStep4.py's FSM.

The run-directory scan (`find_new_run`), and the FSM's decision of what to harvest
each polling cycle (`check_files_for_processing`, with the processed-log it reads and
`finalize_cycle` writes). The Airflow design plans its harvests with
ngt_calibration_loop/harvest_plan.py instead.

"Already processed" here does NOT gate what gets harvested (Step 4 deliberately
re-harvests *everything* available, every cycle -- more statistics improve the
payload even for already-uploaded conditions, see NGTLoopStep4.py's
CheckFilesForProcessing). It only gates whether there's anything *new* worth
triggering another harvest cycle over (`waiting` below), so the processed-log is
overwritten with the full current set each cycle rather than appended to.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .. import config, harvest_plan
from ..step4 import RUN_END_LOG_NAME, JobSpec, RunContext, _path_where_files_appear

MINIMUM_FILES_PER_BATCH = 1
PROCESSED_LOG_NAME = "allStep3FilesProcessed.log"


@dataclass
class CycleDecision:
    action: str  # "batch" | "final" | "wait"
    files_to_process: set


def find_new_run(calibration_name, already_latched_run_numbers):
    """Same run-directory-scan/dedup pattern as step3.find_new_run (this
    package's step3 module)."""
    ngt_params = config.load_ngt_parameters()
    path = Path(_path_where_files_appear(ngt_params, calibration_name))
    if not path.exists():
        return None

    current_dirs = {p.name for p in path.iterdir() if p.is_dir()}
    already = {f"run{n}" for n in already_latched_run_numbers}
    new_runs = {p for p in (current_dirs - already) if p.startswith("run")}
    if not new_runs:
        return None

    return sorted(new_runs)[0][3:]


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
    """The run's Step 3 outputs, by their witness files: the harvest planner's scan."""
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


def finalize_cycle(ctx: RunContext, job_spec: Optional[JobSpec], decision: CycleDecision):
    """Overwrite (not append -- see the module docstring) the processed-log with
    the full set harvested this cycle."""
    if job_spec is not None:
        log_path = Path(ctx.working_dir) / PROCESSED_LOG_NAME
        log_path.write_text(
            "\n".join(str(p) for p in sorted(job_spec.input_files, key=str)) + "\n",
            encoding="utf-8",
        )

    return decision.action == "final"

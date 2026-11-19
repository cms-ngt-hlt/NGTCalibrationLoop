"""One step of the pipeline as one call: prepare, run the job script, finalize.

The Airflow DAG design (airflow_automation/airflow_dags/ngt_dags_watch.py) runs every input file through Step 2,
Step 3, Step 4's harvest and Step 4's upload, one task each. What each of those does -- rebuild the run's context
from disk, decide whether there's anything to do, write the job script, run it, record what was processed -- lives
here rather than in the DAGs, so the same code runs wherever the step runs: in an Airflow worker (the DAGs'
callables call these functions), in a pod of another image, such as a CMSSW one
(`python3 -m ngt_calibration_loop.run_step <step> --calibration ... --run ... --file ...`), or in a test.

A step hands the next one its result through a small JSON file in the run's working directory
(`.ngt-results/<step>-<key>.json`, keyed by the input file), not through the engine, so a step that ran in a pod
needs no channel back to Airflow. Each step removes its own previous result before it starts, so a later step only
ever reads what this pass produced. A step that finds nothing to do raises NothingToDo, which the command line
reports as exit code 99 and the DAGs turn into a skip: so does a harvest whose harvester wrote no payload, too few
entries so far.

Step 4 also runs as the batches the harvest planner plans (harvest_plan.py), one job directory each: harvest_batch
harvests one, and upload_batch uploads its payload (`... harvest_batch --calibration ... --run ... --batch <job dir>`).
They record their outcome in the job directory itself, result.json and uploaded.json, and once it's there they return
it rather than run again, so that a retry after a pod finished does nothing twice. A harvest without a payload is an
outcome like any other there, not nothing to do. mark_file_done tells the planner that a file's pass through the
steps is over.
"""

import argparse
import hashlib
import json
import logging
import sys
from pathlib import Path

from . import harvest_plan, lineage, step2, step3, step4

RESULTS_DIR_NAME = harvest_plan.RESULTS_DIR_NAME
EXIT_NOTHING_TO_DO = 99


class NothingToDo(Exception):
    """The step has nothing to do for this file: already processed, its input gone, nothing new to harvest."""


class BatchMismatchError(RuntimeError):
    """Step 4 would harvest a planned batch's files in another job directory than the one planned: one of them is
    gone, or its lineage changed since."""


def result_path(working_dir, step, file_path):
    return Path(working_dir) / RESULTS_DIR_NAME / f"{step}-{harvest_plan.file_key(file_path)}.json"


def read_result(working_dir, step, file_path):
    """What `step` recorded for this file, or None if it hasn't (or found nothing to do)."""
    path = result_path(working_dir, step, file_path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _write_result(working_dir, step, file_path, result):
    path = result_path(working_dir, step, file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix(".partial")
    partial.write_text(json.dumps(result, indent=2, sort_keys=True), encoding="utf-8")
    partial.replace(path)
    return result


def _clear_result(working_dir, step, file_path):
    result_path(working_dir, step, file_path).unlink(missing_ok=True)


def step2_express(calibration, run_number, file_path):
    """Step 2's express job for one input file, run to completion and recorded as processed."""
    ctx = step2.build_run_context(calibration, int(run_number))
    _clear_result(ctx.working_dir, "step2_express", file_path)
    # The file watcher can hand out a file again in the window before allLSProcessed.log records it, and an
    # Asset-triggered DAG run has no deterministic run_id for Airflow to reject a duplicate of.
    if str(Path(file_path)) in step2.load_already_processed(ctx.working_dir):
        raise NothingToDo(f"{file_path} already processed for {calibration} run {run_number}")

    job = step2.prepare_express_job(ctx, {Path(file_path)})
    step2.run_express_job(job)
    step2.finalize_cycle(
        ctx, job, step2.CycleDecision(action="batch", ls_to_process={Path(file_path)}, still_have_time=True)
    )
    output = str(Path(ctx.working_dir) / job.output_file)
    logging.info(f"[{calibration} run {run_number}] Step 2 produced {output}")
    return _write_result(ctx.working_dir, "step2_express", file_path, {"step2_output": output})


def step3_alca(calibration, run_number, file_path):
    """Step 3's ALCARECO job on what Step 2 produced from this file."""
    ctx = step3.build_run_context(calibration, str(run_number))
    _clear_result(ctx.working_dir, "step3_alca", file_path)
    previous = read_result(ctx.working_dir, "step2_express", file_path)
    if previous is None:
        raise NothingToDo(f"Step 2 recorded no output for {file_path}")
    step2_output = Path(previous["step2_output"])

    job = step3.prepare_alca_prompt_job(ctx, {step2_output})
    if job is None:
        raise NothingToDo(f"Step 2 output no longer available: {step2_output}")
    step3.run_alca_prompt_job(job)
    step3.finalize_cycle(ctx, job, step3.CycleDecision(action="batch", files_to_process={step2_output}))
    logging.info(f"[{calibration} run {run_number}] Step 3 produced ALCARECO from {step2_output}")
    return _write_result(ctx.working_dir, "step3_alca", file_path, {"step3_job_dir": str(job.job_dir)})


def step4_harvest(calibration, run_number, file_path):
    """Step 4's harvest over every ALCARECO file accumulated for the run so far (step4.py's own behaviour)."""
    ctx = step4.build_run_context(calibration, str(run_number))
    _clear_result(ctx.working_dir, "step4_harvest", file_path)
    decision = step4.check_files_for_processing(ctx)
    if decision.action == "wait":
        raise NothingToDo("Nothing new for Step 4 to harvest yet")

    job = step4.prepare_harvesting_job(ctx, decision.files_to_process)
    if job is None:
        raise NothingToDo("Nothing to harvest (input files vanished)")
    try:
        step4.run_harvesting_job(job)
    except step4.NoPayload as exc:
        # Nothing recorded, so the upload has nothing to do; the run's next file harvests everything again.
        raise NothingToDo(f"No payload yet: {exc}") from exc
    harvested = sorted(str(p) for p in job.input_files)
    logging.info(f"[{calibration} run {run_number}] Step 4 harvested {len(harvested)} accumulated file(s)")
    return _write_result(ctx.working_dir, "step4_harvest", file_path, {"harvested_files": harvested})


def step4_upload(calibration, run_number, file_path):
    """Upload the payload this file's harvest produced.

    The harvested set comes from step4_harvest's result, never from recomputing it. The job directory is named after
    a hash of that set, and the set grows as Step 3 keeps delivering ALCARECO files, so a recomputed one could name a
    directory whose harvest hasn't run (found live: an upload of a payload covering no lumisections), or another
    harvest's payload.
    """
    ctx = step4.build_run_context(calibration, str(run_number))
    _clear_result(ctx.working_dir, "step4_upload", file_path)
    harvested = (read_result(ctx.working_dir, "step4_harvest", file_path) or {}).get("harvested_files")
    if not harvested:
        raise NothingToDo("Nothing harvested for Step 4 to upload")

    job = step4.prepare_harvesting_job(ctx, {Path(p) for p in harvested})
    if job is None:
        raise NothingToDo("Nothing to upload (harvested files vanished)")
    step4.upload_conditions(job)
    step4.finalize_cycle(ctx, job, step4.CycleDecision(action="batch", files_to_process=job.input_files))
    logging.info(f"[{calibration} run {run_number}] Step 4 uploaded conditions")
    return _write_result(ctx.working_dir, "step4_upload", file_path, {"payload": str(job.job_dir / job.final_db_name)})


def harvest_batch(calibration, run_number, job_dir):
    """Step 4's harvest of one batch the planner planned (harvest_plan.plan_calibration): its files, in its job
    directory. Returns its result.json: the payload with its sha256 and the LS its lineage says it holds, or no
    payload, if the harvester found too little. Once that's there, it's returned as it is, without a second harvest.
    Each harvest that starts is counted (started.json), for the planner's MAX_ATTEMPTS. A failed job raises
    shell.JobScriptFailedError, so that the task is retried."""
    job_dir = Path(job_dir)
    record = harvest_plan.read_record(job_dir)
    if record is None:
        raise FileNotFoundError(f"{job_dir / harvest_plan.BATCH_FILE} doesn't exist: no batch was planned there")
    if record.result is not None:
        return dict(record.result)
    if record.failed:
        raise NothingToDo(f"{job_dir.name} was given up after {record.attempts} attempts")

    ctx = step4.build_run_context(calibration, str(run_number))
    _check_batch(ctx, record)
    harvest_plan.record_harvest_start(job_dir)
    job = _prepare_batch(ctx, record)
    window = f"LS {record.window.start}-{record.window.end}"
    try:
        step4.run_harvesting_job(job)
    except step4.NoPayload as exc:
        logging.info(f"[{calibration} run {run_number}] Step 4 harvested {window}, without a payload: {exc}")
        return harvest_plan.write_result(job_dir, None, None, job.lumisections or ())

    payload = job.job_dir / job.final_db_name
    lumisections = (lineage.read(payload) or {}).get("lumisections", [])
    logging.info(f"[{calibration} run {run_number}] Step 4 harvested {window} from {len(job.input_files)} file(s)")
    return harvest_plan.write_result(job_dir, payload, _sha256(payload), lumisections)


def _check_batch(ctx, record):
    """Before anything is written: NothingToDo if the batch's files are all gone; BatchMismatchError if Step 4 would
    harvest them in another directory, where preparing it would write over another batch's harvest."""
    found = step4.harvest_job_dir(ctx, {Path(path) for path in record.files})
    if found is None:
        raise NothingToDo(f"the input files of {record.job_dir.name} are gone")

    job_dir, input_files, _ = found
    if job_dir.resolve() != record.job_dir.resolve():
        raise BatchMismatchError(
            f"{record.job_dir} was planned for {len(record.files)} file(s), but Step 4 would harvest "
            f"{len(input_files)} in {job_dir.name}: one is gone, or its lineage changed")


def _prepare_batch(ctx, record):
    """The batch's harvest, prepared in its job directory (_check_batch has made sure it's its own), with the since
    its calibration's upload policy gives it."""
    upload_policy = harvest_plan.upload_policy_from_config(ctx.calib_config)
    since = harvest_plan.since_for(ctx.calibration_name, int(ctx.run_number), upload_policy, record.window.start)
    return step4.prepare_harvesting_job(ctx, {Path(path) for path in record.files}, since=since)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as payload:
        for block in iter(lambda: payload.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def upload_batch(calibration, run_number, job_dir):
    """Upload a harvested batch's payload, if it's still one to upload: harvest_plan.upload_allowed asks again just
    before the upload command, so that a retry a newer payload overtook, an old task cleared by hand, or a payload
    whose uploads were given up, uploads nothing (NothingToDo). The payload goes as its harvest left it. A failed
    upload, however it failed (its command, or the task's timeout while it hung), is counted (upload_failures.json)
    and raises, so that the task is retried. Returns uploaded.json; once that's there, it's returned as it is, without
    a second upload."""
    job_dir = Path(job_dir)
    record = harvest_plan.read_record(job_dir)
    if record is not None and record.uploaded is not None:
        return dict(record.uploaded)

    ctx = step4.build_run_context(calibration, str(run_number))
    upload_policy = harvest_plan.upload_policy_from_config(ctx.calib_config)
    state = harvest_plan.gather_run_state(calibration, run_number)
    if not harvest_plan.upload_allowed(state, job_dir, upload_policy):
        raise NothingToDo(f"{job_dir.name} has no payload to upload now: none was made, a newer one supersedes it, "
                          "or it adds nothing to the last upload")

    try:
        step4.upload_harvested(ctx, job_dir)
    except BaseException as exc:  # Airflow's timeout is a BaseException
        harvest_plan.record_upload_failure(job_dir, exc)
        raise
    since = harvest_plan.since_for(calibration, int(run_number), upload_policy, record.window.start)
    logging.info(f"[{calibration} run {run_number}] Step 4 uploaded {record.payload}, since {since}")
    return harvest_plan.write_uploaded(job_dir, since, record.sha256)


def mark_file_done(calibration, run_number, file_path, status):
    """Record that one input file's pass through the steps is over, as `status` says it went ("ok", "failed" or
    "skipped"). Until then the harvest planner counts it as in flight, and its run as not over yet."""
    return harvest_plan.write_done_marker(harvest_plan.run_dir(calibration, run_number), file_path, status)


# The per-file steps, given an input file.
STEPS = {
    "step2_express": step2_express,
    "step3_alca": step3_alca,
    "step4_harvest": step4_harvest,
    "step4_upload": step4_upload,
}
# Step 4's planned batches, given a batch's job directory.
BATCH_STEPS = {
    "harvest_batch": harvest_batch,
    "upload_batch": upload_batch,
}


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python3 -m ngt_calibration_loop.run_step",
        description="Run one step, of the per-file pipeline for an input file, or of Step 4 for a planned batch. "
        f"Exit 0: done (its result is printed); {EXIT_NOTHING_TO_DO}: nothing to do; anything else: it failed.",
    )
    steps = parser.add_subparsers(dest="step", required=True)
    for step in STEPS:
        _add_step(steps, step, "--file", "file_path", "the input file this pass is for")
    for step in BATCH_STEPS:
        _add_step(steps, step, "--batch", "job_dir", "the batch's job directory, as harvest_plan planned it")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    try:
        if args.step in STEPS:
            result = STEPS[args.step](args.calibration, args.run_number, args.file_path)
        else:
            result = BATCH_STEPS[args.step](args.calibration, args.run_number, args.job_dir)
    except NothingToDo as exc:
        print(f"nothing to do: {exc}", file=sys.stderr)
        return EXIT_NOTHING_TO_DO
    print(json.dumps(result, sort_keys=True))
    return 0


def _add_step(steps, step, option, dest, what):
    parser = steps.add_parser(step)
    parser.add_argument("--calibration", required=True)
    parser.add_argument("--run", required=True, dest="run_number")
    parser.add_argument(option, required=True, dest=dest, help=what)


if __name__ == "__main__":
    sys.exit(main())

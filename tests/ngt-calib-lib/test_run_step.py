"""Tests for ngt_calibration_loop.run_step: one step of the per-file pipeline as one call (prepare, run the job
script, finalize), the result each step leaves in the run's working directory for the next, "nothing to do", Step 4's
planned batches (their harvest, their upload, and what each records in its job directory), and the command line that
runs a step outside Airflow. Job launches are recorded by the job_runner fixture and EOS is fake_eos (see
conftest.py), so nothing runs cmsRun.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import omsapi
import pytest
import yaml

from ngt_calibration_loop import harvest_plan, lineage, run_step, shell, step2, step4

CALIBRATION = "EcalPedestals"
RUN = 398601


def _seed_run():
    start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    omsapi.configure_runs(
        [
            {
                "run_number": RUN,
                "fill_type_runtime": "PROTONS",
                "l1_hlt_mode": "collisions2026",
                "stable_beam": True,
                "start_time": start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_time": None,
                "last_lumisection_number": 100,
            }
        ]
    )
    assert step2.find_new_run(CALIBRATION) == RUN
    return step2.build_run_context(CALIBRATION, RUN)


def _input_file(ctx, fake_eos):
    path = f"{ctx.path_where_files_appear}/run{RUN}_ls0051.root"
    fake_eos.add_file(path, run_number=RUN, ls_numbers=[51])
    return path


def _alca_output(job_dir):
    """A finished Step 3 job, as Step 4's scan finds it: its witness file and its ALCARECO output."""
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "ecalPedsStep3_job.txt").touch()
    output = job_dir / "PromptCalibProdEcalPedestals.root"
    output.write_bytes(b"(FAKE) ALCARECO output\n")
    return output


def test_one_file_through_every_step_each_taking_the_previous_ones_result(isolated_env, fake_eos, job_runner):
    ctx = _seed_run()
    file_path = _input_file(ctx, fake_eos)

    result2 = run_step.step2_express(CALIBRATION, RUN, file_path)
    assert run_step.read_result(ctx.working_dir, "step2_express", file_path) == result2
    Path(result2["step2_output"]).write_bytes(b"(FAKE) RECO output\n")  # what the job itself would write

    result3 = run_step.step3_alca(CALIBRATION, RUN, file_path)
    alca_output = _alca_output(result3["step3_job_dir"])

    result4 = run_step.step4_harvest(CALIBRATION, RUN, file_path)
    assert result4 == {"harvested_files": [str(alca_output)]}
    run_step.step4_upload(CALIBRATION, RUN, file_path)

    scripts = [call["script_name"] for call in job_runner]
    assert scripts[0].startswith("cmsDriver_") and scripts[1:] == ["ALCAOUTPUT.sh", "HARVESTING.sh", "UPLOAD.sh"]
    assert job_runner[1]["cwd"] == result3["step3_job_dir"]
    assert (ctx.working_dir / step2.PROCESSED_LOG_NAME).exists()

    # Each output's lineage, from edmFileUtil's lumisections for the input, through to the payload's.
    assert lineage.read(result2["step2_output"]) == {"lumisections": [51], "inputs": [str(Path(file_path))]}
    assert lineage.read(alca_output) == {"lumisections": [51], "inputs": [result2["step2_output"]]}
    (payload_lineage,) = ctx.working_dir.glob("harvestJob_*/NGTCalibEcalPedestals.db.lineage.json")
    assert json.loads(payload_lineage.read_text(encoding="utf-8")) == {"lumisections": [51], "inputs": [str(alca_output)]}


def test_step2_has_nothing_to_do_for_a_file_already_processed(isolated_env, fake_eos, job_runner):
    ctx = _seed_run()
    file_path = _input_file(ctx, fake_eos)
    (ctx.working_dir / step2.PROCESSED_LOG_NAME).write_text(str(Path(file_path)) + "\n", encoding="utf-8")

    with pytest.raises(run_step.NothingToDo, match="already processed"):
        run_step.step2_express(CALIBRATION, RUN, file_path)
    assert len(job_runner) == 0


def test_step3_has_nothing_to_do_without_a_step2_result_for_its_file(isolated_env, job_runner):
    _seed_run()
    with pytest.raises(run_step.NothingToDo, match="Step 2 recorded no output"):
        run_step.step3_alca(CALIBRATION, RUN, "/eos/never/processed.root")
    assert len(job_runner) == 0


def test_step4_upload_uploads_what_its_harvest_harvested_not_a_recomputed_set(isolated_env, job_runner):
    """Found live: the job directory is a hash of the harvested set, which grows as Step 3 delivers more ALCARECO
    files. An upload that recomputed it after another file arrived uploaded from a directory whose harvest hadn't
    run."""
    ctx = _seed_run()
    _alca_output(ctx.working_dir / "alcaPromptJob_aaaaaaaaaa")
    run_step.step4_harvest(CALIBRATION, RUN, "file-a")
    harvest_dir = job_runner[-1]["cwd"]

    _alca_output(ctx.working_dir / "alcaPromptJob_bbbbbbbbbb")  # Step 3 delivers another one before the upload
    run_step.step4_upload(CALIBRATION, RUN, "file-a")

    assert job_runner[-1]["script_name"] == "UPLOAD.sh"
    assert job_runner[-1]["cwd"] == harvest_dir


def test_a_harvest_with_nothing_new_leaves_its_upload_nothing_to_do(isolated_env, job_runner):
    """A step clears its earlier result before it starts, so a later step never reads one this pass didn't
    produce: here, re-uploading an old payload."""
    ctx = _seed_run()
    _alca_output(ctx.working_dir / "alcaPromptJob_aaaaaaaaaa")
    run_step.step4_harvest(CALIBRATION, RUN, "file-a")
    run_step.step4_upload(CALIBRATION, RUN, "file-a")
    launched = len(job_runner)

    with pytest.raises(run_step.NothingToDo, match="Nothing new"):
        run_step.step4_harvest(CALIBRATION, RUN, "file-a")
    with pytest.raises(run_step.NothingToDo, match="Nothing harvested"):
        run_step.step4_upload(CALIBRATION, RUN, "file-a")
    assert len(job_runner) == launched


def test_a_harvest_without_a_payload_is_nothing_to_do_and_leaves_the_upload_nothing(isolated_env, job_runner):
    ctx = _seed_run()
    _alca_output(ctx.working_dir / "alcaPromptJob_aaaaaaaaaa")
    job_runner.queue_failure(returncode=step4.NO_PAYLOAD_EXIT_CODE, match="HARVESTING")

    with pytest.raises(run_step.NothingToDo, match="No payload yet"):
        run_step.step4_harvest(CALIBRATION, RUN, "file-a")
    with pytest.raises(run_step.NothingToDo, match="Nothing harvested"):
        run_step.step4_upload(CALIBRATION, RUN, "file-a")
    # Nothing was recorded as harvested, so the run's next file harvests everything again.
    assert run_step.step4_harvest(CALIBRATION, RUN, "file-b")["harvested_files"]


def test_the_command_line_prints_the_result_or_exits_99_with_nothing_to_do(isolated_env, fake_eos, job_runner, capsys):
    ctx = _seed_run()
    file_path = _input_file(ctx, fake_eos)
    argv = ["step2_express", "--calibration", CALIBRATION, "--run", str(RUN), "--file", file_path]

    assert run_step.main(argv) == 0
    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(printed) == run_step.read_result(ctx.working_dir, "step2_express", file_path)

    assert run_step.main(argv) == run_step.EXIT_NOTHING_TO_DO  # it's processed now
    assert "already processed" in capsys.readouterr().err


# --- Step 4's planned batches -----------------------------------------------------------------------------------------


def _plan(ctx, *lumisections):
    """Step 3 outputs for these LS, one each, with their lineage, and then a planning pass: the job directory of the
    one batch it plans."""
    for ls in lumisections:
        output = _alca_output(ctx.working_dir / f"alcaPromptJob_run{RUN}_LS{ls:04d}To{ls:04d}")
        lineage.write(output, [ls], [f"/eos/raw/run{RUN}_ls{ls:04d}.root"])
    ((_, job_dir),) = harvest_plan.plan_calibration(CALIBRATION)
    return Path(job_dir)


def _harvester_writes(job_dir, payload=b"(FAKE) payload\n"):
    """The payload HARVESTING.sh would leave in its job directory: the job runner runs no script."""
    (job_dir / "NGTCalibEcalPedestals.db").write_bytes(payload)


def _patch_step_4_config(isolated_env, **blocks):
    path = isolated_env.calib_yaml_dir / f"{CALIBRATION}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_4_config"].update(blocks)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def test_a_planned_batch_is_harvested_in_its_job_directory_once(isolated_env, job_runner):
    ctx = _seed_run()
    job_dir = _plan(ctx, 51, 52)
    _harvester_writes(job_dir, b"payload")

    result = run_step.harvest_batch(CALIBRATION, RUN, job_dir)

    assert [(call["script_name"], call["cwd"]) for call in job_runner] == [("HARVESTING.sh", str(job_dir))]
    assert result["payload"] == str(job_dir / "NGTCalibEcalPedestals.db")
    assert (result["sha256"], result["lumisections"]) == (hashlib.sha256(b"payload").hexdigest(), [51, 52])
    assert harvest_plan.read_record(job_dir).result == result
    # Run again, as a retry after its pod finished: the same result, and no second harvest.
    assert run_step.harvest_batch(CALIBRATION, RUN, job_dir) == result
    assert len(job_runner) == 1


@pytest.mark.parametrize("iov, since", [("run", RUN), ("lumi", RUN << 32 | 51)])
def test_a_batchs_metadata_has_the_since_of_its_calibrations_upload_policy(isolated_env, job_runner, iov, since):
    _patch_step_4_config(isolated_env, upload={"iov": iov})
    ctx = _seed_run()
    job_dir = _plan(ctx, 51, 52)
    _harvester_writes(job_dir)

    run_step.harvest_batch(CALIBRATION, RUN, job_dir)

    assert json.loads((job_dir / "NGTCalibEcalPedestals.txt").read_text(encoding="utf-8"))["since"] == since


def test_a_batch_whose_harvester_wrote_no_payload_has_a_result_without_one(isolated_env, job_runner):
    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    job_runner.queue_failure(returncode=step4.NO_PAYLOAD_EXIT_CODE, match="HARVESTING")

    result = run_step.harvest_batch(CALIBRATION, RUN, job_dir)

    assert (result["payload"], result["sha256"], result["lumisections"]) == (None, None, [51])
    assert harvest_plan.pending_uploads(CALIBRATION) == []


def test_a_failed_harvest_is_planned_again_until_it_is_given_up_and_then_never_run(isolated_env, job_runner):
    """Each harvest that starts counts: after MAX_ATTEMPTS of them the batch is given up."""
    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    job_runner.queue_failure(match="HARVESTING", times=None)
    for attempt in range(1, harvest_plan.MAX_ATTEMPTS + 1):
        with pytest.raises(shell.JobScriptFailedError):
            run_step.harvest_batch(CALIBRATION, RUN, job_dir)
        planned_next = [(RUN, str(job_dir))] if attempt < harvest_plan.MAX_ATTEMPTS else []
        assert harvest_plan.plan_calibration(CALIBRATION) == planned_next, f"after attempt {attempt}"

    # A task of an earlier attempt, cleared by hand.
    with pytest.raises(run_step.NothingToDo, match=f"given up after {harvest_plan.MAX_ATTEMPTS} attempts"):
        run_step.harvest_batch(CALIBRATION, RUN, job_dir)
    assert len(job_runner) == harvest_plan.MAX_ATTEMPTS


@pytest.mark.parametrize(
    "lumisections, gone, error",
    [((51, 52), 52, run_step.BatchMismatchError), ((51,), 51, run_step.NothingToDo)],
    ids=["one-of-its-files", "all-of-them"],
)
def test_a_batch_whose_files_are_gone_is_not_harvested(isolated_env, job_runner, lumisections, gone, error):
    ctx = _seed_run()
    job_dir = _plan(ctx, *lumisections)
    (ctx.working_dir / f"alcaPromptJob_run{RUN}_LS{gone:04d}To{gone:04d}" / "PromptCalibProdEcalPedestals.root").unlink()

    with pytest.raises(error, match="gone"):
        run_step.harvest_batch(CALIBRATION, RUN, job_dir)
    assert job_runner == []
    # Refused before anything was written: no harvest of the remaining file was prepared, here or in its own directory.
    assert [path.name for path in ctx.working_dir.glob("harvestJob_*")] == [job_dir.name]
    assert sorted(path.name for path in job_dir.iterdir()) == ["batch.json"]


def test_a_directory_the_planner_planned_nothing_in_is_no_batch(isolated_env, job_runner):
    ctx = _seed_run()
    with pytest.raises(FileNotFoundError, match="no batch was planned there"):
        run_step.harvest_batch(CALIBRATION, RUN, ctx.working_dir / "harvestJob_run398601_0123456789")
    assert job_runner == []


def test_a_harvested_batch_is_uploaded_once_as_its_harvest_left_it(isolated_env, job_runner, monkeypatch):
    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    _harvester_writes(job_dir)
    harvested = run_step.harvest_batch(CALIBRATION, RUN, job_dir)
    monkeypatch.setattr(step4, "prepare_harvesting_job", lambda *args, **kwargs: pytest.fail("prepared again"))

    uploaded = run_step.upload_batch(CALIBRATION, RUN, job_dir)

    assert [(call["script_name"], call["cwd"]) for call in job_runner[1:]] == [("UPLOAD.sh", str(job_dir))]
    assert (uploaded["since"], uploaded["sha256"]) == (RUN, harvested["sha256"])
    assert harvest_plan.read_record(job_dir).uploaded == uploaded
    # Run again: the same record, and no second upload.
    assert run_step.upload_batch(CALIBRATION, RUN, job_dir) == uploaded
    assert len(job_runner) == 2


def test_an_upload_that_a_newer_payload_overtook_uploads_nothing(isolated_env, job_runner):
    """2026-11-04: a retried upload put an older payload over the newer one uploaded in the meantime."""
    ctx = _seed_run()
    older = _plan(ctx, 51)
    _harvester_writes(older, b"older")
    run_step.harvest_batch(CALIBRATION, RUN, older)
    newer = _plan(ctx, 52)
    _harvester_writes(newer, b"newer")
    run_step.harvest_batch(CALIBRATION, RUN, newer)
    run_step.upload_batch(CALIBRATION, RUN, newer)

    with pytest.raises(run_step.NothingToDo, match="a newer one supersedes it"):
        run_step.upload_batch(CALIBRATION, RUN, older)
    assert [call["cwd"] for call in job_runner if call["script_name"] == "UPLOAD.sh"] == [str(newer)]


def test_an_upload_that_keeps_failing_is_given_up_and_lets_the_run_close(isolated_env, job_runner):
    """One the conditions DB keeps refusing mustn't hold every later harvest DAG run up, nor the run open."""
    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    _harvester_writes(job_dir)
    run_step.harvest_batch(CALIBRATION, RUN, job_dir)
    job_runner.queue_failure(match="UPLOAD", times=None)
    for _ in range(harvest_plan.MAX_UPLOAD_FAILURES):
        assert harvest_plan.pending_uploads(CALIBRATION) == [(RUN, str(job_dir))]
        with pytest.raises(shell.JobScriptFailedError):
            run_step.upload_batch(CALIBRATION, RUN, job_dir)

    assert harvest_plan.pending_uploads(CALIBRATION) == []
    with pytest.raises(run_step.NothingToDo):
        run_step.upload_batch(CALIBRATION, RUN, job_dir)

    (ctx.working_dir / "runEnd.log").touch()
    assert harvest_plan.plan_calibration(CALIBRATION) == []  # the run-end window holds what's harvested already
    assert harvest_plan.close_finished_runs(CALIBRATION) == [RUN]


def test_an_upload_that_hangs_until_the_task_times_out_counts_as_failed(isolated_env, job_runner, monkeypatch):
    class TaskTimeout(BaseException):  # as Airflow's AirflowTaskTimeout
        pass

    def _hang(*args):
        raise TaskTimeout("Timeout, PID: 1234")

    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    _harvester_writes(job_dir)
    run_step.harvest_batch(CALIBRATION, RUN, job_dir)
    monkeypatch.setattr(step4, "upload_harvested", _hang)

    with pytest.raises(TaskTimeout):
        run_step.upload_batch(CALIBRATION, RUN, job_dir)
    assert harvest_plan.read_record(job_dir).upload_failures["failures"] == 1


def test_a_file_handed_out_is_in_flight_until_it_is_marked_done(isolated_env):
    ctx = _seed_run()
    harvest_plan.record_handed_out(ctx.working_dir, "/eos/raw/ls51.root", [51])
    assert harvest_plan.gather_run_state(CALIBRATION, RUN).in_flight == {"/eos/raw/ls51.root"}

    marker = run_step.mark_file_done(CALIBRATION, RUN, "/eos/raw/ls51.root", "failed")

    assert (marker["file"], marker["status"]) == ("/eos/raw/ls51.root", "failed")
    assert harvest_plan.gather_run_state(CALIBRATION, RUN).in_flight == set()
    with pytest.raises(ValueError, match="status"):
        run_step.mark_file_done(CALIBRATION, RUN, "/eos/raw/ls52.root", "maybe")


def test_the_command_line_runs_a_batch_or_exits_99_with_nothing_to_do(isolated_env, job_runner, capsys, monkeypatch):
    ctx = _seed_run()
    job_dir = _plan(ctx, 51)
    job_runner.queue_failure(returncode=step4.NO_PAYLOAD_EXIT_CODE, match="HARVESTING")
    monkeypatch.chdir(ctx.working_dir)  # by hand, in the run's directory
    argv = ["--calibration", CALIBRATION, "--run", str(RUN), "--batch", job_dir.name]

    assert run_step.main(["harvest_batch", *argv]) == 0  # no payload is an outcome, not nothing to do
    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(printed) == harvest_plan.read_record(job_dir).result

    assert run_step.main(["upload_batch", *argv]) == run_step.EXIT_NOTHING_TO_DO
    assert "has no payload to upload" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv, missing",
    [
        (["harvest_batch", "--calibration", CALIBRATION, "--run", "1", "--file", "/eos/raw/ls51.root"], "--batch"),
        (["step2_express", "--calibration", CALIBRATION, "--run", "1", "--batch", "harvestJob_x"], "--file"),
        (["upload_batch", "--calibration", CALIBRATION, "--batch", "harvestJob_x"], "--run"),
    ],
    ids=["a-batch-step-given-a-file", "a-file-step-given-a-batch", "no-run"],
)
def test_the_command_line_wants_a_file_for_a_files_step_and_a_batch_for_a_batchs(argv, missing, capsys):
    with pytest.raises(SystemExit) as exited:
        run_step.main(argv)
    assert exited.value.code == 2
    assert f"the following arguments are required: {missing}" in capsys.readouterr().err

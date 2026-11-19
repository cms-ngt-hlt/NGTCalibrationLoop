"""Tests for ngt_calibration_loop.step4: the harvesting job's prep, run and upload -- including the split
between run_harvesting_job and upload_conditions as two independently-retryable steps. What a harvest covers is the
harvest planner's (test_harvest_plan.py); the original FSM's own decision, which re-harvested everything available
every cycle, is in test_original_fsm_only.py.
"""

import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from support import stand_in_cmssw

from ngt_calibration_loop import harvest_plan, shell, step4

CALIBRATION = "EcalPedestals"
WITNESS_NAME = "ecalPedsStep3_job.txt"
ROOT_NAME = "PromptCalibProdEcalPedestals.root"


def _patch_calib_yaml(isolated_env, calibration, **step_4_config_overrides):
    """Merge `step_4_config_overrides` into the copied calibrationYAML/
    {calibration}.yaml -- e.g. timeoutSeconds, same as scenario-player/seed.py's
    cmd_setup patches it for the live-test setup (see step4.py's
    DEFAULT_TIMEOUT_SECONDS)."""
    path = isolated_env.calib_yaml_dir / f"{calibration}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["step_4_config"].update(step_4_config_overrides)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def _run_dir(isolated_env, run_number):
    return isolated_env.data_dir / CALIBRATION / f"run{run_number}"


def _step3_outputs(ctx):
    """The run's Step 3 outputs, as the harvest planner finds them (harvest_plan.step3_outputs)."""
    return harvest_plan.step3_outputs(ctx.working_dir, ctx.calib_config)


def _seed_step3_job_output(run_dir, job_name, create_root_file=True):
    job_dir = run_dir / job_name
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / WITNESS_NAME).touch()
    if create_root_file:
        (job_dir / ROOT_NAME).write_bytes(b"fake alcareco root file")
    return job_dir


# --- Config wiring --------------------------------------------------------------------


def test_cond_auth_path_is_redirected_via_config(isolated_env):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    assert ctx.cond_auth_path == str(isolated_env.cond_auth_dir)
    assert os.environ["COND_AUTH_PATH"] == str(isolated_env.cond_auth_dir)
    assert ctx.cmssw_path == "/nfshome0/sakura/"  # from calibrationYAML, untouched by path config


def test_build_run_context_points_at_the_run_directory(isolated_env):
    """(The FSM's run-directory scan, step4's find_new_run, is covered in
    test_original_fsm_only.py.)"""
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)

    ctx = step4.build_run_context(CALIBRATION, "398600")

    assert Path(ctx.working_dir) == run_dir


def test_witness_file_without_matching_root_file_is_dropped_at_prepare_time(isolated_env):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000", create_root_file=False)

    files = _step3_outputs(ctx)
    job_spec = step4.prepare_harvesting_job(ctx, files)

    assert job_spec is None


# --- Harvesting job prep / run / upload / finalize ------------------------------------


def test_prepare_writes_metadata_and_script(isolated_env, job_runner):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")

    files = _step3_outputs(ctx)
    assert files

    job_spec = step4.prepare_harvesting_job(ctx, files)
    assert job_spec is not None
    assert job_spec.job_dir.parent == run_dir
    assert job_spec.job_dir.name.startswith("harvestJob_run398600_")

    metadata = json.loads((job_spec.job_dir / "NGTCalibEcalPedestals.txt").read_text(encoding="utf-8"))
    assert metadata["since"] == "398600"
    assert metadata["inputTag"] == "EcalPedestals_NGTDemonstrator"
    assert metadata["destinationDatabase"] == "oracle://cms_orcon_prod/CMS_CONDITIONS"

    script = (job_spec.job_dir / "HARVESTING.sh").read_text(encoding="utf-8")
    assert "cmsDriver.py expressStep4" in script
    assert "ALCAHARVEST:EcalPedestals" in script
    assert "uploadConditions.py" not in script  # split out into upload_conditions()


def test_run_harvesting_job_then_upload_conditions_are_separate_calls(isolated_env, job_runner):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    files = _step3_outputs(ctx)
    job_spec = step4.prepare_harvesting_job(ctx, files)

    step4.run_harvesting_job(job_spec)
    assert len(job_runner) == 1
    assert job_runner[0]["script_name"] == "HARVESTING.sh"

    step4.upload_conditions(job_spec)
    assert len(job_runner) == 2
    assert job_runner[1]["script_name"] == "UPLOAD.sh"
    upload_script = (job_spec.job_dir / "UPLOAD.sh").read_text(encoding="utf-8")
    assert f"uploadConditions.py {job_spec.final_db_name}" in upload_script


@pytest.mark.skipif(sys.platform == "win32", reason="runs HARVESTING.sh with bash")
@pytest.mark.parametrize(
    "cms_run, outcome",
    [
        (stand_in_cmssw.PAYLOAD, None),
        (stand_in_cmssw.EMPTY_PAYLOAD, step4.NoPayload),
        (stand_in_cmssw.NO_PAYLOAD_FILE, shell.JobScriptFailedError),
        (stand_in_cmssw.FAILS, shell.JobScriptFailedError),
    ],
)
def test_the_harvest_tells_an_empty_payload_from_a_failure(isolated_env, tmp_path, monkeypatch, cms_run, outcome):
    """HARVESTING.sh, run with bash under a stand-in CMSSW: an empty payload is no payload (the harvester found too
    few entries), and a failed cmsRun or a missing payload fails, where it used to exit 0 either way."""
    stand_in_cmssw.install(tmp_path / "bin", monkeypatch, cms_run)
    (tmp_path / "cmssw" / "CMSSW_16_0_7_patch1" / "src").mkdir(parents=True)
    _patch_calib_yaml(isolated_env, CALIBRATION, cmssw_base_path=f"{tmp_path / 'cmssw'}/")
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    job_spec = step4.prepare_harvesting_job(ctx, _step3_outputs(ctx))

    if outcome is None:
        step4.run_harvesting_job(job_spec)
        assert (job_spec.job_dir / job_spec.final_db_name).read_text(encoding="utf-8") == "payload\n"
    else:
        with pytest.raises(outcome):
            step4.run_harvesting_job(job_spec)
        assert not (job_spec.job_dir / job_spec.final_db_name).exists()


@pytest.mark.skipif(sys.platform == "win32", reason="runs HARVESTING.sh with bash")
def test_the_harvest_fails_without_its_release_area_instead_of_running_elsewhere(isolated_env, tmp_path, monkeypatch):
    """Its `cd -` used to take a failed cd's job to whatever directory the caller had been in before."""
    stand_in_cmssw.install(tmp_path / "bin", monkeypatch, stand_in_cmssw.PAYLOAD)
    _patch_calib_yaml(isolated_env, CALIBRATION, cmssw_base_path=f"{tmp_path / 'no-such-area'}/")
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    job_spec = step4.prepare_harvesting_job(ctx, _step3_outputs(ctx))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("OLDPWD", str(elsewhere))

    with pytest.raises(shell.JobScriptFailedError):
        step4.run_harvesting_job(job_spec)
    assert not list(elsewhere.iterdir())


def test_the_upload_runs_the_command_the_parameters_name(isolated_env, job_runner):
    """A test setup names its stand-in by absolute path: after a real cmsenv, PATH finds the release's own."""
    params = json.loads(isolated_env.parameters_path.read_text(encoding="utf-8"))
    params["UPLOAD_COMMAND"] = "/opt/ngt/scenario-player/bin/uploadConditions.py"
    isolated_env.parameters_path.write_text(json.dumps(params), encoding="utf-8")
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    job_spec = step4.prepare_harvesting_job(ctx, _step3_outputs(ctx))

    step4.upload_conditions(job_spec)

    upload_script = (job_spec.job_dir / "UPLOAD.sh").read_text(encoding="utf-8")
    assert "\n/opt/ngt/scenario-player/bin/uploadConditions.py NGTCalibEcalPedestals.db\n" in upload_script


def test_upload_retries_independently_of_harvesting(isolated_env, job_runner):
    """The core Step 4 fix: a failed condDB upload can be retried on its own
    without re-running ALCAHARVEST."""
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    files = _step3_outputs(ctx)
    job_spec = step4.prepare_harvesting_job(ctx, files)
    step4.run_harvesting_job(job_spec)

    job_runner.queue_failure()
    with pytest.raises(shell.JobScriptFailedError):
        step4.upload_conditions(job_spec)
    assert len(job_runner) == 2  # harvest + failed upload attempt

    # Retrying just the upload (no re-harvest call) succeeds without touching HARVESTING.sh again.
    step4.upload_conditions(job_spec)
    assert len(job_runner) == 3
    assert job_runner[2]["script_name"] == "UPLOAD.sh"


def test_beamspot_metadata_has_no_since(isolated_env, job_runner):
    run_dir_path = isolated_env.data_dir / "BeamSpot" / "run398600"
    run_dir_path.mkdir(parents=True)
    ctx = step4.build_run_context("BeamSpot", "398600")
    job_dir = run_dir_path / "alcaPromptJob000"
    job_dir.mkdir(parents=True)
    (job_dir / "beamSpotStep3_job.txt").touch()
    (job_dir / "PromptCalibProdBeamSpotHP.root").write_bytes(b"fake")

    files = _step3_outputs(ctx)
    job_spec = step4.prepare_harvesting_job(ctx, files)

    metadata = json.loads((job_spec.job_dir / "NGTCalibBeamSpot.txt").read_text(encoding="utf-8"))
    assert metadata["since"] is None


def _one_step3_output(isolated_env, calibration):
    """A run of the calibration with one Step 3 output, as Step 4 finds it: the run's context, and the output."""
    run_dir = isolated_env.data_dir / calibration / "run398600"
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(calibration, "398600")
    conf = ctx.calib_config["step_4_config"]
    job_dir = run_dir / "alcaPromptJob000"
    job_dir.mkdir()
    (job_dir / conf["step_3_witness_suffix"]).touch()
    (job_dir / conf["step_3_root_filename"]).write_bytes(b"fake alcareco root file")
    return ctx, {job_dir / conf["step_3_root_filename"]}


@pytest.mark.parametrize(
    "calibration, since",
    [(CALIBRATION, 398600 << 32 | 51), (CALIBRATION, None), ("BeamSpot", 398600 << 32 | 51)],
)
def test_the_metadata_has_the_since_it_is_given(isolated_env, calibration, since):
    """As a planned batch's is, from its calibration's upload policy (run_step.harvest_batch): None too, and one for
    BeamSpot, which has none only by default."""
    ctx, files = _one_step3_output(isolated_env, calibration)
    job_spec = step4.prepare_harvesting_job(ctx, files, since=since)
    metadata = json.loads((job_spec.job_dir / job_spec.metadata_filename).read_text(encoding="utf-8"))
    assert metadata["since"] == since


def test_a_harvested_payload_is_uploaded_with_the_metadata_its_harvest_wrote(isolated_env, job_runner):
    ctx, files = _one_step3_output(isolated_env, CALIBRATION)
    job_spec = step4.prepare_harvesting_job(ctx, files, since=398600 << 32 | 51)

    step4.upload_harvested(ctx, job_spec.job_dir)

    assert [(call["script_name"], call["cwd"]) for call in job_runner] == [("UPLOAD.sh", str(job_spec.job_dir))]
    upload_script = (job_spec.job_dir / "UPLOAD.sh").read_text(encoding="utf-8")
    assert "\nuploadConditions.py NGTCalibEcalPedestals.db\n" in upload_script
    metadata = json.loads((job_spec.job_dir / job_spec.metadata_filename).read_text(encoding="utf-8"))
    assert metadata["since"] == 398600 << 32 | 51  # not the run's: the harvest wasn't prepared again


def test_no_job_prepared_when_nothing_to_process(isolated_env, job_runner):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    (run_dir / "runEnd.log").touch()

    files = _step3_outputs(ctx)
    job_spec = step4.prepare_harvesting_job(ctx, files)

    assert job_spec is None
    assert job_runner == []


def test_same_batch_reprepared_reuses_same_job_dir(isolated_env, job_runner):
    run_dir = _run_dir(isolated_env, 398600)
    run_dir.mkdir(parents=True)
    ctx = step4.build_run_context(CALIBRATION, "398600")
    _seed_step3_job_output(run_dir, "alcaPromptJob000")
    files = _step3_outputs(ctx)

    job_spec_1 = step4.prepare_harvesting_job(ctx, files)
    job_spec_2 = step4.prepare_harvesting_job(ctx, files)

    assert job_spec_1.job_dir == job_spec_2.job_dir

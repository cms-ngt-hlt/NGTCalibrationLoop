"""
Shared pytest fixtures for the NGTCalibrationLoop test suite.

These tests exercise the *logic* of the three FSM loop scripts and of the
ngt_calibration_loop library (run/file latching, LS/file batching, timeouts,
cleanup) with every external dependency mocked out:

- OMS REST API -> tests/stubs/omsapi (in-memory fake, see that module's docstring)
- edmFileUtil / xrdfs (EOS access)  -> tests/support/fake_subprocess.FakeEOS
- cmsDriver.py / cmsRun / uploadConditions.py -> never actually invoked; the FSM
  scripts' subprocess.Popen and the library's ngt_calibration_loop.shell.run_job_script
  are replaced with recorders (the `popen_calls` and `job_runner` fixtures) so
  "launching a job" just records what would have run
- /data/ngt, /tmp/ngt, /nfshome0/sakura -> redirected to a pytest tmp_path via the
  NGT_PARAMETERS_PATH / NGT_CALIBRATION_YAML_DIR env var overrides read by the
  NGTLoopStepN.py scripts (see `_load_ngt_parameters` / `_load_calibration_config`
  in ngt_loop_config.py) and by ngt_calibration_loop/config.py

No network access, no CMSSW, no real filesystem paths outside of pytest's tmp_path
are required to run this suite.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
STUBS_DIR = TESTS_DIR / "stubs"
SCENARIO_PLAYER_DIR = REPO_ROOT / "scenario-player"
AIRFLOW_AUTOMATION_DIR = REPO_ROOT / "airflow_automation"

# Order matters: the stub omsapi must be found before any real one, and the repo
# root must be importable so `import ngt_calibration_loop` works regardless of the
# directory pytest was invoked from. scenario-player/ supplies the top-level
# `faults`/`seed`/`scenario_player` modules and airflow_automation/ the
# `airflow_dags` package -- neither directory is an installed package. (Because
# tests/ is on sys.path, no test subdirectory may be named like an importable
# package: tests/airflow/ would shadow `airflow` and break importorskip.)
for path in (
    str(TESTS_DIR),
    str(STUBS_DIR),
    str(SCENARIO_PLAYER_DIR),
    str(AIRFLOW_AUTOMATION_DIR),
    str(REPO_ROOT),
):
    if path not in sys.path:
        sys.path.insert(0, path)

import faults  # noqa: E402  (scenario-player/faults.py)
import omsapi  # noqa: E402  (test stub, see tests/stubs/omsapi/__init__.py)


@pytest.fixture(autouse=True)
def _reset_oms_stub():
    """Ensure no OMS run data/failure mode leaks between tests."""
    omsapi.reset()
    yield
    omsapi.reset()


@pytest.fixture(autouse=True)
def _forget_lumisections():
    """eos.lumisections remembers each file's for the whole process, and each test has a fake EOS of its own."""
    from ngt_calibration_loop import eos  # pylint: disable=import-outside-toplevel

    eos.lumisections.cache_clear()


@pytest.fixture(autouse=True)
def _skip_local_env_overrides(monkeypatch):
    """A developer's gitignored scenario-player/local_sim_env.sh (or local_airflow_env.sh) beats
    the environment, so an NGT_DEV_HOME in it would send every test that spawns sim_env.sh or
    live_demo.sh into that real scratch environment instead of the test's own. With this set,
    sim_env.sh and airflow_env.sh ignore both files."""
    monkeypatch.setenv("NGT_SKIP_LOCAL_ENV", "1")


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Redirect all filesystem paths the loop scripts use into tmp_path.

    Returns a namespace with the resolved directories so tests can seed input
    files (e.g. runStart.log, witness files) and assert on output files.
    """
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    cond_auth_dir = tmp_path / "cond_auth"
    calib_yaml_dir = tmp_path / "calibrationYAML"
    for d in (data_dir, log_dir, cond_auth_dir, calib_yaml_dir):
        d.mkdir(parents=True, exist_ok=True)

    # Use the real, checked-in calibration YAMLs so tests exercise real config,
    # not a hand-rolled fixture that could drift from production.
    real_calib_dir = REPO_ROOT / "calibrationYAML"
    for yaml_file in real_calib_dir.glob("*.yaml"):
        (calib_yaml_dir / yaml_file.name).write_text(
            yaml_file.read_text(encoding="utf-8"), encoding="utf-8"
        )

    parameters_path = tmp_path / "ngtParameters.jsn"
    parameters_path.write_text(
        json.dumps(
            {
                "SCRAM_ARCH": "el8_amd64_gcc13",
                "CMSSW_VERSION": "CMSSW_16_0_7_patch1",
                "GLOBAL_TAG": "160X_dataRun3_ExpressNGT_v0",
                "DATA_BASE_PATH": str(data_dir),
                "LOG_BASE_PATH": str(log_dir),
                "COND_AUTH_PATH": str(cond_auth_dir),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("NGT_PARAMETERS_PATH", str(parameters_path))
    monkeypatch.setenv("NGT_CALIBRATION_YAML_DIR", str(calib_yaml_dir))

    return SimpleNamespace(
        tmp_path=tmp_path,
        data_dir=data_dir,
        log_dir=log_dir,
        cond_auth_dir=cond_auth_dir,
        calib_yaml_dir=calib_yaml_dir,
        parameters_path=parameters_path,
    )


@pytest.fixture
def default_harvest_policies(isolated_env):
    """isolated_env, with its calibration YAMLs' step_4_config.harvest block left out, the planner's default, a harvest
    each time the newest LS moves on, and their upload at the run's since (iov run). For the tests of how a batch is
    planned, harvested and uploaded, with one or two LS, which a calibration's own interval (EcalPedestals': every 10
    LS) would leave with nothing to plan."""
    import yaml

    for path in isolated_env.calib_yaml_dir.glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["step_4_config"].pop("harvest", None)
        data["step_4_config"]["upload"] = {"iov": "run"}
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return isolated_env


@pytest.fixture
def popen_calls(monkeypatch):
    """Replace subprocess.Popen everywhere with a recorder, so tests never try to
    actually launch cmsDriver/cmsRun/uploadConditions.py. Returns the list of
    recorded calls (each a dict with "cmd" and "kwargs")."""
    import subprocess

    from support.fake_subprocess import FakePopen

    calls = []
    monkeypatch.setattr(subprocess, "Popen", FakePopen(calls))
    return calls


def _run_dir(loop, run_number):
    """Where a loop's FSM looks for a given run's files under its own
    pathWhereFilesAppear -- shared by test_step3.py and test_step4.py."""
    return Path(loop.pathWhereFilesAppear) / f"run{run_number}"


@pytest.fixture
def job_runner(monkeypatch):
    """Replace ngt_calibration_loop.shell.run_job_script with a recorder, so
    tests never try to actually launch cmsDriver/cmsRun/uploadConditions.py.

    Returns a list-like recorder of calls (each a dict with script_name/cwd/
    stdout_log/stderr_log). Succeeds by default; call
    `job_runner.queue_failure()` before an action to make the *next* launch
    raise shell.JobScriptFailedError, for exercising Airflow's retry path.
    """
    from ngt_calibration_loop import shell

    class JobRunnerRecorder(list):
        def __init__(self):
            super().__init__()
            self._outcomes = []

        def queue_failure(self, exc=None, *, returncode=None, match=None, times=1):
            """match: None (default -- matches any call, the original
            behavior), a substring tested against script_name, or a
            callable(script_name, cwd) -> bool -- needed because cmsRun
            (cmsDriver_*.sh / ALCAOUTPUT.sh / HARVESTING.sh) and
            upload_conditions.py (UPLOAD.sh) share this one seam. times:
            how many matching calls raise before this entry clears itself
            (default 1; None = unlimited, matching FaultSpec.times). Pass
            exactly one of exc/returncode -- returncode builds a
            JobScriptFailedError naming the code, so message-based
            assertions read the same regardless of which one produced it."""
            if exc is not None and returncode is not None:
                raise ValueError("queue_failure: pass exc OR returncode, not both")
            if exc is None:
                exc = shell.JobScriptFailedError(
                    f"simulated failure (exit code {returncode})"
                    if returncode is not None
                    else "forced test failure",
                    returncode=returncode,
                )
            self._outcomes.append({"exc": exc, "match": match, "times_remaining": times})

    def _outcome_matches(match, script_name, cwd):
        if match is None:
            return True
        if callable(match):
            return match(script_name, cwd)
        return match in script_name

    recorder = JobRunnerRecorder()

    def fake_run_job_script(script_name, cwd, stdout_log=None, stderr_log=None, timeout=None):
        recorder.append(
            {"script_name": script_name, "cwd": str(cwd), "stdout_log": stdout_log, "stderr_log": stderr_log}
        )
        for i, outcome in enumerate(recorder._outcomes):
            if _outcome_matches(outcome["match"], script_name, cwd):
                remaining = outcome["times_remaining"]
                if remaining is not None:
                    remaining -= 1
                    if remaining <= 0:
                        recorder._outcomes.pop(i)
                    else:
                        outcome["times_remaining"] = remaining
                raise outcome["exc"]
        return shell.JobResult(returncode=0, stdout_log=stdout_log, stderr_log=stderr_log)

    monkeypatch.setattr(shell, "run_job_script", fake_run_job_script)
    return recorder


_CMSRUN_STEP_SCRIPT = {
    "step2": "cmsDriver_",  # prefix match: step2.py's temp_script_name is content-hashed
    "step3": "ALCAOUTPUT.sh",
    "step4": "HARVESTING.sh",
}


def _job_fault_matcher(spec):
    """Build a (script_name, cwd) -> bool predicate matching a FaultSpec's
    calibration/run/step scope. Mirrors the live fakes' cwd-derived scope
    matching (faults.scope_from_cwd) but uses the exact values pytest's job_runner
    already has on hand (a real script_name, a real cwd) instead of
    reconstructing them from a job-dir naming convention."""

    def _match(script_name, cwd):
        cwd = str(cwd)
        if spec.calibration is not None and spec.calibration not in cwd:
            return False
        if spec.run is not None and f"run{spec.run}" not in cwd:
            return False
        if spec.target == "upload_conditions":
            return script_name == "UPLOAD.sh"
        # target == "cmsrun"
        if spec.step is not None:
            expected = _CMSRUN_STEP_SCRIPT[spec.step]
            return script_name.startswith(expected) if spec.step == "step2" else script_name == expected
        return script_name != "UPLOAD.sh"  # any cmsRun-family script, not the upload one

    return _match


@pytest.fixture
def inject_fault(job_runner):
    """Apply one YAML-shaped fault dict (the same shape as a scenario's
    `faults:` entry, minus `at`) to whichever in-process fixture it targets
    -- the pytest half of the vocabulary shared with scenario-player/scenario_player.py's
    `faults:` section (see scenario-player/faults.py's FaultSpec)."""

    def _inject(raw: dict):
        spec = faults.parse_fault_spec(raw)
        if spec.target == "oms":
            omsapi.set_failure(spec.mode, status=spec.status, times=spec.times, run=spec.run)
        else:
            # no_payload: HARVESTING.sh's own exit code for an empty payload, which the job runner reports.
            from ngt_calibration_loop import step4  # pylint: disable=import-outside-toplevel

            returncode = step4.NO_PAYLOAD_EXIT_CODE if spec.mode == "no_payload" else spec.exit_code
            job_runner.queue_failure(returncode=returncode, match=_job_fault_matcher(spec), times=spec.times)

    return _inject


@pytest.fixture
def fake_eos(monkeypatch):
    """Replace subprocess.run everywhere with a FakeEOS-backed responder for
    edmFileUtil / xrdfs calls (only used by Step 2). Returns the FakeEOS so tests
    can seed which files "exist" on EOS."""
    import subprocess

    from support.fake_subprocess import FakeEOS, make_fake_run

    eos = FakeEOS()
    monkeypatch.setattr(subprocess, "run", make_fake_run(eos))
    return eos

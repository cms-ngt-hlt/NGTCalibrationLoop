"""Tests for the richer tests/stubs/omsapi set_failure() modes: which of
oms.py's functions propagate a given fault type vs. swallow it into their
documented safe fallback, times/run scoping, backward compatibility with the
original bool form, and the file-based (live-player) fault path.

oms.py's asymmetry (only find_new_run's raise_for_status()/json() path is
defensively wrapped, and only against JSONDecodeError specifically) is
already documented by test_step2_lib.py's test_new_run_available_oms_outage_
propagates; these tests extend that documentation across all 4 fault modes
and all of oms.py's queries using real requests exception types instead of a
generic RuntimeError.
"""
import json
from datetime import datetime, timedelta, timezone

import omsapi
import pytest
import requests

import faults as ngt_faults
from ngt_calibration_loop import oms, step2

CALIBRATION = "EcalPedestals"


def make_run(run_number, start_time, end_time=None, last_ls=100):
    return {
        "run_number": run_number,
        "fill_type_runtime": "PROTONS",
        "l1_hlt_mode": "collisions2026",
        "stable_beam": True,
        "start_time": start_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_time": end_time.strftime("%Y-%m-%dT%H:%M:%SZ") if end_time else None,
        "last_lumisection_number": last_ls,
    }


# --- find_new_run: the one function with a narrow, mode-specific except clause ------


@pytest.mark.parametrize(
    "mode,exc_cls",
    [("connection_error", requests.exceptions.ConnectionError), ("timeout", requests.exceptions.Timeout)],
)
def test_find_new_run_propagates_connection_and_timeout_errors(isolated_env, mode, exc_cls):
    """find_new_run's try/except only wraps raise_for_status()/json(), not the
    q.data() call itself -- connection_error/timeout raise from .data() and
    so are never caught at all."""
    omsapi.set_failure(mode)
    with pytest.raises(exc_cls):
        step2.find_new_run(CALIBRATION)


def test_find_new_run_raises_http_error(isolated_env):
    """find_new_run does call raise_for_status(), so an http_error-mode fault
    (unlike connection_error/timeout) surfaces as a real requests.HTTPError."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=None)])
    omsapi.set_failure("http_error", status=503)

    with pytest.raises(requests.exceptions.HTTPError):
        step2.find_new_run(CALIBRATION)


def test_find_new_run_returns_none_on_malformed_json(isolated_env):
    """The one fault mode find_new_run actually catches (JSONDecodeError) --
    it returns None instead of propagating, matching every other "OMS had a
    problem" outcome in this function."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=None)])
    omsapi.set_failure("malformed_json")

    assert step2.find_new_run(CALIBRATION) is None


def test_run_scoped_fault_never_matches_find_new_run(isolated_env):
    """find_new_run's own query never filters on run_number (it's searching
    FOR a run, not checking a known one) -- a run-scoped fault can only ever
    match run_status/run_end_time, never this."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=None)])
    omsapi.set_failure("connection_error", run=398600)

    assert step2.find_new_run(CALIBRATION) == 398600


def test_bool_true_fails_every_call_with_no_countdown(isolated_env):
    """Backward-compat lock-in: the original set_failure(True)/(False) form
    (used by test_step2_lib.py and others) must keep behaving as an
    unconditional, persistent toggle, not a single-shot fault."""
    omsapi.set_failure(True)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            step2.find_new_run(CALIBRATION)


# --- run_status / run_end_time: broad except Exception -----------------------------


@pytest.mark.parametrize("mode", ["connection_error", "timeout", "malformed_json"])
def test_run_status_swallows_and_falls_back(mode):
    omsapi.set_failure(mode)
    assert oms.run_status(398600) == oms.UNKNOWN_RUN


@pytest.mark.parametrize("mode", ["connection_error", "timeout", "malformed_json"])
def test_run_end_time_swallows_and_falls_back(mode):
    omsapi.set_failure(mode)
    assert oms.run_end_time(398600) is None


def test_http_error_does_not_affect_run_status():
    """Documents the status-code-blindness gap: run_status only calls
    .data().json(), never .raise_for_status() -- an http_error-mode fault
    (which only manifests via raise_for_status()) has no effect here at all,
    so this asserts the call succeeds normally despite the armed fault."""
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=None, last_ls=42)])
    omsapi.set_failure("http_error", status=503, run=398600)

    assert oms.run_status(398600) == oms.RunStatus(running=True, last_ls=42, end_time=None)


# --- times / run scoping -------------------------------------------------------------


def test_times_self_clears_after_n_calls():
    now = datetime.now(timezone.utc)
    omsapi.configure_runs([make_run(398600, start_time=now - timedelta(hours=1), end_time=None)])
    omsapi.set_failure("connection_error", times=2)

    assert oms.run_status(398600) == oms.UNKNOWN_RUN  # 1st: fault fires
    assert oms.run_status(398600) == oms.UNKNOWN_RUN  # 2nd: fault fires
    # 3rd: fault exhausted -- running=True can only come from the real,
    # non-exception path (the swallow fallback is always False).
    assert oms.run_status(398600).running is True


def test_unlimited_times_never_clears():
    omsapi.set_failure("connection_error", times=None)
    for _ in range(4):
        assert oms.run_status(398600) == oms.UNKNOWN_RUN


def test_run_scoping_only_affects_the_matching_run_number():
    now = datetime.now(timezone.utc)
    omsapi.configure_runs(
        [
            make_run(398600, start_time=now - timedelta(hours=1), end_time=None),
            make_run(398601, start_time=now - timedelta(hours=1), end_time=None),
        ]
    )
    omsapi.set_failure("connection_error", run=398600)

    assert oms.run_status(398601).running is True  # different run: unaffected
    assert oms.run_status(398600).running is False  # scoped run: fault fires


# --- file-based fault path (the live scenario-player's cross-process route) ----------


def test_file_based_fault_is_consumed_like_the_in_memory_one(monkeypatch, tmp_path):
    """scenario_player.py runs in another OS process, so it arms faults in
    $NGT_FAULTS_DIR/oms.json (seed.py's arm_fault()), which the stub re-reads on every query."""
    faults_file = tmp_path / "oms.json"
    ngt_faults.atomic_write_json(
        faults_file, [{"mode": "connection_error", "times_remaining": 1, "run": 398600}]
    )
    monkeypatch.setenv("NGT_FAULTS_DIR", str(tmp_path))

    assert oms.run_status(398600).running is False

    assert json.loads(faults_file.read_text(encoding="utf-8")) == []  # single-shot: consumed and removed

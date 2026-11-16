#!/usr/bin/env python3
"""
Helper for whatever drives the scratch demo environment: patches calibrationYAML
into it, and seeds/updates the fake OMS run data + fake "EOS" RAW files that
drive a live calibration workflow.

The one-shot CLI verbs below (seed-run/add-ls/end-run/list-runs) are also
exposed as plain importable functions (seed_run/add_ls/end_run) -- that's what
scenario-player/scenario_player.py calls directly to play back a timed sequence of runs/
lumisections instead of firing single commands by hand. Both ways of driving
this file are engine-agnostic: neither knows or cares whether anything is
watching $NGT_DEV_HOME.

All state lives under $NGT_DEV_HOME (default ./demo-env, a gitignored directory
inside this repo) -- delete it any time to reset the demo.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

import faults as ngt_faults  # scenario-player/faults.py, a sibling module

REPO_DIR = Path(__file__).resolve().parent.parent
NGT_DEV_HOME = Path(os.environ.get("NGT_DEV_HOME", str(REPO_DIR / "demo-env")))
OMS_RUNS_FILE = NGT_DEV_HOME / "oms_runs.json"
CALIB_YAML_DIR = NGT_DEV_HOME / "calibrationYAML"
FAULTS_DIR = NGT_DEV_HOME / "faults"
CALIBRATIONS = ("SiStripBad", "EcalPedestals", "BeamSpot")

# The step library's give-up timers (optional calibrationYAML keys, see step2.DEFAULT_MAX_LATCH_TIME_HOURS
# and step{3,4}.DEFAULT_TIMEOUT_SECONDS) default to production hours; a scenario must not wait those
# out for a calibration that never gets files. Overridable for one that tests the give-up path itself.
FAST_MAX_LATCH_TIME_HOURS = float(os.environ.get("NGT_TEST_MAX_LATCH_TIME_HOURS", 0.25))  # 15 min
FAST_STEP_TIMEOUT_SECONDS = float(os.environ.get("NGT_TEST_STEP_TIMEOUT_SECONDS", 900))  # 15 min


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _run_str(run_number):
    s = str(run_number)
    return f"{s[:3]}/{s[3:]}" if len(s) == 6 else s


def _load_runs():
    if OMS_RUNS_FILE.exists():
        return json.loads(OMS_RUNS_FILE.read_text(encoding="utf-8"))
    return []


def _save_runs(runs):
    OMS_RUNS_FILE.write_text(json.dumps(runs, indent=2), encoding="utf-8")


def last_run():
    """The highest run number this $NGT_DEV_HOME has seen, in the fake OMS or as a run directory a loop made under
    data/: what scenario_player.py --auto-numbering plays after. None in a fresh one."""
    runs = {int(run["run_number"]) for run in _load_runs()}
    runs |= {int(path.name[3:]) for path in (NGT_DEV_HOME / "data").glob("*/run*") if path.name[3:].isdigit()}
    return max(runs, default=None)


def _eos_dir(calibration):
    calib_yaml = yaml.safe_load((CALIB_YAML_DIR / f"{calibration}.yaml").read_text(encoding="utf-8"))
    return Path(calib_yaml["file_in_path"])


def _run_eos_dir(calibration, run_number):
    return _eos_dir(calibration) / _run_str(run_number) / "00000"


def parse_ls(value):
    """A lumisection, 51, or the inclusive range a file holding several covers, "1246-1259", as (first, last)."""
    if isinstance(value, int) and not isinstance(value, bool):
        first, last = value, value
    else:
        bounds = str(value).replace(" ", "").split("-")
        if len(bounds) != 2 or not all(b.isdigit() for b in bounds):
            raise ValueError(f"a lumisection is a number or a range like 1246-1259, got {value!r}")
        first, last = int(bounds[0]), int(bounds[1])
    if not 0 < first <= last:
        raise ValueError(f"a lumisection range runs from a positive first to a last no smaller, got {value!r}")
    return first, last


def _ls_name(run_number, ls_number, last=None):
    """How a raw file is named, so that bin/edmFileUtil and fake_conddb.py read its run and lumisections from it:
    run<RUN>_ls<LS>, or run<RUN>_ls<FIRST>-<LAST> for a file holding several."""
    span = f"{ls_number:04d}" if last in (None, ls_number) else f"{ls_number:04d}-{last:04d}"
    return f"run{run_number}_ls{span}"


def _touch_ls_file(eos_dir, run_number, ls_number, last=None):
    path = eos_dir / f"{_ls_name(run_number, ls_number, last)}.root"
    path.write_bytes(b"(FAKE) raw data placeholder -- see scenario-player/bin/edmFileUtil\n")
    return path


def _stage_file(eos_dir, run_number, ls_number, source, last=None):
    """A real file as one of the run's: a link to it, named so that bin/edmFileUtil reads the run and LS from it."""
    source = Path(source).resolve()
    path = eos_dir / f"{_ls_name(run_number, ls_number, last)}_{source.name}"
    if path.is_symlink() or path.exists():
        path.unlink()
    path.symlink_to(source)
    return path


def _deep_merge(base, changes):
    for key, value in changes.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def apply_calibration_config(overrides):
    """Merge a scenario's calibration_config: into the scratch calibrationYAML copies (maps merge, anything else
    replaces), until the next reset copies the repo's again. The loops re-read them every cycle."""
    for calibration, changes in overrides.items():
        if calibration not in CALIBRATIONS or not isinstance(changes, dict):
            raise ValueError(f"calibration_config: expected {list(CALIBRATIONS)} mapped to settings, got {calibration!r}")
        path = CALIB_YAML_DIR / f"{calibration}.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        path.write_text(yaml.safe_dump(_deep_merge(data, changes), sort_keys=False), encoding="utf-8")


def cmd_setup(_args):
    CALIB_YAML_DIR.mkdir(parents=True, exist_ok=True)
    for calib in CALIBRATIONS:
        src = REPO_DIR / "calibrationYAML" / f"{calib}.yaml"
        data = yaml.safe_load(src.read_text(encoding="utf-8"))
        data["file_in_path"] = str(NGT_DEV_HOME / "eos" / calib) + "/"
        data["step_4_config"]["cmssw_base_path"] = str(NGT_DEV_HOME / "cmssw_home") + "/"
        data["step_2_config"]["maxLatchTimeHours"] = FAST_MAX_LATCH_TIME_HOURS
        data["step_3_config"]["timeoutSeconds"] = FAST_STEP_TIMEOUT_SECONDS
        data["step_4_config"]["timeoutSeconds"] = FAST_STEP_TIMEOUT_SECONDS
        (CALIB_YAML_DIR / f"{calib}.yaml").write_text(
            yaml.safe_dump(data, sort_keys=False), encoding="utf-8"
        )
        (NGT_DEV_HOME / "eos" / calib).mkdir(parents=True, exist_ok=True)
        print(f"Patched {calib}.yaml -> file_in_path={data['file_in_path']}")

    if not OMS_RUNS_FILE.exists():
        _save_runs([])
        print(f"Initialized {OMS_RUNS_FILE}")


def seed_run(calibration, run, minutes_ago=2, ls=None):
    """Latch a new live run onto the fake OMS, optionally with LS files already
    present. Library form of the `seed-run` CLI verb -- see cmd_seed_run."""
    ls = ls or []
    runs = [r for r in _load_runs() if r["run_number"] != run]
    start_time = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    runs.append(
        {
            "run_number": run,
            "fill_type_runtime": "PROTONS",
            "l1_hlt_mode": "collisions2026",
            "stable_beam": True,
            "start_time": _iso(start_time),
            "end_time": None,
            "last_lumisection_number": max(ls) if ls else 0,
        }
    )
    _save_runs(runs)

    eos_dir = _run_eos_dir(calibration, run)
    eos_dir.mkdir(parents=True, exist_ok=True)
    for one_ls in ls:
        _touch_ls_file(eos_dir, run, one_ls)
    return eos_dir


def add_ls(calibration, run, ls, source=None, last=None):
    """Drop one more fake RAW LS file for an already-seeded run -- or, given `source`, a real file
    standing for it. With `last`, the file holds lumisections `ls` to `last`, as a real one often
    does. Library form of the `add-ls` CLI verb -- see cmd_add_ls. Raises ValueError if `run`
    hasn't been seeded yet."""
    runs = _load_runs()
    if not any(r["run_number"] == run for r in runs):
        raise ValueError(f"No such run {run} in {OMS_RUNS_FILE} -- run seed-run first")
    for r in runs:
        if r["run_number"] == run:
            r["last_lumisection_number"] = max(r.get("last_lumisection_number", 0), ls if last is None else last)
    _save_runs(runs)

    eos_dir = _run_eos_dir(calibration, run)
    eos_dir.mkdir(parents=True, exist_ok=True)
    if source:
        return _stage_file(eos_dir, run, ls, source, last)
    return _touch_ls_file(eos_dir, run, ls, last)


def end_run(run):
    """Mark a run as ended in the fake OMS (sets end_time to now). Library
    form of the `end-run` CLI verb -- see cmd_end_run. Raises ValueError if
    `run` hasn't been seeded yet."""
    runs = _load_runs()
    if not any(r["run_number"] == run for r in runs):
        raise ValueError(f"No such run {run} in {OMS_RUNS_FILE}")
    for r in runs:
        if r["run_number"] == run:
            r["end_time"] = _iso(datetime.now(timezone.utc))
    _save_runs(runs)


def _fault_file(target):
    return FAULTS_DIR / f"{target}.json"


def _armed(target):
    path = _fault_file(target)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def arm_fault(spec):
    """Append a FaultSpec to $NGT_DEV_HOME/faults/<target>.json -- a file, since the
    fakes that consume it run in the loops' processes, not this one."""
    FAULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = _fault_file(spec.target)
    with ngt_faults.locked_json_file(path):
        entries = _armed(spec.target)
        entries.append(ngt_faults.fault_spec_to_entry(spec))
        ngt_faults.atomic_write_json(path, entries)
    return entries[-1]


def cmd_seed_run(args):
    eos_dir = seed_run(args.calibration, args.run, minutes_ago=args.minutes_ago, ls=args.ls)
    print(f"Seeded live run {args.run} for {args.calibration}")
    print(f"EOS dir: {eos_dir}" + (f" ({len(args.ls)} LS file(s) seeded)" if args.ls else " (no LS files yet)"))


def cmd_add_ls(args):
    first, last = args.ls
    try:
        path = add_ls(args.calibration, args.run, first, source=args.file, last=last if last != first else None)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    print(f"Added LS {first if last == first else f'{first}-{last}'} for run {args.run}: {path}")


def _ls_arg(value):
    try:
        return parse_ls(int(value) if value.isdigit() else value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def cmd_end_run(args):
    try:
        end_run(args.run)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    print(f"Ended run {args.run} (Step 2 will finalize it once file-availability catches up)")


def cmd_list_runs(_args):
    runs = _load_runs()
    if not runs:
        print(f"(no runs seeded in {OMS_RUNS_FILE})")
    for r in runs:
        print(json.dumps(r))


def cmd_arm_fault(args):
    raw = {key: getattr(args, key) for key in ("target", "mode", "status", "exit_code", "calibration", "run", "step")}
    raw["times"] = int(args.times) if args.times.isdigit() else args.times
    try:
        entry = arm_fault(ngt_faults.parse_fault_spec(raw))
    except ngt_faults.FaultSpecError as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
    print(f"Armed fault on {args.target}: {json.dumps(entry)}")


def cmd_list_faults(args):
    lines = [f"{t}: {json.dumps(e)}" for t in ([args.target] if args.target else ngt_faults.TARGETS) for e in _armed(t)]
    print("\n".join(lines) if lines else f"(no faults armed in {FAULTS_DIR})")


def cmd_clear_faults(args):
    for target in [args.target] if args.target else ngt_faults.TARGETS:
        _fault_file(target).unlink(missing_ok=True)
    print(f"Cleared fault(s) for {args.target or 'all targets'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Patch calibrationYAML into the scratch demo environment").set_defaults(
        func=cmd_setup
    )

    p_seed = sub.add_parser("seed-run", help="Latch a new live run onto the fake OMS, optionally with LS files")
    p_seed.add_argument("--calibration", required=True, choices=CALIBRATIONS)
    p_seed.add_argument("--run", required=True, type=int)
    p_seed.add_argument("--minutes-ago", type=int, default=2, help="run start time, minutes in the past")
    p_seed.add_argument("--ls", type=int, nargs="*", default=[], help="lumisection numbers to seed immediately")
    p_seed.set_defaults(func=cmd_seed_run)

    p_add = sub.add_parser("add-ls", help="Drop one more fake RAW LS file for an already-seeded run")
    p_add.add_argument("--calibration", required=True, choices=CALIBRATIONS)
    p_add.add_argument("--run", required=True, type=int)
    p_add.add_argument("--ls", required=True, type=_ls_arg, help="a lumisection, or the range one file holds: 1246-1259")
    p_add.add_argument("--file", help="a real file to stand for this LS (linked, not copied), instead of a placeholder")
    p_add.set_defaults(func=cmd_add_ls)

    p_end = sub.add_parser("end-run", help="Mark a run as ended in the fake OMS (sets end_time to now)")
    p_end.add_argument("--run", required=True, type=int)
    p_end.set_defaults(func=cmd_end_run)

    sub.add_parser("list-runs", help="Print all runs currently seeded in the fake OMS").set_defaults(
        func=cmd_list_runs
    )

    p_fault = sub.add_parser(
        "arm-fault", help="Arm a simulated OMS/cmsRun/upload_conditions.py failure (see faults.py)"
    )
    p_fault.add_argument("--target", required=True, choices=ngt_faults.TARGETS)
    p_fault.add_argument("--mode", required=True, help="e.g. connection_error/timeout/http_error/malformed_json (oms), exit_code (cmsrun/upload_conditions) or no_payload (cmsrun, step4)")
    p_fault.add_argument("--status", type=int, help="HTTP status >= 400, required for --mode http_error")
    p_fault.add_argument("--exit-code", type=int, dest="exit_code", help="nonzero exit code, cmsrun/upload_conditions (default: 1)")
    p_fault.add_argument("--calibration", choices=CALIBRATIONS, help="optional scope, cmsrun/upload_conditions")
    p_fault.add_argument("--run", type=int, help="optional further scope")
    p_fault.add_argument("--step", choices=ngt_faults.STEPS, help="optional, cmsrun only")
    p_fault.add_argument("--times", default="1", help="positive integer, or 'unlimited' (default: 1)")
    p_fault.set_defaults(func=cmd_arm_fault)

    p_list_faults = sub.add_parser("list-faults", help="Print all currently-armed faults")
    p_list_faults.add_argument("--target", choices=ngt_faults.TARGETS, help="limit to one target (default: all)")
    p_list_faults.set_defaults(func=cmd_list_faults)

    p_clear_faults = sub.add_parser("clear-faults", help="Remove armed fault(s) without resetting run/EOS state")
    p_clear_faults.add_argument("--target", choices=ngt_faults.TARGETS, help="limit to one target (default: all)")
    p_clear_faults.set_defaults(func=cmd_clear_faults)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

"""
Tests for scenario-player/scenario_player.py -- the timed, engine-agnostic run/lumisection
playback tool (see scenario-player/scenarios/*.yaml for example scenario files). These
tests never touch $NGT_DEV_HOME or the filesystem: scenario-player/seed.py's actual
seed_run/add_ls/end_run are monkeypatched out so we can assert purely on
event ordering/timing and on what scenario_player would have called.
"""
import os
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIO_PLAYER_DIR = REPO_ROOT / "scenario-player"
if str(SCENARIO_PLAYER_DIR) not in sys.path:
    sys.path.insert(0, str(SCENARIO_PLAYER_DIR))

import fake_conddb  # noqa: E402
import scenario_player  # noqa: E402


@pytest.fixture(autouse=True)
def scratch_dev_home(tmp_path, monkeypatch):
    """main() reads the ledger under $NGT_DEV_HOME."""
    monkeypatch.setenv("NGT_DEV_HOME", str(tmp_path))


def _record_seed_calls(monkeypatch):
    """Replace scenario-player/seed.py's three entry points with recorders; returns the
    list they append to, so a test can assert purely on what would have been called."""
    calls = []
    for name in ("seed_run", "add_ls", "end_run"):
        monkeypatch.setattr(
            scenario_player.seed, name, lambda *a, _name=name, **kw: calls.append((_name, a, kw))
        )
    return calls


def test_build_timeline_single_run_orders_events_by_cumulative_delay():
    scenario = {
        "runs": [
            {
                "calibrations": ["EcalPedestals"],
                "run": 398600,
                "start_offset": 5,
                "lumisections": [
                    {"ls": 51, "after": 0},
                    {"ls": 52, "after": 20},
                ],
                "end_after": 30,
            }
        ]
    }
    events = scenario_player.build_timeline(scenario)
    kinds_and_times = [(e.kind, e.at, e.ls) for e in events]
    assert kinds_and_times == [
        ("start_run", 5, None),
        ("add_ls", 5, 51),   # after=0 -> same timestamp as start
        ("add_ls", 25, 52),  # 5 + 0 + 20
        ("end_run", 55, None),  # 25 + 30
    ]
    assert all(e.calibration == "EcalPedestals" and e.run == 398600 for e in events)


def test_build_timeline_merges_sequential_runs_by_absolute_time():
    # Runs must not overlap (see test_build_timeline_rejects_overlapping_runs)
    # -- this covers that multiple, non-overlapping run specs still merge
    # into one correctly-ordered global timeline.
    scenario = {
        "runs": [
            {"calibrations": ["SiStripBad"], "run": 1, "start_offset": 0, "end_after": 10},
            {"calibrations": ["SiStripBad"], "run": 2, "start_offset": 20, "end_after": 5},
        ]
    }
    events = scenario_player.build_timeline(scenario)
    assert [(e.run, e.kind, e.at) for e in events] == [
        (1, "start_run", 0),
        (1, "end_run", 10),
        (2, "start_run", 20),
        (2, "end_run", 25),
    ]


def test_build_timeline_rejects_overlapping_runs():
    # Only one run can be active at a time; concurrent calibrations on the
    # same run go under one run's 'calibrations' list instead (see the next
    # test).
    scenario = {
        "runs": [
            {"calibrations": ["SiStripBad"], "run": 1, "start_offset": 0, "end_after": 100},
            {"calibrations": ["EcalPedestals"], "run": 2, "start_offset": 10, "end_after": 5},
        ]
    }
    with pytest.raises(ValueError, match="overlapping"):
        scenario_player.build_timeline(scenario)


def test_build_timeline_one_run_multiple_calibrations_shares_one_run_number():
    scenario = {
        "runs": [
            {
                "calibrations": ["EcalPedestals", "SiStripBad"],
                "run": 500,
                "start_offset": 0,
                "lumisections": [{"ls": 1, "after": 0}],
                "end_after": 5,
            }
        ]
    }
    events = scenario_player.build_timeline(scenario)
    assert all(e.run == 500 for e in events)
    start_calibrations = {e.calibration for e in events if e.kind == "start_run"}
    add_ls_calibrations = {e.calibration for e in events if e.kind == "add_ls"}
    end_events = [e for e in events if e.kind == "end_run"]
    assert start_calibrations == {"EcalPedestals", "SiStripBad"}
    assert add_ls_calibrations == {"EcalPedestals", "SiStripBad"}
    # end-run isn't calibration-specific (scenario-player/seed.py's end_run takes no
    # calibration argument -- it flips one shared OMS record) -- fired once
    # per run spec, not once per listed calibration.
    assert len(end_events) == 1


def test_build_timeline_rejects_missing_calibrations():
    with pytest.raises(ValueError, match="calibrations"):
        scenario_player.build_timeline({"runs": [{"run": 1, "end_after": 1}]})


def test_build_timeline_rejects_bare_string_calibrations():
    with pytest.raises(ValueError, match="calibrations"):
        scenario_player.build_timeline({"runs": [{"calibrations": "EcalPedestals", "run": 1, "end_after": 1}]})


def test_build_timeline_empty_scenario_returns_no_events():
    assert scenario_player.build_timeline({"runs": []}) == []
    assert scenario_player.build_timeline({}) == []


def test_dry_run_prints_timeline_without_firing_events(monkeypatch):
    calls = _record_seed_calls(monkeypatch)

    events = scenario_player.build_timeline(
        {"runs": [{"calibrations": ["BeamSpot"], "run": 7, "lumisections": [{"ls": 1, "after": 0}], "end_after": 1}]}
    )
    lines = []
    scenario_player.show_timeline(events, log=lines.append)

    assert calls == []  # dry-run must not touch the fake OMS/EOS state at all
    assert len(lines) == len(events) == 3
    assert "seed-run" in lines[0]
    assert "add-ls" in lines[1]
    assert "end-run" in lines[2]


def test_play_fires_events_in_order_with_expected_arguments(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    # Real playback would sleep between events; skip that entirely so the test
    # is instant and deterministic -- ordering/arguments are what's under test.
    monkeypatch.setattr(scenario_player.time, "sleep", lambda _seconds: None)

    scenario = {
        "runs": [
            {
                "calibrations": ["EcalPedestals"],
                "run": 398600,
                "minutes_ago": 3,
                "lumisections": [{"ls": 51, "after": 0}, {"ls": 52, "after": 20}],
                "end_after": 10,
            }
        ]
    }
    events = scenario_player.build_timeline(scenario)
    scenario_player.play(events, speed=1.0, log=lambda _msg: None)

    assert calls == [
        ("seed_run", ("EcalPedestals", 398600), {"minutes_ago": 3.0, "ls": []}),
        ("add_ls", ("EcalPedestals", 398600, 51), {"source": None, "last": None}),
        ("add_ls", ("EcalPedestals", 398600, 52), {"source": None, "last": None}),
        ("end_run", (398600,), {}),
    ]


@pytest.mark.parametrize(
    "ls, first, last, shown",
    [(51, 51, None, "--ls 51"), ("1246-1259", 1246, 1259, "--ls 1246-1259"), ("7 - 7", 7, None, "--ls 7")],
)
def test_an_entry_is_one_file_holding_one_lumisection_or_a_range(monkeypatch, ls, first, last, shown):
    calls = _record_seed_calls(monkeypatch)
    monkeypatch.setattr(scenario_player.time, "sleep", lambda _seconds: None)
    spec = {"calibrations": ["EcalPedestals"], "run": 403634, "end_after": 1, "lumisections": [{"ls": ls, "after": 0}]}

    events = scenario_player.build_timeline({"runs": [spec]})
    scenario_player.play(events, log=lambda _msg: None)

    assert ("add_ls", ("EcalPedestals", 403634, first), {"source": None, "last": last}) in calls
    assert next(e for e in events if e.kind == "add_ls").describe().endswith(shown)


@pytest.mark.parametrize("ls", ["1259-1246", "0", 0, "1246-", "LS1246", None, "1-2-3", True])
def test_an_entry_names_its_lumisections_plainly(ls):
    spec = {"calibrations": ["EcalPedestals"], "run": 403634, "lumisections": [{"ls": ls, "after": 0}]}
    with pytest.raises(ValueError, match="run 403634: a lumisection"):
        scenario_player.build_timeline({"runs": [spec]})


def test_a_lumisection_can_be_a_real_file_which_must_exist(monkeypatch, tmp_path):
    calls = _record_seed_calls(monkeypatch)
    monkeypatch.setattr(scenario_player.time, "sleep", lambda _seconds: None)
    real = tmp_path / "370f0750.root"
    real.write_bytes(b"real RAW, say")
    monkeypatch.setenv("NGT_TEST_INPUTS", str(tmp_path))
    spec = {"calibrations": ["EcalPedestals"], "run": 403634, "end_after": 1,
            "lumisections": [{"ls": 1246, "after": 0, "file": "$NGT_TEST_INPUTS/370f0750.root"}]}

    events = scenario_player.build_timeline({"runs": [spec]})
    scenario_player.play(events, log=lambda _msg: None)

    assert ("add_ls", ("EcalPedestals", 403634, 1246), {"source": str(real), "last": None}) in calls
    assert "--file " + str(real) in next(e for e in events if e.kind == "add_ls").describe()
    spec["lumisections"][0]["file"] = str(tmp_path / "not-here.root")
    with pytest.raises(ValueError, match="doesn't exist here"):
        scenario_player.build_timeline({"runs": [spec]})


def test_staging_a_real_file_links_it_under_a_name_edmfileutil_reads(monkeypatch, tmp_path):
    import seed  # scenario-player/seed.py, with its paths pointed at tmp_path

    monkeypatch.setattr(seed, "OMS_RUNS_FILE", tmp_path / "oms_runs.json")
    monkeypatch.setattr(seed, "_eos_dir", lambda calibration: tmp_path / "eos" / calibration)
    real = tmp_path / "inputs" / "370f0750.root"
    real.parent.mkdir()
    real.write_bytes(b"real RAW, say")

    seed.seed_run("EcalPedestals", 403634)
    staged = seed.add_ls("EcalPedestals", 403634, 1246, source=real)

    assert staged.name == "run403634_ls1246_370f0750.root" and staged.is_symlink()
    assert staged.resolve() == real.resolve() and staged.read_bytes() == b"real RAW, say"
    assert fake_conddb.lumisections_of_input(staged) == {1246}

    # A file holding several, as this one does: the name gives the range, and OMS's last LS is its last.
    staged = seed.add_ls("EcalPedestals", 403634, 1246, source=real, last=1259)
    assert staged.name == "run403634_ls1246-1259_370f0750.root"
    assert fake_conddb.lumisections_of_input(staged) == set(range(1246, 1260))
    assert seed._load_runs()[0]["last_lumisection_number"] == 1259
    placeholder = seed.add_ls("EcalPedestals", 403634, 1260, last=1262)
    assert placeholder.name == "run403634_ls1260-1262.root"
    assert fake_conddb.lumisections_of_input(placeholder) == {1260, 1261, 1262}


def test_calibration_config_merges_into_the_scratch_copy_until_a_reset(monkeypatch, tmp_path):
    import seed

    monkeypatch.setattr(seed, "CALIB_YAML_DIR", tmp_path)
    (tmp_path / "EcalPedestals.yaml").write_text(
        yaml.safe_dump({"step_4_config": {"timeoutSeconds": 900, "cms_driver": {"python_config_mods": ["a"]}}}),
        encoding="utf-8",
    )
    overrides = scenario_player.calibration_config_of(
        {"calibration_config": {"EcalPedestals": {"step_4_config": {"cms_driver": {"python_config_mods": ["a", "b"]}}}}}
    )
    seed.apply_calibration_config(overrides)

    merged = yaml.safe_load((tmp_path / "EcalPedestals.yaml").read_text(encoding="utf-8"))
    assert merged == {"step_4_config": {"timeoutSeconds": 900, "cms_driver": {"python_config_mods": ["a", "b"]}}}
    for bad in ({"Nonsense": {}}, {"EcalPedestals": ["not", "a", "map"]}, ["a list"]):
        with pytest.raises(ValueError, match="calibration_config"):
            scenario_player.calibration_config_of({"calibration_config": bad})


def test_real_cmssw_scenarios_are_complete_but_for_their_input_files(monkeypatch, tmp_path):
    """scenarios/real-cmssw/ needs a real file and a deployment running CMSSW, so the other scenario tests skip it:
    played here with a stand-in file."""
    import expectations as ngt_expectations

    stand_in = tmp_path / "stand-in.root"
    stand_in.write_bytes(b"")
    paths = sorted((SCENARIO_PLAYER_DIR / "scenarios" / "real-cmssw").glob("*.yaml"))
    assert paths
    for path in paths:
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        for spec in scenario["runs"]:
            for ls_spec in spec["lumisections"]:
                assert ls_spec.get("file"), f"{path.name}: a real-CMSSW scenario plays real files"
                ls_spec["file"] = str(stand_in)
        assert scenario_player.build_timeline(scenario)
        scenario_player.calibration_config_of(scenario)
        assert ngt_expectations.parse_expectations(scenario["expect"]).payloads
        assert scenario_player.dependencies_of(scenario) == {"cmssw": "real"}, f"{path.name}: say so, or it plays on fakes"


def test_a_scenario_plays_only_where_its_dependencies_are_what_it_needs(monkeypatch):
    fake, real = {"runs": []}, {"dependencies": {"cmssw": "real"}, "runs": []}
    assert scenario_player.dependencies_of(fake) == {"cmssw": "fake"}, "fake unless the scenario says"

    scenario_player.check_dependencies(fake, real_here=set())
    scenario_player.check_dependencies(real, real_here={"cmssw"})
    with pytest.raises(ValueError, match="needs cmssw real, and this deployment's is fake"):
        scenario_player.check_dependencies(real, real_here=set())
    monkeypatch.setenv("NGT_REAL_DEPENDENCIES", "cmssw")
    with pytest.raises(ValueError, match=r"needs cmssw fake, and this deployment's is real \(NGT_REAL_DEPENDENCIES=cmssw\)"):
        scenario_player.check_dependencies(fake)


@pytest.mark.parametrize(
    "dependencies, match",
    [({"oms": "real"}, "only"), ({"inputs": "real"}, "file:"), ({"cmssw": True}, "real or fake"), (["cmssw"], "a map")],
)
def test_a_scenario_names_only_what_can_be_real(dependencies, match):
    with pytest.raises(ValueError, match=match):
        scenario_player.dependencies_of({"dependencies": dependencies})


def test_every_other_scenario_plays_on_fakes():
    for path in sorted((SCENARIO_PLAYER_DIR / "scenarios").glob("*.yaml")):
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        scenario_player.check_dependencies(scenario, real_here=set())


def test_play_fires_one_seed_run_and_add_ls_per_calibration_but_one_end_run(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    monkeypatch.setattr(scenario_player.time, "sleep", lambda _seconds: None)

    scenario = {
        "runs": [
            {
                "calibrations": ["EcalPedestals", "SiStripBad"],
                "run": 500,
                "lumisections": [{"ls": 1, "after": 0}],
                "end_after": 5,
            }
        ]
    }
    events = scenario_player.build_timeline(scenario)
    scenario_player.play(events, log=lambda _msg: None)

    seed_run_calls = [c for c in calls if c[0] == "seed_run"]
    add_ls_calls = [c for c in calls if c[0] == "add_ls"]
    end_run_calls = [c for c in calls if c[0] == "end_run"]
    assert {c[1][0] for c in seed_run_calls} == {"EcalPedestals", "SiStripBad"}
    assert {c[1][0] for c in add_ls_calls} == {"EcalPedestals", "SiStripBad"}
    assert end_run_calls == [("end_run", (500,), {})]  # exactly one, calibration-agnostic


def _three_instant_scenario(calibrations=("BeamSpot",)):
    """One run whose events land at three distinct offsets: +0s (start_run plus LS 1),
    +5s (LS 2), +10s (end_run)."""
    return {
        "runs": [
            {
                "calibrations": list(calibrations),
                "run": 7,
                "lumisections": [{"ls": 1, "after": 0}, {"ls": 2, "after": 5}],
                "end_after": 5,
            }
        ]
    }


def test_interactive_waits_for_confirmation_instead_of_sleeping(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    sleeps = []
    monkeypatch.setattr(scenario_player.time, "sleep", sleeps.append)
    prompts = []

    events = scenario_player.build_timeline(_three_instant_scenario())
    scenario_player.play(events, log=lambda _msg: None, prompt=prompts.append)

    # The scenario's delays are *replaced* by the confirmations, not waited out as well.
    assert sleeps == []
    assert len(prompts) == 3
    assert [c[0] for c in calls] == ["seed_run", "add_ls", "add_ls", "end_run"]


def test_interactive_asks_once_per_scheduled_instant_not_once_per_calibration(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    prompts = []

    # Two calibrations on one run: 7 events (2 seed-run, 4 add-ls, 1 end-run) but still
    # only the same 3 offsets, so one keypress each rather than one per event.
    events = scenario_player.build_timeline(_three_instant_scenario(["EcalPedestals", "SiStripBad"]))
    scenario_player.play(events, log=lambda _msg: None, prompt=prompts.append)

    assert len(events) == 7
    assert len(prompts) == 3
    assert "seed-run --calibration EcalPedestals --run 7" in prompts[0]
    assert "seed-run --calibration SiStripBad --run 7" in prompts[0]
    assert len(calls) == 7


def test_interactive_prompt_names_the_next_events_and_counts_the_steps(monkeypatch):
    _record_seed_calls(monkeypatch)
    prompts = []

    events = scenario_player.build_timeline(_three_instant_scenario())
    scenario_player.play(events, log=lambda _msg: None, prompt=prompts.append)

    assert prompts[0].startswith("[1/3] next, scheduled +0.0s -- 2 event(s):")
    assert "seed-run --calibration BeamSpot --run 7" in prompts[0]
    assert "add-ls --calibration BeamSpot --run 7 --ls 1" in prompts[0]
    assert prompts[2].startswith("[3/3] next, scheduled +10.0s -- 1 event(s):")
    assert "end-run --run 7" in prompts[2]
    # The prompt is the last line, so whatever is asked is what the terminal shows last.
    assert prompts[2].endswith(">>> Press Enter to fire (Ctrl-C to stop here)... ")


def test_interactive_fires_nothing_before_its_own_confirmation(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    fired_so_far = []

    events = scenario_player.build_timeline(_three_instant_scenario())
    scenario_player.play(
        events, log=lambda _msg: None, prompt=lambda _text: fired_so_far.append(len(calls))
    )

    # Instants of 2, 1 and 1 events: nothing may be fired ahead of its own keypress.
    assert fired_so_far == [0, 2, 3]
    assert len(calls) == 4


@pytest.mark.parametrize("failure", [EOFError, KeyboardInterrupt])
def test_interactive_lets_prompt_failures_reach_the_caller(monkeypatch, failure):
    calls = _record_seed_calls(monkeypatch)
    asked = []

    def prompt(text):
        asked.append(text)
        if len(asked) == 2:
            raise failure()

    events = scenario_player.build_timeline(_three_instant_scenario())
    # play() holds no policy on either of these -- main() decides what a Ctrl-C or a
    # closed stdin means, and whether it's worth an exit code.
    with pytest.raises(failure):
        scenario_player.play(events, log=lambda _msg: None, prompt=prompt)

    assert [c[0] for c in calls] == ["seed_run", "add_ls"]  # only the first instant's events


def test_timed_playback_sleeps_and_never_prompts(monkeypatch):
    calls = _record_seed_calls(monkeypatch)
    sleeps = []
    monkeypatch.setattr(scenario_player.time, "sleep", sleeps.append)

    events = scenario_player.build_timeline(_three_instant_scenario())
    scenario_player.play(events, log=lambda _msg: None)

    # Three instants, the first of them at +0.0s -- so only the latter two actually wait.
    assert len(sleeps) == 2
    assert len(calls) == 4


@pytest.mark.parametrize(
    "flags, expected_error",
    [
        (["--interactive", "--dry-run"], "mutually exclusive"),
        (["--interactive", "--speed", "5"], "--speed has no meaning"),
        (["--speed", "0"], "must be positive"),
        (["--monitor", "--dry-run"], "--monitor has no meaning"),
    ],
)
def test_main_rejects_contradictory_flag_combinations(monkeypatch, capsys, flags, expected_error):
    # The scenario path deliberately doesn't exist: these combinations have to be rejected
    # before the file is ever read, so the error is about the flags and nothing else.
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", "does-not-exist.yaml", *flags])

    with pytest.raises(SystemExit) as exit_info:
        scenario_player.main()

    assert exit_info.value.code == 2
    assert expected_error in capsys.readouterr().err


def _write_scenario(tmp_path, scenario):
    """A scenario file on disk -- main() takes a path, not a parsed dict."""
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump(scenario, sort_keys=False), encoding="utf-8")
    return path


def test_only_list_calibrations_prints_the_sorted_union_one_per_line(monkeypatch, capsys, tmp_path):
    calls = _record_seed_calls(monkeypatch)
    scenario = _write_scenario(
        tmp_path,
        {
            "runs": [
                {"calibrations": ["BeamSpot", "EcalPedestals"], "run": 1, "end_after": 10},
                {"calibrations": ["EcalPedestals"], "run": 2, "start_offset": 20, "end_after": 5},
            ]
        },
    )
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--only-list-calibrations"])

    assert scenario_player.main() is None

    # Sorted, deduplicated across runs, one name per line and nothing else on stdout:
    # live_demo.sh loops over this output.
    assert capsys.readouterr().out.splitlines() == ["BeamSpot", "EcalPedestals"]
    assert calls == []  # listing is not playing -- it must never fire an event


def test_only_list_calibrations_prints_nothing_for_a_scenario_with_no_runs(monkeypatch, capsys, tmp_path):
    scenario = _write_scenario(tmp_path, {"runs": []})
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--only-list-calibrations"])

    assert scenario_player.main() is None
    # Not even the "(scenario has no runs -- nothing to play)" message that plain
    # playback prints: a caller looping over this output would take that line for a
    # calibration name.
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "ignored_flags",
    [
        ["--interactive", "--dry-run"],
        ["--interactive", "--speed", "5"],
        ["--monitor", "--dry-run"],
        ["--speed", "0"],
    ],
)
def test_only_list_calibrations_ignores_every_other_flag(monkeypatch, capsys, tmp_path, ignored_flags):
    # Each of these is a usage error when playing (see the test above) -- alongside
    # --only-list-calibrations they are simply ignored, which is what lets live_demo.sh
    # append the flag to a command line it already has instead of working out which
    # argument is the scenario path. Also pins that the flag is handled *above* main()'s
    # validation block: move it below and every case here raises SystemExit.
    calls = _record_seed_calls(monkeypatch)
    scenario = _write_scenario(
        tmp_path, {"runs": [{"calibrations": ["SiStripBad"], "run": 1, "end_after": 1}]}
    )
    monkeypatch.setattr(
        sys, "argv", ["scenario_player.py", str(scenario), *ignored_flags, "--only-list-calibrations"]
    )

    assert scenario_player.main() is None
    assert capsys.readouterr().out.splitlines() == ["SiStripBad"]
    assert calls == []


def test_main_refuses_a_scenario_this_deployment_runs_otherwise_but_still_shows_it(monkeypatch, capsys, tmp_path):
    calls = _record_seed_calls(monkeypatch)
    monkeypatch.delenv("NGT_REAL_DEPENDENCIES", raising=False)
    scenario = _write_scenario(
        tmp_path,
        {"dependencies": {"cmssw": "real"}, "runs": [{"calibrations": ["SiStripBad"], "run": 1, "end_after": 1}]},
    )

    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario)])
    assert scenario_player.main() == scenario_player.EXIT_BAD_SCENARIO
    assert "needs cmssw real, and this deployment's is fake" in capsys.readouterr().err
    assert calls == [], "refused before anything was seeded"

    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--dry-run"])
    assert scenario_player.main() is None
    assert "dependencies: real cmssw, the rest fake" in capsys.readouterr().out


@pytest.mark.parametrize("extra_flags", [[], ["--only-list-calibrations"]])
def test_main_reports_a_malformed_scenario_with_exit_2(monkeypatch, capsys, tmp_path, extra_flags):
    # Overlapping runs: one line on stderr, no traceback -- also before live_demo.sh starts loops.
    calls = _record_seed_calls(monkeypatch)
    scenario = _write_scenario(
        tmp_path,
        {
            "runs": [
                {"calibrations": ["SiStripBad"], "run": 1, "start_offset": 0, "end_after": 100},
                {"calibrations": ["SiStripBad"], "run": 2, "start_offset": 50, "end_after": 100},
            ]
        },
    )
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), *extra_flags])

    assert scenario_player.main() == scenario_player.EXIT_BAD_SCENARIO
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(scenario) in captured.err and "Traceback" not in captured.err
    assert calls == []


@pytest.mark.skipif(os.name != "posix", reason="the ledger writer uses fcntl.flock")
def test_main_checks_only_the_uploads_made_during_this_play(monkeypatch, tmp_path):
    fake_conddb.append_payload({"calibration": "EcalPedestals", "run": 1, "lumisections": [1]})  # an earlier play's
    _record_seed_calls(monkeypatch)
    monkeypatch.setattr(scenario_player.time, "sleep", lambda seconds: None)
    scenario = _write_scenario(
        tmp_path,
        {
            "runs": [{"calibrations": ["EcalPedestals"], "run": 1, "lumisections": [{"ls": 1}]}],
            "expect": {"quiet_for": 0.1, "payloads": []},
        },
    )
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario)])

    assert scenario_player.main() == scenario_player.EXIT_OK


def _two_runs_with_a_fault_and_expectations():
    return {
        "runs": [
            {"calibrations": ["EcalPedestals"], "run": 700501, "lumisections": [{"ls": 1}], "end_after": 10},
            {"calibrations": ["EcalPedestals"], "run": 700503, "start_offset": 20, "lumisections": [{"ls": 1}]},
        ],
        "faults": [
            {"target": "oms", "mode": "connection_error", "run": 700503, "at": 25},
            {"target": "oms", "mode": "timeout", "at": 30},  # not scoped to a run
        ],
        "expect": {"payloads": [{"calibration": "EcalPedestals", "run": 700501, "lumisections": [1]}]},
    }


def test_auto_numbering_renumbers_the_runs_their_faults_and_their_payloads_after_the_last_run():
    scenario = _two_runs_with_a_fault_and_expectations()

    renumbered, mapping = scenario_player.renumber_runs(scenario, after=398610)

    assert mapping == {700501: 398611, 700503: 398613}  # in order, the spacing kept
    assert [spec["run"] for spec in renumbered["runs"]] == [398611, 398613]
    assert [fault.get("run") for fault in renumbered["faults"]] == [398613, None]
    assert renumbered["expect"]["payloads"][0]["run"] == 398611
    assert scenario == _two_runs_with_a_fault_and_expectations(), "the scenario as read is left alone"
    assert {e.run for e in scenario_player.build_timeline(renumbered) if e.kind != "fault"} == {398611, 398613}


def test_auto_numbering_keeps_the_scenarios_numbers_where_nothing_was_played():
    scenario = _two_runs_with_a_fault_and_expectations()
    assert scenario_player.renumber_runs(scenario, after=None) == (scenario, {})


def test_auto_numbering_refuses_a_run_number_the_fakes_cant_read():
    with pytest.raises(ValueError, match="six digits"):
        scenario_player.renumber_runs(_two_runs_with_a_fault_and_expectations(), after=999998)


def test_the_last_run_is_the_highest_in_the_fake_oms_or_made_into_a_directory(monkeypatch, tmp_path):
    seed = scenario_player.seed
    monkeypatch.setattr(seed, "NGT_DEV_HOME", tmp_path)
    monkeypatch.setattr(seed, "OMS_RUNS_FILE", tmp_path / "oms_runs.json")
    assert seed.last_run() is None

    seed._save_runs([{"run_number": 398600}, {"run_number": 398602}])
    (tmp_path / "data" / "EcalPedestals" / "run398605").mkdir(parents=True)
    (tmp_path / "data" / "EcalPedestals" / "runEnd.log").touch()  # not a run directory

    assert seed.last_run() == 398605


def test_main_with_auto_numbering_plays_after_the_last_run(monkeypatch, capsys, tmp_path):
    seed = scenario_player.seed
    monkeypatch.setattr(seed, "NGT_DEV_HOME", tmp_path)
    monkeypatch.setattr(seed, "OMS_RUNS_FILE", tmp_path / "oms_runs.json")
    seed._save_runs([{"run_number": 700503}])  # the scenario's, played once already
    scenario = _write_scenario(tmp_path, _two_runs_with_a_fault_and_expectations())
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--dry-run", "--auto-numbering"])

    assert scenario_player.main() is None

    out = capsys.readouterr().out
    assert "run(s) 700501, 700503 play as 700504, 700506, after run 700503" in out
    assert "seed-run --calibration EcalPedestals --run 700504" in out
    assert "EcalPedestals/run700504" in out  # the expectations, renumbered


def test_main_without_ngt_dev_home_looks_for_the_ledger_where_seed_py_keeps_its_state(monkeypatch, tmp_path):
    monkeypatch.delenv("NGT_DEV_HOME")
    monkeypatch.setattr(scenario_player.seed, "NGT_DEV_HOME", tmp_path / "seed-default")
    scenario = _write_scenario(tmp_path, {"runs": [{"calibrations": ["EcalPedestals"], "run": 1, "lumisections": [{"ls": 1}]}]})
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--dry-run"])

    scenario_player.main()

    assert fake_conddb.ledger_path().startswith(str(tmp_path / "seed-default"))


def _monitor(tmp_path, **kwargs):
    """A DataDirMonitor over a scratch $NGT_DEV_HOME/data, plus the list it logs into.
    Constructing it baselines whatever the test created beforehand."""
    lines = []
    monitor = scenario_player.DataDirMonitor(tmp_path / "data", log=lines.append, **kwargs)
    return monitor, lines


def test_monitor_reports_only_what_appears_after_it_is_constructed(tmp_path):
    run_dir = tmp_path / "data" / "EcalPedestals" / "run398600"
    run_dir.mkdir(parents=True)
    (run_dir / "runStart.log").write_text("started", encoding="utf-8")

    monitor, lines = _monitor(tmp_path)
    assert monitor.poll() == []  # a demo-env left over from an earlier scenario isn't news

    (run_dir / "runEnd.log").write_text("ended", encoding="utf-8")
    assert monitor.poll() == ["data/EcalPedestals/run398600/runEnd.log  (5 B)"]
    assert len(lines) == 1
    assert "runStart.log" not in lines[0]


def test_monitor_marks_directories_and_lists_parents_first(tmp_path):
    monitor, lines = _monitor(tmp_path)
    alca_dir = tmp_path / "data" / "EcalPedestals" / "run398600" / "alcaPromptJob000"
    alca_dir.mkdir(parents=True)
    (alca_dir / "stdout.log").write_text("job output\n", encoding="utf-8")

    # Directories get a trailing slash and no size; the watched root itself is never
    # reported, only what turns up inside it.
    assert monitor.poll() == [
        "data/EcalPedestals/",
        "data/EcalPedestals/run398600/",
        "data/EcalPedestals/run398600/alcaPromptJob000/",
        "data/EcalPedestals/run398600/alcaPromptJob000/stdout.log  (11 B)",
    ]
    assert "4 new path(s) under $NGT_DEV_HOME:" in lines[0]
    # A report starts on a line of its own, so it can't land on the tail of an
    # --interactive prompt (which is deliberately left unterminated until Enter).
    assert lines[0].startswith("\n  [")


def test_monitor_survives_a_data_directory_that_does_not_exist_yet(tmp_path):
    monitor, lines = _monitor(tmp_path)

    assert monitor.poll() == []
    assert lines == []
    # The player must never create environment state: a missing data directory means
    # `live_demo.sh setup` hasn't run, and silently making one would hide that.
    assert not monitor.root.exists()

    (monitor.root / "SiStripBad").mkdir(parents=True)
    assert monitor.poll() == ["data/SiStripBad/"]


def test_monitor_reports_each_path_once(tmp_path):
    monitor, _lines = _monitor(tmp_path)
    run_dir = tmp_path / "data" / "EcalPedestals" / "run398600"
    run_dir.mkdir(parents=True)
    script = run_dir / "ALCAOUTPUT.sh"
    script.write_text("#!/bin/bash\n", encoding="utf-8")

    assert any("ALCAOUTPUT.sh" in line for line in monitor.poll())
    assert monitor.poll() == []  # not again for merely still existing

    # ALCAOUTPUT.sh self-deletes on success -- going away is silent, but a regenerated
    # one is news again.
    script.unlink()
    assert monitor.poll() == []
    script.write_text("#!/bin/bash\n", encoding="utf-8")
    assert monitor.poll() == ["data/EcalPedestals/run398600/ALCAOUTPUT.sh  (12 B)"]


def test_monitor_stop_reports_what_appeared_during_the_last_interval(tmp_path):
    # interval=60 keeps this deterministic: the watcher thread parks in wait(60) for the
    # whole test, so only stop()'s own final poll can possibly report the new directory.
    monitor, lines = _monitor(tmp_path, interval=60)
    monitor.start()
    (monitor.root / "BeamSpot").mkdir(parents=True)
    monitor.stop()

    assert len(lines) == 1
    assert "data/BeamSpot/" in lines[0]

    monitor.stop()  # idempotent, and there's nothing new left to report
    assert len(lines) == 1


def test_scenario_files_in_repo_parse_and_build_a_nonempty_timeline():
    scenarios_dir = SCENARIO_PLAYER_DIR / "scenarios"
    yaml_files = list(scenarios_dir.glob("*.yaml"))
    assert yaml_files, "expected at least one example scenario under scenario-player/scenarios/"
    saw_a_fault = False
    for path in yaml_files:
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        events = scenario_player.build_timeline(scenario)
        assert events, f"{path} produced an empty timeline"
        # Timeline must already be sorted (build_timeline's own contract).
        assert [e.at for e in events] == sorted(e.at for e in events)
        saw_a_fault = saw_a_fault or any(e.kind == "fault" for e in events)
    assert saw_a_fault, "expected at least one committed scenario to exercise the faults: section"


# --- expect: -------------------------------------------------------------------------


def test_scenario_files_in_repo_all_declare_parseable_expectations():
    """Every shipped scenario validates itself, and a typo in its expect: block fails here."""
    import yaml

    import expectations as ngt_expectations

    for path in sorted((SCENARIO_PLAYER_DIR / "scenarios").glob("*.yaml")):
        scenario = yaml.safe_load(path.read_text(encoding="utf-8"))
        raw = scenario.get("expect")
        assert raw is not None, f"{path.name} has no expect: block, so playing it asserts nothing"
        parsed = ngt_expectations.parse_expectations(raw)

        runs_played = {(cal, spec["run"]) for spec in scenario["runs"] for cal in spec["calibrations"]}
        for entry in parsed.payloads:
            assert entry.key in runs_played, (
                f"{path.name} expects a payload for {entry.key} but never plays that "
                f"(calibration, run) -- it could not possibly arrive"
            )


# --- faults: -------------------------------------------------------------------------

CMSRUN_FAULT = {"target": "cmsrun", "mode": "exit_code", "exit_code": 139, "calibration": "EcalPedestals",
                "run": 398600, "step": "step2"}


def test_build_timeline_interleaves_faults_with_run_events():
    scenario = {
        "runs": [{"calibrations": ["EcalPedestals"], "run": 398600, "start_offset": 0, "end_after": 100}],
        "faults": [{"target": "oms", "mode": "timeout"}, {**CMSRUN_FAULT, "at": 50}],
    }
    events = scenario_player.build_timeline(scenario)

    assert [(e.at, e.kind) for e in events] == [(0, "start_run"), (0, "fault"), (50, "fault"), (100, "end_run")]
    assert events[1].fault.mode == "timeout"  # `at` defaults to 0
    assert events[2].fault == scenario_player.ngt_faults.parse_fault_spec(CMSRUN_FAULT)
    assert events[2].describe() == (
        "arm-fault --target cmsrun --mode exit_code (calibration=EcalPedestals, run=398600, step=step2)"
    )


def test_build_timeline_rejects_invalid_fault_entry():
    with pytest.raises(ValueError, match="target"):
        scenario_player.build_timeline({"faults": [{"target": "bogus", "mode": "timeout"}]})


def test_only_list_calibrations_skips_fault_events(monkeypatch, capsys, tmp_path):
    # An oms fault has no calibration at all (sorting None alongside names would raise), and a
    # scoped cmsrun fault names a calibration whose loops only its runs could need.
    scenario = _write_scenario(
        tmp_path,
        {
            "runs": [{"calibrations": ["EcalPedestals"], "run": 1, "end_after": 10}],
            "faults": [{"target": "oms", "mode": "timeout", "at": 1}, {**CMSRUN_FAULT, "calibration": "BeamSpot"}],
        },
    )
    monkeypatch.setattr(sys, "argv", ["scenario_player.py", str(scenario), "--only-list-calibrations"])

    assert scenario_player.main() is None
    assert capsys.readouterr().out.splitlines() == ["EcalPedestals"]


def test_play_arms_the_parsed_fault(monkeypatch):
    calls = []
    monkeypatch.setattr(scenario_player.seed, "arm_fault", calls.append)
    monkeypatch.setattr(scenario_player.time, "sleep", lambda _seconds: None)

    events = scenario_player.build_timeline({"faults": [{**CMSRUN_FAULT, "times": 2, "at": 1}]})
    scenario_player.play(events, log=lambda _msg: None)

    assert calls == [events[0].fault]
    assert calls[0].times == 2

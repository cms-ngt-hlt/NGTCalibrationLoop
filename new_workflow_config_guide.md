# Configuring a new calibration workflow

A calibration is a name (`EcalPedestals`, `SiStripBad`, `BeamSpot`) and a YAML file,
`calibrationYAML/<Name>.yaml`, that says what Steps 2, 3 and 4 run for it and where its payload goes. The Airflow
design builds its DAGs, Assets and watchers from the list of names, so nothing is written per calibration: a new one is
a YAML plus a few lists that have to know its name. This guide covers the Airflow design, with the original FSM loops
in its last section; the Airflow architecture is in [README.md](README.md#airflow-dag-design).

1. [What to know first](#1-what-to-know-first)
2. [The calibration YAML](#2-the-calibration-yaml)
3. [What all calibrations share](#3-what-all-calibrations-share)
4. [Give the name to the code](#4-give-the-name-to-the-code)
5. [Check it offline](#5-check-it-offline)
6. [Check it with real CMSSW](#6-check-it-with-real-cmssw)
7. [Roll it out](#7-roll-it-out)
8. [The original FSM loops](#8-the-original-fsm-loops)

## 1. What to know first

- **Where its data is:** 
  the  directory of the stream the calibration reads
  - e.g. the EOS directory of the Tier-0 stream, down to `.../000/`.
- **Which runs it takes:** OMS fill type and L1/HLT mode, and the fewest lumisections worth a run (`minLsToProcess`).
  [`calibrationYAML/test.py <Name>`](calibrationYAML/test.py) shows what OMS returns for the first two, on a host that
  reaches OMS with the real `omsapi`.
- **Three cmsDriver step strings,** one per step: Step 2 (`RAW2DIGI,RECO,ALCAPRODUCER:...`), Step 3
  (`ALCAOUTPUT:...,ALCA:...`) and Step 4 (`ALCAHARVEST:...`): the calibration's AlCa producer, its ALCARECO stream and
  its harvester in CMSSW. The three shipped YAMLs are the worked examples.
- **Where its payload goes:** the tag the harvester writes, and the destination database and tag.

## 2. The calibration YAML

Copy the closest shipped file and change what follows; the keys below are all the Airflow design reads. `R` marks a
required key or block, and the keys of a required block are required too unless marked optional. A step that finds a
required key missing fails when it runs.

```yaml
calibration_name: "MyCal"             # only in error messages; keep it equal to the file name

file_in_path: "/eos/cms/tier0/store/express/Run2026D/ExpressPhysics/FEVT/Express-v1/000/"   # R
# The run's files are in <file_in_path>/<first 3 digits of the run>/<last 3>/00000: six-digit runs, Tier-0's layout.

step_2_config:                        # R: cmsDriver.py expressStep2, one input file per job
  filltype: "PROTONS"                 # OMS selection of runs: read from triggers.CALIBRATIONS[0]'s YAML only (section 3);
                                      # copy the shipped values
  l1hltmode: "collisions2026"
  minLsToProcess: 1                   # R: a run that ended with fewer lumisections is not latched
  step: "RAW2DIGI,RECO,ALCAPRODUCER:A+PromptCalibProdMyCal"          # -s
  scenario: "pp"                      # --scenario
  datatier: "ALCARECO"                # --datatier
  eventcontent: "ALCARECO"            # --eventcontent
  process: "RERECO"                   # --process
  era: "Run3"                         # --era
  output_filename_affix: "_myCalStep2"   # names the output run<N>_LS<first>To<last><affix>.root
  procModifier: "trackingIters01"     # optional: --procModifier
  max_events: -1                      # optional: -n, default -1
  nThreads: 8                         # optional, default 8: --nThreads
  nStreams: 8                         # optional, default 8: --nStreams
  maxLatchTimeHours: 8                # optional, default 8: the age of a run still taken, and how long after its start
                                      # a file watcher waits on a run at most

step_3_config:                        # R: cmsDriver.py expressStep3, a batch of Step 2 outputs per job
  cms_driver:
    step: "ALCAOUTPUT:A,ALCA:PromptCalibProdMyCal"                  # R: -s
    python_filename_affix: "_myCalALCAOUTPUT"                       # R: the job's config is run<N><affix>.py
    step_3_witness_suffix: "myCalStep3_job.txt"                     # R: the file a successful job leaves
    triggerResultsProcess: "RERECO"   # optional, default step_2_config.process: --triggerResultsProcess
    python_config_mods:                                             # optional: lines appended to the generated config
      - 'process.ALCARECOA.TriggerResultsTag = cms.InputTag("TriggerResults", "", "RERECO")'
    cleanup_command: ""               # optional: shell run after success, for what nothing reads

step_4_config:                        # R
  step_3_witness_suffix: "myCalStep3_job.txt"      # R: the same string as in step_3_config
  step_3_root_filename: "PromptCalibProdMyCal.root"   # R: what Step 3's ALCA: producer writes, <producer>.root
  cmssw_base_path: "/nfshome0/sakura/"             # the release area of Step 4, unless ngtParameters.jsn has CMSSW_AREA
  cms_driver:                                      # R: cmsDriver.py expressStep4
    step: "ALCAHARVEST:MyCal"
    scenario: "pp"
    python_filename_affix: "_myCalHARVESTING"
    python_config_mods:                            # R, [] if none: appended to the generated config
      - 'process.PoolDBOutputService.toPut[0].tag = cms.string("MyCal_NGTDemonstrator")'
  upload_metadata:                                 # R: the metadata uploadConditions.py takes (the `since` is added)
    destinationDatabase: "oracle://cms_orcon_prod/CMS_CONDITIONS"
    destinationTags: {MyCal_NGTDemonstrator: {}}   # the key is the tag uploaded to
    inputTag: "MyCal_NGTDemonstrator"              # the tag the harvester wrote
    userText: "Periodical fill-up MyCal upload for NGT Demonstrator"
  metadata_filename: "NGTCalibMyCal.txt"           # R
  final_db_name: "NGTCalibMyCal.db"                # R: the payload that is uploaded
  timeoutSeconds: 28800               # optional, default 8 h: how long after a run's start a run that has ended stops
                                      # waiting for files still in flight
  harvest:                            # optional, and each key in it: which windows of lumisections are harvested
    window_range: from_run_start      # default: the whole run so far; {last_ls: N}: the window's last N LS
    harvest_interval:                 # where each window ends, past the last one's end
      unit: ls                        # default ls: LS numbers; processed_ls: LS with data only
      min: 1                          # default 1: no window ends fewer units on; a rest below it waits
      max: null                       # default null: one window, to the newest LS; N: a backlog cut into tiles of N
      grid: false                     # default false, rolling; true: windows end on a fixed grid, every min LS
    min_available_percent: [1, 100]   # default: harvest a window once 1% of its LS have data, again once all have
    run_end_window: true              # default true: once the run is over, one more window, to its last LS with data
    trigger_hook: null                # default null: a "module:function" that can hold a window back
    max_parallel_harvest_jobs: 4      # default 4: harvests at once
    max_parallel_harvest_plans: 1     # default 1: harvest DAG runs, each a plan with its harvests, at once
    min_period_seconds: 0             # default 0, no limit: at most one harvest DAG run per period (Airflow 3.4)
  upload:                             # optional, and each key in it: which payloads are uploaded, at which since
    iov: last_harvested_ls            # default: since at the last LS harvested; first_harvested_ls, or run
    since_offset: 5                   # default 0: the since that many LS before the LS it's counted from
    min_period_seconds: 0             # default 0, no limit: at most one upload DAG run per period (Airflow 3.4)
```

**Values that must agree.** Some values are written in more than one place. Nothing checks them: a mismatch shows only
when the step or the upload runs, and a witness suffix that differs shows as a harvest that finds no Step 3 output.

| What | Written in | Must be |
| --- | --- | --- |
| Step 3's input streams | `ALCAOUTPUT:` of `step_3_config.cms_driver.step` | streams Step 2 made: each in `ALCAPRODUCER:` of `step_2_config.step` |
| Step 3's output file | `step_4_config.step_3_root_filename` | `<producer>.root`, for the `ALCA:<producer>` of `step_3_config.cms_driver.step` |
| Step 3's witness file | `step_3_witness_suffix` in `step_3_config.cms_driver` (the job leaves it) and in `step_4_config` (the harvest planner finds Step 3's outputs by it) | the same string in both |
| The payload's tag | the `process.PoolDBOutputService.toPut[0].tag` line of `step_4_config.cms_driver.python_config_mods` (what the harvester writes), `upload_metadata.inputTag`, the key of `upload_metadata.destinationTags` | one name: `<Payload>_NGTDemonstrator` in all three shipped files |
| The payload's files | `final_db_name` and `metadata_filename` | one stem: `NGTCalib<Name>.db` and `.txt` |

Whether Step 2 also runs the producer that `ALCA:` names differs: `BeamSpot` and `SiStripBad` list it in
`ALCAPRODUCER:`, `EcalPedestals` doesn't. Which a new calibration needs is for its owners to say.

**Fixed in the code, whatever the YAML says**
- Step 3 runs `-n -1 --nThreads 8 --nStreams 8 --datatier ALCARECO --eventcontent ALCARECO`.
- Step 2 takes one input file per job.

**`harvest`: which windows are harvested.** Step 4 doesn't harvest file by file. The harvest DAG runs after each
file's Steps 2 and 3, at the run's end, and every 30 minutes to retry what failed. It plans from what's in the run's
directory: which *windows*, ranges of LS, are due. A harvest takes every Step 3 output that holds one of the window's
LS. A file across the window's edge goes in whole, since a file is never split. The full rules are the docstring of
[`harvest_plan.py`](ngt_calibration_loop/harvest_plan.py).
- **`window_range`: what a window covers, up to its end.** `from_run_start`: from the run's lowest LS, so each harvest
  is the whole run so far. `{last_ls: N}`: the window's last N LS, so each harvest is a slice of the run.
- **`harvest_interval`: where windows end.**
  - **What it counts in:** `unit: ls` counts LS numbers, gaps included. `processed_ls` counts only the LS that have
    data. A file of several LS moves the count on by all of them.
  - **Rolling, the default:** past the end of the last window made, the LS up to the newest are cut into full tiles of
    `max`. What's left then makes one more window, ending at the newest LS, if it's at least `min`; less waits for more
    data. With `max: null`, there are no tiles: one window, ending at the newest LS, once `min` LS have come. So
    `min: 10, max: 10` harvests every 10 LS, and a backlog of 25 makes two harvests while its last 5 wait.
  - **`grid: true`:** windows end at fixed points, every `min` LS from the run's first, whenever the data arrives. A
    late LS can still fill an old one, which is then harvested again. It counts in `ls`, with `max` null or equal to
    `min`.
- **`min_available_percent`: the thresholds.** A window is harvested once that share of its LS has data, and again at
  each higher entry it reaches. In rolling mode, a full tile below its first threshold is skipped for good, while the
  newest window below it waits for more data. A harvest of exactly the files of an earlier one is never planned.
- **`run_end_window`:** once the run is over, one more window, ending at the last LS with data, whatever the interval:
  that's where a rest below `min` is harvested. A run is over once `runEnd.log` is written and nothing is in flight, or
  `timeoutSeconds` after its start.
- **`trigger_hook`:** a function `(candidate, state, policy) -> bool` that is asked about each window the rules say is
  due. False holds the window back until the next pass. A full tile of `max` isn't asked, because `max` is the
  deadline: with `min: 10, max: 30`, a hook can hold the harvest back from 10 LS until 30. The shipped hooks are in
  [`harvest_hooks.py`](ngt_calibration_loop/harvest_hooks.py); `only_at_run_end` harvests nothing but the run-end
  window.
- **`max_parallel_harvest_jobs`, `max_parallel_harvest_plans`, `min_period_seconds`: how the harvest DAG runs.**
  - `max_parallel_harvest_jobs`: harvests at once, across the DAG's runs.
  - `max_parallel_harvest_plans`: harvest DAG runs at once, each a plan with its harvests. Above 1, a run plans new
    windows while an earlier one still harvests; the planning itself stays one at a time.
  - `min_period_seconds`: a rate limit. It replaces the DAG's 30-minute timer, so a failed harvest is then retried
    only by the next event.

**`upload`: which payloads go, and at which since.** The upload DAG runs after each harvest, and every 30 minutes to
retry what failed.

| `iov` | since | For |
| --- | --- | --- |
| `last_harvested_ls`, the default | `run << 32` \| (the last LS the harvest's files hold − `since_offset`) | the whole run so far, each harvest at its own since |
| `first_harvested_ls` | `run << 32` \| (the window's first LS − `since_offset`) | slices of the run (`last_ls`), one IOV each |
| `run` | the run number, none for a name with `BeamSpot` | one IOV per run, each better payload replacing the last |

- **The LS of a since is at least 1.** Under `last_harvested_ls`, a file across the window's end counts with its last
  LS.
- **`since_offset` must be 0 under `run`.**
- **Which payload goes:** within a run, payloads are walked in ascending order of since. One with fewer LS, or ending
  on an earlier LS, than the one before it is skipped. The same bytes never go twice to one since. One whose upload
  fails 10 times is given up, and the best of the others goes.
- **Under `last_harvested_ls`, sinces only move forward:** a payload below the run's highest uploaded since is never
  uploaded. The conditions database may refuse such a since, or move it up past the newer one. One at the same since,
  with more LS, still replaces it.

**What the shipped files use.** EcalPedestals and SiStripBad harvest the whole run every 10 LS and upload it at the
last LS harvested minus 5: `harvest_interval: {min: 10, max: 10}` and `upload: {since_offset: 5}`, at the default
`iov: last_harvested_ls`. BeamSpot keeps the default harvest, the whole run each time the newest LS moves on, but says
`iov: run`, as its harvester writes its own IOVs by lumi.

*Example:* files of 10 LS from LS 51 on (`scenario-player/scenarios/harvest_ls_iov.yaml`) are uploaded as 51-60 at
LS 55, 51-70 at 65, 51-80 at 75, 51-90 at 85, and, once the run ends at 97, 51-97 at 92. A run of fewer than 10 LS
gets one harvest, at its end.

How often, and from which LS, is a physics choice for each calibration's owners. A wrong key or value names itself in
the error.

**The two give-up timers**, `maxLatchTimeHours` and `step_4_config.timeoutSeconds`, are absent from the production
YAMLs ([the library](README.md#the-ngt_calibration_loop-library)), and the offline demo shortens them ([Resetting the
simulator's state](README.md#resetting-the-simulators-state-and-the-give-up-timers)).

## 3. What all calibrations share

### ngtParameters.jsn

One file for every calibration, read from `$NGT_PARAMETERS_PATH` or else `./ngtParameters.jsn` of the process's working
directory; the YAMLs from `$NGT_CALIBRATION_YAML_DIR` or else `./calibrationYAML/`. The offline demo's `env.sh` points
both into `$NGT_DEV_HOME`.

| Key | Default | Meaning |
| --- | --- | --- |
| `SCRAM_ARCH`, `CMSSW_VERSION`, `GLOBAL_TAG` | none: required | the one release and global tag every job of every calibration runs with |
| `DATA_BASE_PATH` | `/data/ngt` | where the working directories `<DATA_BASE_PATH>/<Name>/run<N>/` are made |
| `COND_AUTH_PATH` | `/nfshome0/sakura` | the credentials the upload uses |
| `UPLOAD_COMMAND` | `uploadConditions.py` from `PATH` | the uploader Step 4 runs; not in the production file. The scenario player gives its fake's absolute path: after a real release's `cmsenv`, `PATH` finds the release's own first |
| `INPUT_URL_PREFIX` | `root://eoscms.cern.ch/` | what goes before an input file's path; `file:` for a local one. Not in the production file |
| `CMSSW_AREA` | none | the directory of the one release area every step's jobs `cmsenv` in, made beforehand; without it, each Step 2 job makes one in its run's directory. Not in the production file. Step 4 then uses it instead of `cmssw_base_path` |

### Limits of sharing

- **One release and one global tag.** A calibration that needs another has no place for it yet.
- **One run selection.** The run watcher asks OMS once for every calibration, with the `filltype`, `l1hltmode` and
  `maxLatchTimeHours` of the first name in `triggers.CALIBRATIONS` (`SiStripBad`) and the smallest `minLsToProcess` of
  them all, and `stable_beam` fixed to true. Its run primer then latches every calibration on each run, except a run that
  had already ended with fewer lumisections than that calibration's own `minLsToProcess`. A calibration that needs other
  runs needs a watcher of its own: code. Give a new one the shipped `filltype` and `l1hltmode`, and append it to the list.
- **`since`.** By default every payload is uploaded at an LS since (`upload.iov: last_harvested_ls`). A harvester that
  writes its own IOVs, as BeamSpot's does, needs `iov: run`, which uploads at the run number, but at none for a name
  that contains `BeamSpot` (`harvest_plan.since_for`): another such harvester needs a rule there, as a name check.

## 4. Give the name to the code

The DAG file itself is untouched. Add the name where these lists are:

| Where | What it does with the name |
| --- | --- |
| [`airflow_automation/airflow_dags/triggers.py`](airflow_automation/airflow_dags/triggers.py): `CALIBRATIONS` | the one list the DAG file builds from: each name gets a file watcher and a run-end watcher, four Assets and three DAGs (`ngt_watch_process_`, `_harvest_` and `_upload_<name in lower case>`). Append it: the first entry's OMS selection serves every calibration |
| [`scenario-player/seed.py`](scenario-player/seed.py): `CALIBRATIONS` | `setup` copies the YAML into `$NGT_DEV_HOME/calibrationYAML` with its `file_in_path` moved to the fake EOS, and the player and `seed.py` accept the name |
| [`airflow_automation/airflow_demo/airflow_demo.sh`](airflow_automation/airflow_demo/airflow_demo.sh): `WATCH_DAGS`, `WATCHERS` | what `unpause-watch`, `pause-watch`, `reset-watch` and `play` unpause and wait for: a name left out stays paused, and its watchers never start |
| [`tests/airflow-ngt/test_dags_watch.py`](tests/airflow-ngt/test_dags_watch.py): `CALIBRATIONS` | the DagBag checks expect exactly the DAGs of these names |

The name is the YAML's file name, a directory under `DATA_BASE_PATH`, and in lower case a DAG id, Asset name and watcher
name: letters and digits only, and unique ignoring case. With N calibrations there are 1 + 3N DAGs, 1 + 4N Assets and
1 + 2N watchers (10, 13 and 7 for three): prose that says so, in README, `ngt_dags_watch.py`'s docstring and
[the design doc](airflow_automation/airflow-designs-docs/watch_asset_scheduling_design.md), has to follow.

## 5. Check it offline

No CERN infrastructure needed; the steps run against the fake toolchain (README,
[the offline simulator](README.md#the-offline-simulator-scenario-player)).

```bash
# 1. The YAML parses, and its harvest and upload blocks are valid (from the repo root, after `pip install -e .`)
python3 -c "
from ngt_calibration_loop import config, harvest_plan
c = config.load_calibration_config('MyCal')
harvest_plan.policy_from_config(c); harvest_plan.upload_policy_from_config(c); print('ok')"

# 2. Play a scenario for it: a copy of scenario-player/scenarios/basic_ecal_pedestals.yaml with
#    calibrations: [MyCal] and its expect: payloads
./airflow_automation/airflow_demo/airflow_demo.sh setup     # copies the YAMLs: run it after every edit of one
./airflow_automation/airflow_demo/airflow_demo.sh play scenario-player/scenarios/my_cal.yaml --interactive --monitor
```

Step 1 does not look for missing keys. The scenario shows that the three DAGs and the
watchers exist and are unpaused, that every YAML key of the chain is there, that the file names agree
(`step_3_witness_suffix`, and the ALCA producer's `<producer>.root`, which the fake `cmsDriver.py` reads off the step
string as CMSSW names it), and that a payload reaches the conditions ledger with the right lumisections. It does not
check the cmsDriver step strings or a harvester's thresholds: the fake `cmsDriver.py` only records them.

## 6. Check it with real CMSSW

A scenario in `scenario-player/scenarios/real-cmssw/` with `dependencies: {cmssw: real}`, a real RAW file for the
calibration, and a `calibration_config:` that lowers a harvester's threshold for an input of a few lumisections, as
`ecal_pedestals_403634.yaml` does (README, [Real files, real CMSSW](README.md#real-files-real-cmssw)). It runs in pods of
a CMSSW image, with the multi-pod deployment and `values-step-pods.yaml`
([`airflow_containers/README.md`](airflow_automation/airflow_containers/README.md)), or as `pytest -m cmssw` in a
`cmsenv`'d shell: `tests/ngt-calib-lib/test_steps_end_to_end.py` names its calibration and scenario in `CALIBRATION` and
`REAL_SCENARIO`, which are `EcalPedestals`' now. A harvester with too few entries for its thresholds writes an empty
payload: that is "no payload yet", not a failure, and nothing is uploaded.

The upload stays the fake one there. The first real one belongs after this passes, with `destinationDatabase` pointing
at a conditions database meant for testing, not at `cms_orcon_prod`, which every shipped YAML names.

## 7. Roll it out

- **The YAML has to reach every process that reads it:** the dag-processor, the triggerer and the workers (or step
  pods), through `$NGT_CALIBRATION_YAML_DIR`, or the working directory's `calibrationYAML/`. The container image copies
  `calibrationYAML/` in at build (`airflow_containers/Dockerfile`), so a new or changed YAML is a new image.
- **What a restart picks up:** a name in `CALIBRATIONS` is new DAGs and new watchers, so the dag-processor parses again
  and the triggerer restarts (`airflow_demo.sh stop`, then `start`). The new DAGs start paused, and a watcher runs only
  while its DAG is unpaused: unpause the three. The harvest and upload DAGs take `max_parallel_harvest_jobs`,
  `max_parallel_harvest_plans` and `min_period_seconds` when they are parsed; every other YAML key is read again by
  the task that uses it.
- **When it starts:** the run watcher announces each run once, so a calibration added during a run starts with the next.
- **On the calibration nodes** (not done yet, README: [Deploying on the calibration nodes](README.md#deploying-on-the-calibration-nodes)):
  the credentials of `COND_AUTH_PATH` and the real `uploadConditions.py` are the other half of a new calibration's
  setup.

## 8. The original FSM loops

`NGTLoopStep2.py`, `NGTLoopStep3.py` and `NGTLoopStep4.py` (three processes per calibration) read the same YAML and
`ngtParameters.jsn`, so sections 1 to 3 apply, with these differences.

**In the YAML**
- `step_3_config` has two more required keys, with which Step 3's loop finds Step 2's outputs: `step_2_witness_suffix`,
  the end of the witness file Step 2 leaves, and `step_2_root_suffix`, the end of the output's name that replaces it.
  With `output_filename_affix: "_myCalStep2"`: `step_2_witness_suffix: "myCalStep2_job.txt"` and
  `step_2_root_suffix: "myCalStep2.root"`.
- `cmssw_base_path` is always required: the loops don't read `CMSSW_AREA`.
- `harvest` and `upload` are ignored. Step 4's loop harvests everything available each cycle, again as more arrives,
  and uploads at `since` = the run number, none for a name that contains `BeamSpot`.
- The give-up timers are fixed at 8 hours: `maxLatchTimeHours` and `timeoutSeconds` are not read.
- Each loop asks OMS for runs with its own calibration's `filltype` and `l1hltmode`, not the first calibration's.

**In `ngtParameters.jsn`:** `LOG_BASE_PATH` (default `/tmp/ngt`) is read by the loops alone: their logs are
`<LOG_BASE_PATH>/<Name>/NGTLoopStep<N>_<LEVEL>.log`.

**Give the name to the code**

| Where | What it does with the name |
| --- | --- |
| `NGTLoopStep2.py`, `NGTLoopStep3.py`, `NGTLoopStep4.py`: `choices=[...]` of `--calibration` | the loops refuse any other name |
| `tmux_launch.sh`, `tmux_kill.sh` | the same check of `-c`, and its usage text |
| [`scenario-player/live_demo.sh`](scenario-player/live_demo.sh): `CALIBRATIONS` | the live demo's commands refuse any other name |
| [`scenario-player/seed.py`](scenario-player/seed.py): `CALIBRATIONS` | as in section 4: the same list serves both engines |

**Check it and run it**
- Offline: the scenario of section 5 plays against the loops as well: `./scenario-player/live_demo.sh setup` (after
  every edit of a YAML), then `./scenario-player/live_demo.sh play scenario-player/scenarios/my_cal.yaml --interactive
  --monitor` (README, [Running a live demo of the loops](README.md#running-a-live-demo-of-the-loops-no-cern-infra-needed)).
- On the calibration nodes: `./tmux_launch.sh -c MyCal` starts the three tmux sessions `CalibrationLoop{2,3,4}_MyCal`,
  `tmux_kill.sh -c MyCal` ends them. Which account each step runs on is README's
  [Setting up and running](README.md#setting-up-and-running): Step 2 needs EOS, Step 4 the `sakura` account's
  credentials for the upload.

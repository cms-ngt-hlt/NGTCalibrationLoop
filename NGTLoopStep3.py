#!/usr/bin/env python
# coding: utf-8
"""
This module implements Step 3 of the NGT Calibration Loop.
It monitors Step 2 outputs, batches them, and produces ALCARECO root files
using CMSSW cmsDriver.
"""

import argparse
import logging
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from transitions import Machine, State

from ngt_loop_config import _load_calibration_config, _load_ngt_parameters, _setup_logging

os.umask(0o002)

parser = argparse.ArgumentParser(
    description="Runs step3 of our calibration loop of a given calibration workflow."
)
parser.add_argument(
    "-c",
    "--calibration",
    type=str,
    help="Calibration workflow to process: SiStripBad, EcalPedestals or BeamSpot",
    required=True,
    choices=["SiStripBad", "EcalPedestals", "BeamSpot"],
)


class NGTLoopStep3:
    """
    Finite State Machine for NGT Loop Step 3.
    Handles processing of Step 2 output files into ALCARECO format.
    """

    # Define some states.
    states = [
        State(name="NotRunning", on_enter="ResetTheMachine", on_exit="SetupNewRun"),
        State(name="WaitingForStep2Files", on_enter="AnnounceWaitingForStep2Files"),
        State(name="CheckingFilesForProcess", on_enter="CheckFilesForProcessing"),
        State(name="PreparingFiles", on_enter="ExecutePrepareFiles"),
        State(name="PreparingFinalFiles", on_enter="ExecutePrepareFinalFiles"),
        State(name="PreparingAlCaPromptJobs", on_enter="PrepareAlCaPromptJobs"),
        State(name="LaunchingAlCaPromptJobs", on_enter="LaunchAlCaPromptJobs"),
        State(name="CleanupState", on_enter="ExecuteCleanup"),
    ]

    # We check if a new run appeared, e.g. /data/ngt/{self.calibration_name}/run386925
    def NewRunAppeared(self):
        """Check /data/ngt/ for run directories not yet processed and latch onto the earliest one.

        Returns True if a new run directory was found, False otherwise.
        """
        print("Checking if a new run appeared")
        logging.info("Checking if a new run appeared")
        path = Path(self.pathWhereFilesAppear)

        if not path.exists():
            print(f"Directory {path} does not exist yet.")
            print("Waiting ..")
            return False

        currentDirs = {p.name for p in path.iterdir() if p.is_dir()}
        newDirs = currentDirs - self.setOfRunsProcessed
        newRuns = {p for p in newDirs if p.startswith("run")}
        # Thiago: rig to run on 398600
        # newRuns = {p for p in newDirs if p.startswith("run398600")}

        foundNewRuns = bool(newRuns)
        if foundNewRuns:
            print("New runs found!")
            logging.info("New runs found!")
            # What happens if we found more than one run?
            # We figure that out later...
            # Slice off the "run" substring at the beginning
            self.runNumber = (self.GetNextRun(newRuns))[3:]
            print(f"Run {self.runNumber} is available")
            logging.info(f"Run {self.runNumber} is available")
        else:
            print("No new runs...")
            logging.info("No new runs...")

        return foundNewRuns

    # For now, we just take the earliest of the new runs
    def GetNextRun(self, newRuns):
        """Return the earliest run directory name from the given set."""
        return sorted(newRuns)[0]

    def SetupNewRun(self):
        """Configure the working directory and start time for a newly latched run."""
        # Prepare the new run
        self.workingDir = self.pathWhereFilesAppear + "/run" + self.runNumber
        startTimeFilePath = Path(self.workingDir + "/runStart.log")
        if startTimeFilePath.exists():
            with open(startTimeFilePath, "r", encoding="utf-8") as f:
                runStartLine = f.readline()
                self.startTime = datetime.fromisoformat(runStartLine)
        else:
            # Weird, how come we don't have a runStart.log?
            # Fine, we set the start time to now
            print("We didn't find a runStart.log file... setting run start to NOW")
            logging.info(
                "We didn't find a runStart.log file... setting run start to NOW"
            )
            self.startTime = datetime.now(timezone.utc)

        print(f"Run {self.runNumber} detected, started at {self.startTime.isoformat()}")
        logging.info(
            f"Run {self.runNumber} detected, started at {self.startTime.isoformat()}"
        )

    def AnnounceWaitingForStep2Files(self):
        """Log a message indicating the machine has entered the WaitingForStep2Files state."""
        print("I am WaitingForStep2Files...")
        logging.info("I am WaitingForStep2Files...")

    def RunIsNotComplete(self):
        """Return True if the runEnd.log file has not yet appeared in the
        working directory."""
        print("Is the run complete?")
        logging.info("Is the run complete?")
        runEndedFile = Path(self.workingDir + "/runEnd.log")
        if runEndedFile.exists():
            print("The run is complete!")
            logging.info("The run is complete!")
        else:
            print("Not yet...")
            logging.info("Not yet...")
        return not runEndedFile.exists()

    def StillHaveTime(self):
        """Return True if the elapsed time since the run started is within the
        configured timeout."""
        now_utc = datetime.now(timezone.utc)
        diff = now_utc - self.startTime
        if diff.total_seconds() > self.timeoutInSeconds:
            print("Time ran out!")
            logging.info("Time ran out!")
            return False
        return True

    def CheckFilesForProcessing(self):
        """Scan for new step-2 output files and update the sets of observed, pending,
        and processed files."""
        print("I am in CheckFilesForProcessing...")
        logging.info("I am in CheckFilesForProcessing...")
        # Do something to check if there are Files to process
        setOfFilesAvailable = self.GetSetOfAvailableFiles()
        self.setOfFilesObserved = self.setOfFilesObserved.union(setOfFilesAvailable)
        self.setOfFilesToProcess = setOfFilesAvailable - self.setOfFilesProcessed
        self.waitingFiles = len(self.setOfFilesToProcess) > 0
        print("New files to process:")
        logging.info("New files to process:")
        print(self.setOfFilesToProcess)
        logging.info(self.setOfFilesToProcess)
        if len(self.setOfFilesToProcess) >= self.minimumFiles:
            self.enoughFiles = True
        else:
            self.enoughFiles = False

    # This function only looks at a given path and lists
    # all available files of the form "run*_step2.root".
    # Notice, however, that "available" here means
    # "the ROOT files are closed and ready to be used"!
    # So, we list files of the form
    # "run*_*ecalPedsStep2_job.txt". If we find those,
    # we lop off that suffix and substitute it for "step2.root"
    def GetSetOfAvailableFiles(self):
        """Return the set of step-2 ROOT files that are ready to process.

        Availability is determined by the presence of the corresponding witness
        (.txt) file; the suffix is then replaced with the configured ROOT suffix.
        """
        # For this version, self.pathWhereFilesAppear is the same as
        # self.workingDir
        conf = self.calib_config["step_3_config"]
        suffixControlFiles = conf["step_2_witness_suffix"]
        rootFileSuffix = conf["step_2_root_suffix"]

        targetPath = self.workingDir
        # We control the naming of these files, we know they're called like this
        setOfControlFiles = set(
            list(Path(targetPath).glob(f"run*{suffixControlFiles}"))
        )
        as_strings = {str(p) for p in setOfControlFiles}
        changed = {
            (
                s[: -len(suffixControlFiles)] + rootFileSuffix
                if s.endswith(suffixControlFiles)
                else s
            )
            for s in as_strings
        }
        setOfAvailableFiles = {Path(s) for s in changed}
        return setOfAvailableFiles

    def ExecutePrepareFiles(self):
        """State entry action: delegate to PrepareFilesForProcessing for a regular file batch."""
        print("I am PreparingFiles")
        logging.info("I am PreparingFiles")
        self.PrepareFilesForProcessing()

    def ExecutePrepareFinalFiles(self):
        """State entry action: prepare the final file batch and set the preparedFinalFiles flag."""
        print("I am PreparingFinalFiles")
        logging.info("I am PreparingFinalFiles")
        self.PrepareFilesForProcessing()
        # Since this is final files, they have to be enough!
        self.preparedFinalFiles = True

    def PrepareFilesForProcessing(self):
        """Validate each pending file and add existing ones to self.setOfInputFiles."""
        print("I am in PrepareFilesForProcessing...")
        logging.info("I am in PrepareFilesForProcessing...")
        print("Will use the following Files:")
        logging.info("Will use the following Files:")
        # We add here an additional check: do these files all really exist?
        for fileToProcess in self.setOfFilesToProcess:
            if fileToProcess.exists():
                self.setOfInputFiles.add(fileToProcess)
            else:
                print(f"File {fileToProcess} is missing")
                logging.info(f"File {fileToProcess} is missing")

        # So here there's a subtlety: here, all files are processed,
        # but not are them are suitable for AlCaPrompt
        # (e.g., because they don't exist)
        # So we keep track of the two different sets now
        print(self.setOfInputFiles)
        logging.info(self.setOfInputFiles)

    def PrepareAlCaPromptJobs(self):
        """Write the ALCAOUTPUT.sh cmsDriver script for the AlCaPrompt step-3 job.

        Creates a numbered subdirectory under the working directory, writes a
        self-contained bash script that runs cmsDriver, appends any extra python
        config modifications, and on success deletes the step-2 input files and
        runs the calibration's cleanup_command.
        """
        print("I am in PrepareAlCaPromptjobs...")
        logging.info("I am in PrepareAlCaPromptjobs...")

        # We may arrive here without a self.setOfInputFiles if
        # the run started and ended without producing Files.
        # In that case, nothing to do
        if not self.setOfInputFiles:
            return

        # Here we should have some logic that prepares the AlCaPrompt jobs
        # Probably should have a call to cmsDriver
        # There are better ways to do this, but right now I just do it with a file

        # First make a particular subdir for us to run in
        alcaJobDir = Path(
            self.workingDir + "/alcaPromptJob" + f"{self.alcaJobNumber:03}"
        )
        alcaJobDir.mkdir(parents=True, exist_ok=True)
        os.chmod(alcaJobDir, 0o777)
        # Save it so that we can use it later
        self.jobDir = str(alcaJobDir)
        alcaJobFile = alcaJobDir / Path("ALCAOUTPUT.sh")
        conf = self.calib_config["step_3_config"]["cms_driver"]
        python_filename = f"run{self.runNumber}{conf['python_filename_affix']}.py"
        # The process Step 2's job ran as, unless the calibration says otherwise: where its output's trigger results are.
        trigger_results_process = conf.get("triggerResultsProcess", self.calib_config["step_2_config"]["process"])

        # At this point, we already increase the self.alcaJobNumber
        self.alcaJobNumber += 1

        # Write the job file
        str_paths = ",".join("file:" + str(p) for p in self.setOfInputFiles)
        witness_file = conf["step_3_witness_suffix"]
        logFileName = python_filename.replace(".py", ".log")

        python_config_mods = ""
        if "python_config_mods" in conf and conf["python_config_mods"]:
            mods = "\n".join(conf["python_config_mods"])
            python_config_mods = f"cat <<@EOF>> {python_filename}\n{mods}\n@EOF\n"

        rm_express_files = "\n".join(f"  rm {p}" for p in self.setOfInputFiles)
        # What the job leaves that nothing reads, such as EcalPedestals' 600 MB EcalTestPulsesRaw.root. A failure
        # there only goes in the log: by then the job's inputs are gone.
        cleanup = conf.get("cleanup_command", "").strip()
        if cleanup:
            cleanup = f"  {{\n{cleanup}\n  }} || echo 'cleanup_command failed' >> {logFileName}"

        with alcaJobFile.open("w") as f:
            f.write(
                f"""#!/bin/bash -ex

export SCRAM_ARCH={self.scramArch}
cd {self.workingDir}/{self.cmsswVersion}/src || exit 1
cmsenv
cd -

cmsDriver.py expressStep3 --conditions {self.globalTag} \\
-s {conf["step"]} --datatier ALCARECO --eventcontent ALCARECO \\
--triggerResultsProcess {trigger_results_process} --nThreads 8 --nStreams 8 -n -1 \\
--filein {str_paths} --no_exec --python_filename {python_filename}

{python_config_mods}
if cmsRun {python_filename} > {logFileName} 2>&1; then
  touch {witness_file}
  # Step 3 succeeded, now deleting Step 2 input files
{rm_express_files}
{cleanup}
else
  echo 'cmsRun failed' >> {logFileName}
  exit 1
fi

rm ALCAOUTPUT.sh

"""
            )

    def LaunchAlCaPromptJobs(self):
        """Launch ALCAOUTPUT.sh as a detached background process and update processing sets.

        Skips launching if the job directory is unset or there are no input files.
        After the launch attempt, moves processed files to self.setOfFilesProcessed
        and clears self.setOfFilesToProcess and self.setOfInputFiles.
        """
        print("I am in LaunchAlCaPromptJobs...")
        logging.info("I am in LaunchAlCaPromptJobs...")

        # Here we should launch the AlCaPrompt jobs
        # We use subprocess.Popen, since we don't want to hang waiting for this
        # to finish running. Some other loop will look at their output
        if self.jobDir != "/dev/null" and len(self.setOfInputFiles) != 0:
            with open(self.jobDir + "/stdout.log", "w", encoding="utf-8") as out:
                with open(self.jobDir + "/stderr.log", "w", encoding="utf-8") as err:
                    subprocess.Popen(
                        ["bash", "ALCAOUTPUT.sh"],
                        cwd=self.jobDir,
                        stdout=out,
                        stderr=err,
                        preexec_fn=os.setsid,  # Unix-only; detaches session
                        close_fds=True,
                    )
        else:
            print("WARNING: not launching AlCaPrompt jobs!")
            logging.info("WARNING: not launching AlCaPrompt jobs!")
            print(f"DEBUG: {self.jobDir} and {len(self.setOfInputFiles)}")
            logging.info(f"DEBUG: {self.jobDir} and {len(self.setOfInputFiles)}")

        # Now we have to move the files we just processed
        # to self.setOfFilesProcessed
        # and clear self.setOfFilesToProcess
        # and setOfInputFiles
        print("Launched jobs with:")
        logging.info("Launched jobs with:")
        print(self.setOfInputFiles)
        logging.info(self.setOfInputFiles)
        self.setOfFilesProcessed = self.setOfFilesProcessed.union(
            self.setOfFilesToProcess
        )
        self.setOfFilesToProcess = set()
        self.setOfInputFiles = set()

    def ThereAreFilesWaiting(self):
        """Return True if there are unprocessed step-2 files queued for the current run."""
        if self.waitingFiles:
            print("++ There are Files waiting!")
            logging.info("++ There are Files waiting!")
        else:
            print("++ No Files waiting...")
            logging.info("++ No Files waiting...")
        return self.waitingFiles

    def ThereAreEnoughFiles(self):
        """Return True if the number of pending step-2 files meets the configured minimum."""
        if self.enoughFiles:
            print("++ Enough step2 files found!")
            logging.info("++ Enough step2 files found!")
        else:
            print("++ Not enough step2 files...")
            logging.info("++ Not enough step2 files...")
        return self.enoughFiles

    def WePreparedFinalFiles(self):
        """Return True if the final file batch has already been prepared."""
        return self.preparedFinalFiles

    def ExecuteCleanup(self):
        """Write allStep2FilesProcessed.log and record this run in setOfRunsProcessed
        when the final batch is done."""
        print("I am in ExecuteCleanup")
        logging.info("I am in ExecuteCleanup")
        if self.preparedFinalFiles:
            print("We prepared final files, will reset the machine...")
            logging.info("We prepared final files, will reset the machine...")
            # We actually have to reset the machine only when we go to NotRunning!

            # Make a log of everything that we did
            with open(self.workingDir + "/allStep2FilesProcessed.log", "w", encoding="utf-8") as f:
                for Files in sorted(self.setOfFilesProcessed):
                    f.write(str(Files) + "\n")
            # Add the run we have just seen to our memory
            # If is easier to just add the "run" prefix here
            self.setOfRunsProcessed.add("run" + self.runNumber)
            print(self.setOfRunsProcessed)
            logging.info(self.setOfRunsProcessed)

    def ResetTheMachine(self):
        """Reset all instance state to defaults and reload configuration from disk.

        Reads the calibration YAML and ngtParameters.jsn to restore SCRAM_ARCH,
        CMSSW_VERSION, GLOBAL_TAG and other parameters, and clears all file-tracking
        sets so the machine is ready to latch onto a new run.
        """
        print("Machine reset!")
        logging.info("Machine reset!")
        self.runNumber = 0
        self.startTime = 0
        self.timeoutInSeconds = 8 * 60 * 60  # 8 hours
        self.minimumFiles = 1
        self.maximumFiles = 5
        self.requestMinimumFiles = True
        self.waitingFiles = False
        self.enoughFiles = False
        self.workingDir = "/dev/null"
        self.jobDir = "/dev/null"
        self.alcaJobNumber = 0
        self.preparedFinalFiles = False

        self.calib_config = _load_calibration_config(self.calibration_name)

        # Read some configurations
        config = _load_ngt_parameters()
        self.scramArch = config["SCRAM_ARCH"]
        self.cmsswVersion = config["CMSSW_VERSION"]
        self.globalTag = config["GLOBAL_TAG"]
        self.dataBasePath = config.get("DATA_BASE_PATH", "/data/ngt")
        self.pathWhereFilesAppear = os.path.join(self.dataBasePath, self.calibration_name) + "/"

        self.setOfFilesObserved = set()
        self.setOfFilesToProcess = set()
        self.setOfInputFiles = set()
        self.setOfFilesProcessed = set()
        self.setOfExpectedOutputs = set()

    def __init__(self, name, calibration_name):
        """Initialise the NGTLoopStep3 finite-state machine.

        Sets the instance name and calibration workflow, initialises the set of
        already-processed runs, resets all state variables via ResetTheMachine,
        and registers all FSM states and transitions.
        """

        # No anonymous FSMs in my watch!
        self.name = name
        self.calibration_name = calibration_name

        self.runNumber = 0
        self.startTime = datetime.now(timezone.utc)
        self.timeoutInSeconds = 0
        self.minimumFiles = 1
        self.maximumFiles = 5
        self.requestMinimumFiles = True
        self.waitingFiles = False
        self.enoughFiles = False
        self.pathWhereFilesAppear = ""
        self.dataBasePath = ""
        self.workingDir = ""
        self.jobDir = ""
        self.alcaJobNumber = 0
        self.preparedFinalFiles = False
        self.calib_config = {}
        self.scramArch = ""
        self.cmsswVersion = ""
        self.globalTag = ""
        self.setOfFilesObserved = set()
        self.setOfFilesToProcess = set()
        self.setOfInputFiles = set()
        self.setOfFilesProcessed = set()
        self.setOfExpectedOutputs = set()

        print(f"We are processing {self.calibration_name}.")
        logging.info(f"We are processing {self.calibration_name}.")
        self.setOfRunsProcessed = set()
        self.ResetTheMachine()

        # Initialize the state machine
        self.machine = Machine(
            model=self, states=NGTLoopStep3.states, queued=True, initial="NotRunning"
        )

        # Add some transitions. We could also define these using a static list of
        # dictionaries, as we did with states above, and then pass the list to
        # the Machine initializer as the transitions= argument.

        # If we're not running, try to start running
        self.machine.add_transition(
            trigger="TryLookForRun",
            source="NotRunning",
            dest="WaitingForStep2Files",
            conditions="NewRunAppeared",
        )
        # Otherwise, do nothing
        self.machine.add_transition(
            trigger="TryLookForRun", source="NotRunning", dest=None
        )

        # During the loop, maybe we find out we are not running any more
        # In that case, we went through the "PreparingFinalFiles" state
        # So we need to check if that happened
        self.machine.add_transition(
            trigger="ContinueAfterCleanup",
            source="CleanupState",
            dest="NotRunning",
            conditions="WePreparedFinalFiles",
        )
        # Otherwise, we go back to WaitingForStep2Files
        self.machine.add_transition(
            trigger="ContinueAfterCleanup",
            source="CleanupState",
            dest="WaitingForStep2Files",
        )

        # This is the inner loop. We go from "WaitingForStep2Files"
        # to the "CheckingFilesForProcess", and from there we
        # will go to one of three states
        self.machine.add_transition(
            trigger="TryProcessFiles",
            source="WaitingForStep2Files",
            dest="CheckingFilesForProcess",
        )

        # If we have enough Files, we go to PreparingFiles
        self.machine.add_transition(
            trigger="ContinueAfterCheckFiles",
            source="CheckingFilesForProcess",
            dest="PreparingFiles",
            conditions=["ThereAreFilesWaiting", "ThereAreEnoughFiles"],
        )

        # If we don't have enough Files, but we are still running,
        # more Files will come. We go to WaitingForStep2Files,
        # but only if we still have time!
        self.machine.add_transition(
            trigger="ContinueAfterCheckFiles",
            source="CheckingFilesForProcess",
            dest="WaitingForStep2Files",
            conditions=["RunIsNotComplete", "StillHaveTime"],
        )

        # If we don't have enough Files, and we are not still running,
        # no more Files will come. We go to PreparingFinalFiles
        self.machine.add_transition(
            trigger="ContinueAfterCheckFiles",
            source="CheckingFilesForProcess",
            dest="PreparingFinalFiles",
        )

        # In any case, prepare the AlCAPrompt jobs
        self.machine.add_transition(
            trigger="TryPrepareALCAPROMPTJobs",
            source="PreparingFiles",
            dest="PreparingAlCaPromptJobs",
        )
        self.machine.add_transition(
            trigger="TryPrepareALCAPROMPTJobs",
            source="PreparingFinalFiles",
            dest="PreparingAlCaPromptJobs",
        )

        # And launch them!
        self.machine.add_transition(
            trigger="TryLaunchALCAPROMPTJobs",
            source="PreparingAlCaPromptJobs",
            dest="LaunchingAlCaPromptJobs",
        )
        self.machine.add_transition(
            trigger="ContinueToCleanup",
            source="LaunchingAlCaPromptJobs",
            dest="CleanupState",
        )

        # All other triggers take you from WaitingForStep2Files to WaitingForStep2Files if need be
        self.machine.add_transition(
            trigger="TryPrepareALCAPROMPTJobs",
            source="WaitingForStep2Files",
            dest="WaitingForStep2Files",
        )
        self.machine.add_transition(
            trigger="TryLaunchALCAPROMPTJobs",
            source="WaitingForStep2Files",
            dest="WaitingForStep2Files",
        )
        self.machine.add_transition(
            trigger="ContinueToCleanup",
            source="WaitingForStep2Files",
            dest="WaitingForStep2Files",
        )
        self.machine.add_transition(
            trigger="ContinueAfterCleanup",
            source="WaitingForStep2Files",
            dest="WaitingForStep2Files",
        )


def main():
    """Parse CLI args, set up logging, and run the Step 3 FSM loop forever."""
    cli_args = parser.parse_args()

    _setup_logging("NGTLoopStep3", cli_args.calibration)

    loop = NGTLoopStep3("Step3", cli_args.calibration)

    sleep_time = int(os.environ.get("NGT_LOOP_SLEEP_SECONDS", 60))

    while True:
        # pylint: disable=no-member
        while loop.state == "NotRunning":
            time.sleep(
                sleep_time
            )  # Should be close to 60 for deployment, close to 1 for testing
            loop.TryLookForRun()

        while loop.state == "WaitingForStep2Files":
            loop.TryProcessFiles()
            time.sleep(sleep_time)
            loop.ContinueAfterCheckFiles()
            time.sleep(sleep_time)
            loop.TryPrepareALCAPROMPTJobs()
            time.sleep(sleep_time)
            loop.TryLaunchALCAPROMPTJobs()
            time.sleep(sleep_time)
            loop.ContinueToCleanup()
            time.sleep(1)
            loop.ContinueAfterCleanup()
            time.sleep(1)


if __name__ == "__main__":
    main()

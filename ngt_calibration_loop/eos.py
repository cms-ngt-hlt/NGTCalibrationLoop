"""EOS file discovery: `xrdfs ls` for which files there are, edmFileUtil for the lumisections in each.

Ported from NGTLoopStep2.py's edmFileUtilCommand/GetListOfAvailableFiles/LSavailable methods as functions of an
explicit path, rather than of instance attributes. Unlike them, edmFileUtil reads a file once per process
(`lumisections`), not on every look.
"""

import functools
import logging
import re
import subprocess

from . import config

EOS_PREFIX = "root://eoscms.cern.ch/"
# A row of `edmFileUtil --eventsInLumi`: run, lumisection, events.
_LUMISECTION_ROW = re.compile(r"^\s*\d+\s+(\d+)\s+", re.MULTILINE)


class UnreadableFile(Exception):
    """edmFileUtil couldn't read the file: it's broken, or can't be reached just now."""


def input_prefix():
    """What goes before an input file's path for the tools that read it: ngtParameters.jsn's INPUT_URL_PREFIX, by
    default EOS through xrootd. `file:` reads it from a local or mounted filesystem instead, such as the live-test
    setup's fake EOS, a directory, and any real file staged into it."""
    return config.load_ngt_parameters().get("INPUT_URL_PREFIX", EOS_PREFIX)


def edm_file_util(filename):
    """Run edmFileUtil on a single EOS file and return the completed subprocess result."""
    cmd = ["edmFileUtil", input_prefix() + filename, "--eventsInLumi"]
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)


@functools.lru_cache(maxsize=16384)
def lumisections(filename):
    """The lumisections in one EOS file, from edmFileUtil. Asked once per process for a file it could read, which
    doesn't change: the file watcher looks at every file of its run on every poll. UnreadableFile isn't remembered,
    so a file that can't be read yet is tried again next time."""
    output = edm_file_util(filename).stdout
    if "ERR" in output:
        raise UnreadableFile(filename)
    return frozenset(int(match.group(1)) for match in _LUMISECTION_ROW.finditer(output))


def available_files(path_where_files_appear):
    """{file: its lumisections} for every file at path_where_files_appear on EOS that edmFileUtil can read."""
    logging.info(f"available_files: using path {path_where_files_appear}")

    if not path_where_files_appear:
        logging.critical("path_where_files_appear is not set. Cannot list files.")
        return {}

    cmd = f"xrdfs {input_prefix()} ls {path_where_files_appear}"
    logging.info(f"Running command: {cmd}")

    result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=False)

    logging.info(f"Command stdout:\n{result.stdout}")
    logging.info(f"Command stderr:\n{result.stderr}")

    if result.returncode != 0:
        logging.warning(
            "xrdfs command failed with return code %s\nOutput:\n%s\nError:\n%s",
            result.returncode, result.stdout, result.stderr,
        )

    available = {}
    for file in result.stdout.strip().splitlines():
        try:
            available[file] = lumisections(file)
        except UnreadableFile:
            logging.warning(f"Following file won't be processed(skipping): {file}")
    return available

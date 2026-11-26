"""The one place for a calibration's own logic about when to harvest: a hook that can veto a harvest.

The planner (harvest_plan.plan_harvests) asks a calibration's hook about every window its rules say is due: after the
window and threshold rules, before deduplication, and nowhere else.

    hook(candidate, state, policy) -> bool

- candidate, a harvest_plan.HarvestCandidate: `window` (`start`, `end`, and `kind`: "grid", "rolling" or "run_end"),
  `files` (the Step 3 outputs it would harvest), `lumisections_available` (the window's LS available), `percent` (of
  the window's LS), `threshold` (the min_available_percent entry it reached), `run_end` (whether it's the run-end
  window) and `previous` (the window's earlier harvest records);
- state, the harvest_plan.RunState it was planned from: the run's outputs, what's in flight, whether it has ended;
- policy, the calibration's harvest_plan.HarvestPolicy.

True lets the window through. False vetoes it for this pass only: the next pass offers it again. A vetoed rolling
window also ends the pass's rolling windows there, so that none after it moves the rolling end past it. A new rolling
window that's a full tile of the harvest_interval's max is past the deadline: the hook isn't asked about it. A hook should
only look, and change nothing: it can be asked about the same window again, in a pass that plans nothing
(harvest_plan.close_finished_runs checks a run that way before it closes it).

A calibration names its hook in its YAML, as any importable "module:function", which is imported when the policy is
read, so that a wrong one fails there:

    step_4_config:
      harvest:
        trigger_hook: "ngt_calibration_loop.harvest_hooks:only_at_run_end"
"""


def always(candidate, state, policy):  # pylint: disable=unused-argument
    """The default: every window the rules let through is harvested."""
    return True


def only_at_run_end(candidate, state, policy):  # pylint: disable=unused-argument
    """Tier-0-like: only the run-end window, once the run is over."""
    return candidate.run_end

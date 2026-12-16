"""Usage goals: run-planner's goals.ini, read only. A pool with an active spend goal is judged against that goal.

    [claude]
    mode = spend
    to = 100                      ; target percent USED (missing means 100)
    by = 2026-12-16T03:00:00Z     ; deadline
    set = 2026-12-15T19:45:00Z
    owner_said = use it all before the reset

The file is read exactly as run-planner reads it, so both tools always agree on whether a pool has a goal: a
goal is active only when mode is spend, 0 < to <= 100 and by is a future ISO time. Anything else (no file, an
unreadable file, a bad value, a past deadline) means no goal: the pool keeps the default save behaviour.

The verdict (behind, early, reached) is run-planner's when `runplan usage --json` carries one for the same goal;
its burn comes from real plan readings, so it counts other machines and cloud sessions. Without it, or when it is
unknown (no burn measured yet), the log ledger judges the log pool from this machine's logs only.
"""
import configparser
import math

from . import runplan_home
from .alerts import finding
from .util import fmt_duration, iso_utc, local_day_hm, parse_iso

VERDICT_KEYS = ("status", "to_spend", "needed_hr", "rate_hr", "rate_span_s", "unused", "early_s", "by_text")
GOAL_NOTE = "The goal is the owner's (runplan goal); the watcher never sets one."
PLANNER_SPAN_S = 3600  # run-planner looks back at least an hour for a goal's burn (assumed when it gives no span)
LOG_SPAN_S = 3600      # the log ledger's burn is the last hour of this machine's logs


def goals_path():
    return runplan_home() / "goals.ini"


def _parser():
    # As run-planner: every section is one pool, and a private default section keeps [DEFAULT] from leaking.
    return configparser.ConfigParser(interpolation=None, default_section="~runplan-defaults~")


def parse_goal(sec, now):
    """One goals.ini section -> {"mode", "to", "by", "by_ts", "set", "owner_said"}, or None when not an active goal."""
    if (sec.get("mode") or "").strip().lower() != "spend":
        return None
    try:
        to = float(sec.get("to", "100"))
    except (ValueError, TypeError):
        return None
    by_ts = parse_iso(sec.get("by"))
    if by_ts is None or not math.isfinite(to) or not 0 < to <= 100 or by_ts <= now:
        return None
    return {"mode": "spend", "to": to, "by": iso_utc(by_ts), "by_ts": by_ts,
            "set": sec.get("set", ""), "owner_said": sec.get("owner_said", "")}


def load_goals(now, path=None):
    """{pool: goal} for every active goal. Never raises."""
    cp = _parser()
    try:
        cp.read(path or goals_path(), encoding="utf-8")
    except (configparser.Error, OSError, UnicodeError):
        return {}
    out = {}
    for name in cp.sections():
        try:
            g = parse_goal(cp[name], now)
        except (configparser.Error, ValueError, OverflowError):
            g = None
        if g:
            out[name] = g
    return out


def goal_for(goals, pool):
    """The active goal for a pool name (exact match, as run-planner), or None."""
    return (goals or {}).get(pool) if pool else None


def with_verdict(goal, planner_goal):
    """Our goal plus run-planner's verdict when its goal object is the same goal (same to and deadline)."""
    g = dict(goal)
    if (isinstance(planner_goal, dict) and planner_goal.get("status")
            and _num(planner_goal.get("to")) == goal["to"]
            and _num(planner_goal.get("by_ts")) is not None and abs(_num(planner_goal["by_ts"]) - goal["by_ts"]) < 1):
        g.update({k: planner_goal.get(k) for k in VERDICT_KEYS})
        g["verdict"] = "runplan"
    return g


def judged_by_planner(goal):
    """True when run-planner's verdict for this goal is known; it is then the one judge. An unknown verdict (no burn
    measured yet) counts as none: if it stood the fallbacks down, neither judge would speak until it had a burn."""
    return isinstance(goal, dict) and goal.get("verdict") == "runplan" and goal.get("status") != "unknown"


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return float(v)


def active(goal, now):
    """The goal if it is still an active spend goal at `now` (a deadline can pass between read and judge)."""
    if isinstance(goal, dict) and goal.get("mode") == "spend" and (goal.get("by_ts") or 0) > now:
        return goal
    return None


def behind_held(goal, now, grace_min, measured_from):
    """True while goal.behind waits, for either of two reasons, both counted from the goal's set time:
    - the grace period: the goal is younger than grace_min minutes (the owner declares the sprint, then starts lanes);
    - the burn behind the verdict was measured from before the goal was set (measured_from < set), so idle time from
      before the sprint pulls it down.
    An unreadable or future set holds nothing (no grace, no wait), so a bad value cannot hold it forever."""
    set_ts = parse_iso(goal.get("set"))
    if set_ts is None or set_ts > now:
        return False
    return now - set_ts < grace_min * 60 or measured_from < set_ts


def keep(reserve, goal):
    """What a pool keeps: its reserve on save; under a spend goal 100 - to, never more than the reserve."""
    return min(reserve, 100.0 - goal["to"]) if goal else reserve


# ---------------------------------------------------------------- findings

def _retire(f, goal):
    f["retire_at"] = goal["by_ts"]  # past the deadline the key retires without a "back under the line" notice
    return f


def reached_finding(pool, used, goal, now, basis):
    return _retire(finding(
        f"goal.reached:{pool}", "info",
        f"{pool.capitalize()} is at {used:.0f}% used, at or past its {goal['to']:g}% spend goal "
        f"(deadline {local_day_hm(goal['by_ts'], now)}).",
        facts={"rule": "pool at or past its spend goal's target",
               "inputs": {"used": f"{used:g}% ({basis})", "goal": f"spend to {goal['to']:g}% by {goal['by']}"},
               "notes": [GOAL_NOTE]}), goal)


def behind_finding(pool, severity, rate, unused, needed, goal, now, facts):
    return _retire(finding(
        f"goal.behind:{pool}", severity,
        f"{pool.capitalize()} is using {rate:.1f} points an hour; at that rate {unused:.0f} points of its "
        f"{goal['to']:g}% goal are unused by {local_day_hm(goal['by_ts'], now)}. The goal needs {needed:.1f} an hour.",
        facts=facts, suggest="runwatch status"), goal)


def early_finding(pool, rate, early_s, goal, now, facts):
    hits = goal["by_ts"] - early_s
    return _retire(finding(
        f"goal.early:{pool}", "info",
        f"{pool.capitalize()} reaches its {goal['to']:g}% goal at {local_day_hm(hits, now)} at {rate:.1f} points an "
        f"hour, {fmt_duration(early_s)} before the {local_day_hm(goal['by_ts'], now)} deadline.",
        facts=facts), goal)


def judge_verdict(pool, st, goal, cfg, now):
    """Findings from run-planner's verdict for one pool (the one judge when the planner gave one)."""
    status = goal.get("status")
    left = st.get("left")
    if status == "reached":
        used = 100.0 - left if isinstance(left, (int, float)) else goal["to"]
        return [reached_finding(pool, used, goal, now, "run-planner verdict")]
    rate, span = _num(goal.get("rate_hr")), _num(goal.get("rate_span_s"))
    if rate is None:
        return []
    short, early_min = cfg.num("usage", "goal_short", 10), cfg.num("usage", "goal_early", 30)
    grace = cfg.num("usage", "goal_grace", 30)
    facts = {"rule": "run-planner's goal verdict, raised past the watcher's notification floor",
             "inputs": {"goal": f"spend to {goal['to']:g}% by {goal['by']}", "verdict": status,
                        "burn": f"{rate:g} pts/h over {fmt_duration(span)} of plan readings (run-planner)",
                        "needed": f"{goal.get('needed_hr')} pts/h", "to spend": f"{goal.get('to_spend')} points"},
             "notes": ["The verdict and its burn are run-planner's, from real plan readings (all machines and sessions).",
                       GOAL_NOTE]}
    unused, needed, early_s = _num(goal.get("unused")), _num(goal.get("needed_hr")), _num(goal.get("early_s"))
    measured_from = now - (span if span is not None else PLANNER_SPAN_S)  # where run-planner's burn starts
    if (status == "behind" and unused is not None and needed is not None and unused > short
            and not behind_held(goal, now, grace, measured_from)):
        return [behind_finding(pool, "warn", rate, unused, needed, goal, now,
                               {**facts, "thresholds": {"goal_short": [short, cfg.source("usage", "goal_short")],
                                                        "goal_grace": [grace, cfg.source("usage", "goal_grace")]}})]
    if status == "early" and early_s is not None and early_s > early_min * 60:
        return [early_finding(pool, rate, early_s, goal, now,
                              {**facts, "thresholds": {"goal_early": [early_min, cfg.source("usage", "goal_early")]}})]
    return []

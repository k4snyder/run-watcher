"""Usage goals: run-planner's goals.ini, read only. A pool with an active spend goal is judged against that goal.

    [claude]
    mode = spend
    to = 100                      ; target percent USED
    by = 2026-12-16T03:00:00Z     ; deadline
    set = 2026-12-15T19:45:00Z
    owner_said = use it all before the reset

A goal is active only when mode is spend, 0 < to <= 100 and by is a future ISO time. Anything else (no file, an
unreadable file, a bad value, a past deadline) means no goal: the pool keeps the default save behaviour.
"""
import configparser
import math

from . import runplan_home
from .util import parse_iso


def goals_path():
    return runplan_home() / "goals.ini"


def parse_goal(sec, now):
    """One goals.ini section -> {"mode", "to", "by", "by_ts", "set", "owner_said"}, or None when not an active goal."""
    try:
        if str(sec.get("mode", "")).strip().lower() != "spend":
            return None
        to = float(str(sec.get("to", "")).strip().rstrip("%"))
        if not math.isfinite(to) or not 0 < to <= 100:
            return None
        by = str(sec.get("by", "")).strip()
        by_ts = parse_iso(by)
        if by_ts is None or by_ts <= now:
            return None
    except (ValueError, TypeError, OverflowError):
        return None
    return {"mode": "spend", "to": to, "by": by, "by_ts": by_ts,
            "set": str(sec.get("set", "")).strip(), "owner_said": str(sec.get("owner_said", "")).strip()}


def load_goals(now, path=None):
    """{pool: goal} for every active goal. Never raises."""
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(path or goals_path(), encoding="utf-8")
    except (configparser.Error, OSError, UnicodeError):
        return {}
    out = {}
    for name in cp.sections():
        try:
            g = parse_goal(dict(cp[name]), now)
        except (configparser.Error, ValueError):
            g = None
        if g:
            out[name.strip()] = g
    return out


def goal_for(goals, pool):
    """The active goal for a pool name (exact, then case-insensitive), or None."""
    if not goals or not pool:
        return None
    if pool in goals:
        return goals[pool]
    low = pool.lower()
    return next((g for n, g in goals.items() if n.lower() == low), None)


def active(goal, now):
    """The goal if it is still an active spend goal at `now` (a deadline can pass between read and judge)."""
    if isinstance(goal, dict) and goal.get("mode") == "spend" and (goal.get("by_ts") or 0) > now:
        return goal
    return None


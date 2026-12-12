"""Pace math for a named budget (pure): the pace line, hourly checkpoints, the no-new-work and stop lines, projections."""
import re

from .util import fmt_duration, local_hm


def parse_line(spec, start, target):
    """'90%' (share of the budget) or '85%abs' (absolute plan percent) -> plan percent."""
    s = str(spec).strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%?\s*(abs)?", s)
    if not m:
        raise ValueError(f"bad line {spec!r}: use 90% (share of the budget) or 85%abs (plan percent)")
    v = float(m.group(1))
    if m.group(2):
        return v
    return start + (target - start) * v / 100.0


def line_rate(b):
    """Points an hour the budget allows."""
    hours = (b["until_ts"] - b["start_ts"]) / 3600.0
    return (b["target"] - b["start"]) / hours if hours > 0 else None


def expected_at(b, ts):
    """Where the plan should be at ts if spent at the planned pace."""
    if ts <= b["start_ts"]:
        return b["start"]
    if ts >= b["until_ts"]:
        return b["target"]
    frac = (ts - b["start_ts"]) / (b["until_ts"] - b["start_ts"])
    return b["start"] + (b["target"] - b["start"]) * frac


def checkpoints(b, max_points=6):
    """Hourly-ish checkpoints (every 1, 2 or 3 hours, always ending at the target)."""
    hours = (b["until_ts"] - b["start_ts"]) / 3600.0
    step = 1 if hours <= max_points else 2 if hours <= max_points * 2 else 3
    out, h = [], step
    while h < hours - 0.25:
        ts = b["start_ts"] + h * 3600
        out.append((ts, expected_at(b, ts)))
        h += step
    out.append((b["until_ts"], b["target"]))
    return out


def lines(b):
    nnw = parse_line(b.get("no_new_work", "90%"), b["start"], b["target"])
    stop = parse_line(b.get("stop", "100%"), b["start"], b["target"])
    return nnw, stop


def eta(current, rate, line, now):
    """When, at rate points/hour, current reaches line. None if never or already past."""
    if rate is None or rate <= 0 or current >= line:
        return None
    return now + (line - current) / rate * 3600.0


def render_budget(pool, b, reserve=None):
    """The three lines `run start` prints, ready to paste into a run's state notes."""
    hours = (b["until_ts"] - b["start_ts"]) / 3600.0
    rate = line_rate(b)
    pts = b["target"] - b["start"]
    nnw, stop = lines(b)
    out = [f"budget: {pool} +{pts:g} points, {b['start']:.0f}% → {b['target']:.0f}% by {local_hm(b['until_ts'])} "
           f"({fmt_duration(hours * 3600)}) → ~{rate:.1f} points/hour" if rate is not None else
           f"budget: {pool} +{pts:g} points (no time left)"]
    out.append("checkpoints: " + " · ".join(f"{p:.0f}% by {local_hm(t)}" for t, p in checkpoints(b)))
    tail = f"no new work at {nnw:.0f}% · stop at {stop:.0f}%"
    if reserve is not None:
        tail += f" · plan reserve {reserve:.0f}% left"
    out.append(tail)
    return out

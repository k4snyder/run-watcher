"""Runs: one run's file (runs/<name>.ini), with a named budget or watch only, started, listed, shown and ended."""
import configparser
import datetime as dt
import json
import os
import re
import sys
import time
from pathlib import Path

from . import state_dir
from .brake import valid_name
from .pace import line_rate, lines, render_budget
from .util import atomic_write, fmt_duration, iso_utc, local_hm, parse_iso, parse_minutes, parse_reset

BUDGET_RX = re.compile(r"([A-Za-z0-9_.-]+):(\+)?(\d+(?:\.\d+)?)(%)?$")
_REL_DUR_RX = re.compile(r"^\+?\s*(?:\d+(?:\.\d+)?\s*[dhms]\s*)+$", re.I)
MIN_RATE_SECONDS = 300
STILL_WATCHED = "lanes, worktrees, PIDs and the brake are still watched"


class RunError(SystemExit):
    def __init__(self, msg):
        super().__init__(2)
        self.msg = msg

    def __str__(self):
        return self.msg


def runs_dir():
    return state_dir() / "runs"


def run_path(name):
    return runs_dir() / f"{name}.ini"


def parse_budget_arg(s):
    """'claude:+20' -> ('claude', 'add', 20); 'claude:28%' -> ('claude', 'to', 28)."""
    m = BUDGET_RX.match(s.strip())
    if not m or (not m.group(2) and not m.group(4)):
        raise RunError(f"run: bad --budget {s!r}; use POOL:+POINTS (claude:+20) or POOL:TARGET% (claude:28%)")
    return m.group(1), "add" if m.group(2) else "to", float(m.group(3))


def parse_until(s, now, reset_ts=None):
    s = (s or "").strip()
    if not s:
        raise RunError("run: missing --until; pass --until HH:MM, +6h, an ISO time, or reset")
    if s == "reset":
        if not reset_ts:
            raise RunError("run: --until reset needs a reading with a reset time for the pool; pass --until HH:MM (or +6h)")
        return reset_ts
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise RunError(f"run: bad --until {s!r}; use HH:MM (00:00-23:59), +6h, an ISO time, or reset")
        base = dt.datetime.fromtimestamp(now)
        cand = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand.timestamp() <= now:
            cand += dt.timedelta(days=1)
        return cand.timestamp()
    if _REL_DUR_RX.match(s):
        mins = parse_minutes(s.lstrip("+").strip())
        if mins <= 0:
            raise RunError(f"run: --until duration must be positive, got {s!r}")
        return now + mins * 60.0
    ts = parse_iso(s)
    if ts is None:
        raise RunError(f"run: bad --until {s!r}; use HH:MM, +6h, an ISO time, or reset")
    return ts


def watch_only_line(run, now=None):
    """What `run start` prints for a run that was opened without a budget."""
    now = time.time() if now is None else now
    return (f"watch only until {local_hm(run['until_ts'])} ({fmt_duration(run['until_ts'] - now)}): "
            f"no budget, so no pace line; {STILL_WATCHED}")


def reserve_warnings(run):
    """Return warning lines for any budget whose target breaches its plan reserve (100 - target < reserve)."""
    out = []
    for pool, b in (run.get("budgets") or {}).items():
        reserve = b.get("reserve")
        if reserve is None:
            continue
        left = 100.0 - float(b["target"])
        if left < float(reserve):
            if left < 0:
                out.append(f"warning: {pool} target {b['target']:g}% exceeds 100% of plan (plan reserve is {reserve:g}% left)")
            else:
                out.append(f"warning: {pool} target {b['target']:g}% leaves {left:g}% (< {reserve:g}% plan reserve)")
    return out


def _list(v):
    return [x.strip() for x in re.split(r"[\n,]", v or "") if x.strip()]


def start_run(name, budgets, until, readings, now=None, window=None, no_new_work=None, stop=None,
              plan=None, plan_pools=None, worktrees=(), lanes=(), workflow="", pids=(), reserves=None, force=False):
    """readings: {pool: {"used": pct, "reset_ts": ts|None}}. Writes runs/<name>.ini and returns the run.

    With no budgets the run is watch only and needs an explicit end time: there is no pool to take a reset from.
    window, no_new_work and stop shape a budget. None means not given (weekly, 90%, 100%); a watch-only run
    refuses them when given, so they are never silently dropped or stored without a budget."""
    now = time.time() if now is None else now
    if not valid_name(name) or name == "all":
        raise RunError(f"run: bad name {name!r} (letters, digits, _ . -, up to 40)")
    p = run_path(name)
    if p.exists() and not force:
        raise RunError(f"run: {name} is already open; `runwatch run end {name}` first")
    budgets = list(budgets or [])
    until_max = now
    if not budgets:
        given = [f for f, v in (("--window", window), ("--no-new-work", no_new_work), ("--stop", stop)) if v is not None]
        if given:
            said = given[0] if len(given) == 1 else ", ".join(given[:-1]) + " and " + given[-1]
            raise RunError(f"run: {said} {'needs' if len(given) == 1 else 'need'} a --budget")
        if not (until or "").strip():
            raise RunError("run: with no --budget, pass --until HH:MM, +6h or an ISO time")
        if until.strip() == "reset":
            raise RunError("run: --until reset needs a --budget pool; with no --budget, pass --until HH:MM, +6h or an ISO time")
        until_max = parse_until(until, now, None)
        if until_max <= now:
            raise RunError(f"run: --until {until.strip()} is already past; a watch-only run needs an end time ahead")
    window = "weekly" if window is None else window
    no_new_work = "90%" if no_new_work is None else no_new_work
    stop = "100%" if stop is None else stop
    cp = configparser.ConfigParser(interpolation=None)
    cp["run"] = {"name": name, "started": iso_utc(now), "started_ts": f"{now:.0f}", "window": window,
                 "workflow": workflow or "", "plan": str(plan or ""), "pools": ", ".join(plan_pools or []),
                 # Absolute, against the caller's folder: the watcher and the hooks read them from other folders.
                 "worktrees": "\n".join(os.path.abspath(Path(w).expanduser()) for w in worktrees),
                 "lanes": "\n".join(lanes), "pids": ", ".join(str(x) for x in pids)}
    for spec in budgets:
        pool, how, val = parse_budget_arg(spec)
        r = (readings or {}).get(pool)
        if not r or r.get("used") is None:
            raise RunError(f"run: no reading for {pool}; pass --reading {pool}:<percent used> or install the probe")
        start = float(r["used"])
        target = start + val if how == "add" else val
        if target <= start:
            raise RunError(f"run: budget for {pool} ends at {target:g}%, which is not above the {start:g}% used now")
        u = parse_until(until, now, r.get("reset_ts"))
        b = {"start": start, "target": target, "start_ts": now, "until_ts": u, "no_new_work": no_new_work, "stop": stop}
        lines(b)  # validates the line specs
        cp[f"budget.{pool}"] = {"start": f"{start:g}", "target": f"{target:g}", "start_ts": f"{now:.0f}",
                                "until": iso_utc(u), "until_ts": f"{u:.0f}", "window": window,
                                "no_new_work": no_new_work, "stop": stop,
                                "reserve": f"{(reserves or {}).get(pool, 15):g}"}
        until_max = max(until_max, u)
    cp["run"]["until"] = iso_utc(until_max)
    cp["run"]["until_ts"] = f"{until_max:.0f}"
    p.parent.mkdir(parents=True, exist_ok=True)
    from io import StringIO
    buf = StringIO()
    cp.write(buf)
    atomic_write(p, buf.getvalue())
    run = load_run(name)
    for w in run.get("warnings") or []:
        print(w, file=sys.stderr)
    return run


def _from_cp(cp, path):
    r = dict(cp["run"])
    run = {"name": r.get("name") or Path(path).stem, "path": str(path),
           "started_ts": float(r.get("started_ts") or 0), "until_ts": float(r.get("until_ts") or 0),
           "window": r.get("window", "weekly"), "workflow": r.get("workflow", ""), "plan": r.get("plan", ""),
           "pools": _list(r.get("pools")), "worktrees": _list(r.get("worktrees")), "lanes": _list(r.get("lanes")),
           "pids": [int(x) for x in _list(r.get("pids")) if x.isdigit()], "budgets": {}}
    for sec in cp.sections():
        if sec.startswith("budget."):
            s = cp[sec]
            run["budgets"][sec[7:]] = {"start": float(s["start"]), "target": float(s["target"]),
                                       "start_ts": float(s.get("start_ts") or run["started_ts"]),
                                       "until_ts": float(s.get("until_ts") or run["until_ts"]),
                                       "window": s.get("window", run["window"]),
                                       "no_new_work": s.get("no_new_work", "90%"), "stop": s.get("stop", "100%"),
                                       "reserve": float(s.get("reserve", 15))}
    run["warnings"] = reserve_warnings(run)
    return run


def load_run(name):
    p = run_path(name)
    if not p.exists():
        raise RunError(f"run: no open run named {name}")
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(p, encoding="utf-8")
        return _from_cp(cp, p)
    except (configparser.Error, KeyError, ValueError) as e:
        raise RunError(f"run: {p}: {e}")


def list_runs():
    d = runs_dir()
    out = []
    if d.is_dir():
        for p in sorted(d.glob("*.ini")):
            try:
                out.append(load_run(p.stem))
            except RunError:
                continue
    return out


def describe(run, now=None):
    now = time.time() if now is None else now
    head = f"{run['name']} · started {local_hm(run['started_ts'])} · until {local_hm(run['until_ts'])}"
    left = run["until_ts"] - now
    if left > 0:
        head += f" ({fmt_duration(left)} left)"
    else:
        head += " (past its end)"
    out = [head]
    for pool, b in run["budgets"].items():
        out += render_budget(pool, b, b.get("reserve"))
    if not run["budgets"]:
        out.append(f"budget: none (watch only); {STILL_WATCHED}")
    for w in reserve_warnings(run):
        out.append(w)
    if run["worktrees"]:
        out.append("worktrees: " + ", ".join(run["worktrees"]))
    if run["lanes"]:
        out.append("lanes: " + ", ".join(run["lanes"]))
    return out


def end_run(name, readings=None, now=None):
    """Target vs actual per pool, then archive the run file."""
    now = time.time() if now is None else now
    run = load_run(name)
    summary = []
    for pool, b in run["budgets"].items():
        r = (readings or {}).get(pool) or {}
        elapsed_s = max(now - b["start_ts"], 0.0)
        hours = elapsed_s / 3600.0
        row = {"pool": pool, "start": b["start"], "target": b["target"], "actual": r.get("used"),
               "hours": round(hours, 2), "line_pts_h": round(line_rate(b) or 0, 2)}
        if r.get("used") is not None:
            spent = r["used"] - b["start"]
            span = b["target"] - b["start"]
            pts_h = round(spent / hours, 2) if elapsed_s >= MIN_RATE_SECONDS and hours > 0 else None
            row.update(spent=round(spent, 1), pts_h=pts_h,
                       of_budget=round(100 * spent / span, 0) if span > 0 else 0)
        summary.append(row)
    arch = runs_dir() / "archive"
    arch.mkdir(parents=True, exist_ok=True)
    dest = arch / f"{name}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}.ini"
    Path(run["path"]).replace(dest)
    (dest.with_suffix(".json")).write_text(json.dumps({"run": run, "summary": summary, "ended": iso_utc(now)}, indent=2),
                                           encoding="utf-8")
    return run, summary, dest


def end_lines(run, summary):
    out = [f"{run['name']} ended"]
    if not run.get("budgets"):
        out.append("no budget (watch only), so there is no target to compare")
    for s in summary:
        if s.get("actual") is None:
            out.append(f"{s['pool']}: target {s['target']:.0f}%, actual unknown (no reading); line {s['line_pts_h']} points/hour")
        elif s.get("pts_h") is None:
            out.append(f"{s['pool']}: target {s['target']:.0f}%, actual {s['actual']:.0f}% "
                       f"({s['spent']:+g} points, {s['of_budget']:.0f}% of the budget) over {s['hours']:.1f} h · "
                       f"burn rate omitted (< 5 min elapsed) against a {s['line_pts_h']} line")
        else:
            out.append(f"{s['pool']}: target {s['target']:.0f}%, actual {s['actual']:.0f}% "
                       f"({s['spent']:+g} points, {s['of_budget']:.0f}% of the budget) over {s['hours']:.1f} h · "
                       f"{s['pts_h']} points/hour against a {s['line_pts_h']} line")
    return out

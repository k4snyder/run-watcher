"""Burn and spend from local Claude Code logs (ported from a usage overwatcher script; stdlib only).

Every assistant message under ~/.claude/projects/**/*.jsonl (sessions, subagents, workflow agents) carries its token
usage. The ledger tails those files by byte offset, dedupes by message id, and turns tokens into cost units at API
price ratios (input 1, cache write 5 min 1.25, 1 h 2, cache read 0.1, output 5; Haiku 0.2 and Sonnet 0.6 of Opus).
Units per plan point are calibrated from two real readings 3+ points apart within 12 h (default 6.9 M, bounded to a
factor of 3). The plan now = the newest real reading + points estimated since.

Judges here: usage.rate, usage.runout, usage.pace, usage.behind, budget.no_new_work, budget.stop, goal.behind,
goal.early, goal.reached (usage);
spend.reload_share, spend.idle_big, spend.context (spend); runs.agent_quiet, runs.brake_ignored (runs).
"""
import datetime as dt
import json
import os
import re
import time
from pathlib import Path

from ..alerts import finding
from ..brake import applies as brakes_applying
from ..goals import (LOG_SPAN_S, active as goal_active, behind_finding, behind_held, early_finding, goal_for,
                     judged_by_planner, load_goals, reached_finding)
from ..pace import expected_at, line_rate, lines
from ..util import fmt_duration, local_day_hm

UNITS_PER_POINT = 6.9e6
W = {"in": 1.0, "cw5": 1.25, "cw1": 2.0, "cr": 0.1, "out": 5.0}
MODEL_W = {"haiku": 0.2, "sonnet": 0.6}  # relative to Opus (1.0); calibration absorbs the rest
CACHE_5M_S = 300
KEEP_S = 14 * 3600
READING_RX = re.compile(r'Weekly \S all models\\",\\n\s*\\"percentUsed\\": (\d+),\\n\s*\\"resetsAt\\": \\"([^\\"]+)')
UTC = dt.timezone.utc


def parse_ts(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except (ValueError, AttributeError):
        return None


def to_dt(ts):
    return dt.datetime.fromtimestamp(ts, UTC)


def local(t):
    return t.astimezone().strftime("%a %H:%M")


CHUNK = 1 << 20      # bytes read at a time
MAX_LINE = 64 << 20  # longer lines are skipped


def _skip_line(fh):
    """Advance fh past the rest of an oversized line (to the byte after the next newline, or EOF)."""
    while True:
        chunk = fh.read(CHUNK)
        if not chunk:
            return fh.tell()
        nl = chunk.find(b"\n")
        if nl >= 0:
            pos = fh.tell() - len(chunk) + nl + 1
            fh.seek(pos)
            return pos


class Ledger:
    """Every assistant message's usage seen in the logs, deduped by message id, plus plan readings."""

    def __init__(self):
        self.msgs = {}       # id -> (t, units, reload_units, agent_key, ctx, run)
        self.readings = {}   # (t, pct) -> (t, pct, resets_at, source)
        self.offsets = {}
        self.last_seen = {}  # agent_key -> last message time (for reload detection)
        self.done_agents = {}  # agent_key -> when its journal result was seen

    def ingest_file(self, f, agent_key, run, min_t=None, max_t=None):
        key = str(f)
        try:
            size = f.stat().st_size
        except OSError:
            return
        off = self.offsets.get(key, 0)
        if size < off:
            off = 0
        if size == off:
            return
        try:
            with open(f, "rb") as fh:  # line by line: never hold a 1 MB splitlines batch or oversized lines in memory
                fh.seek(off)
                done = off
                while True:
                    raw = fh.readline(MAX_LINE)
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        if len(raw) >= MAX_LINE:
                            done = _skip_line(fh)  # a giant line with no usage in reach: drop it
                            continue
                        break  # a partial last line is read again next time
                    done += len(raw)
                    if b'"usage"' in raw:
                        self._usage_line(raw, agent_key, run, min_t=min_t, max_t=max_t)
                    if b"percentUsed" in raw:
                        self._reading_line(raw)
        except OSError:
            return
        self.offsets[key] = done

    def _usage_line(self, raw, agent_key, run, min_t=None, max_t=None):
        try:
            r = json.loads(raw)
        except ValueError:
            return
        m = r.get("message") if isinstance(r, dict) else None
        if not isinstance(m, dict):
            return
        u, mid, t = m.get("usage"), m.get("id"), parse_ts(str(r.get("timestamp") or ""))
        if not isinstance(u, dict) or not isinstance(mid, str) or not mid or t is None or mid in self.msgs:
            return
        if max_t is not None and t > max_t:
            return
        prev = self.last_seen.get(agent_key)
        if prev is None or t > prev:
            self.last_seen[agent_key] = t
        if min_t is not None and t < min_t:
            return
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0  # noqa: E731
        cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
        c1 = num(cc.get("ephemeral_1h_input_tokens"))
        c5 = num(cc.get("ephemeral_5m_input_tokens")) if cc else num(u.get("cache_creation_input_tokens"))
        cr, inp, out = num(u.get("cache_read_input_tokens")), num(u.get("input_tokens")), num(u.get("output_tokens"))
        model = str(m.get("model") or "")
        mw = next((v for k, v in MODEL_W.items() if k in model), 1.0)
        units = mw * (inp * W["in"] + c5 * W["cw5"] + c1 * W["cw1"] + cr * W["cr"] + out * W["out"])
        reload_units = 0.0
        if prev is not None and (t - prev).total_seconds() > CACHE_5M_S and (c5 + c1) > 50_000:
            reload_units = mw * (c5 * W["cw5"] + c1 * W["cw1"])
        self.msgs[mid] = (t, units, reload_units, agent_key, inp + c5 + c1 + cr, run)

    def _reading_line(self, raw):
        s = raw.decode("utf-8", "replace")
        try:
            d = json.loads(s)
            t = parse_ts(str(d.get("timestamp") or "")) if isinstance(d, dict) else None
        except ValueError:
            return
        if t is None:
            return
        for m in READING_RX.finditer(s):
            rs = parse_ts(m.group(2))
            if rs:
                self.readings[(t, int(m.group(1)))] = (t, int(m.group(1)), rs, "get_usage")

    def add_reading(self, t, pct, resets_at, source):
        """A real plan reading from a probe (claude /usage, runplan)."""
        if t is None or pct is None or resets_at is None:
            return
        newest = max((v for v in self.readings.values() if v[3] == source), default=None)
        if newest and newest[1] == pct and (t - newest[0]).total_seconds() < 900:
            return
        self.readings[(t, float(pct))] = (t, float(pct), resets_at, source)

    def prune(self, now):
        cutoff = now - dt.timedelta(seconds=KEEP_S)
        for k in [k for k, v in self.msgs.items() if v[0] < cutoff]:
            del self.msgs[k]
        newest = max(self.readings.values(), default=None)
        for k in [k for k, v in self.readings.items() if v[0] < cutoff and v is not newest]:
            del self.readings[k]
        for k in [k for k, v in self.last_seen.items() if v < cutoff]:
            del self.last_seen[k]
        for k in [k for k, v in self.done_agents.items() if v < cutoff]:
            del self.done_agents[k]
        old = cutoff.timestamp()
        for k in list(self.offsets):
            try:
                if os.path.getmtime(k) < old:  # scan() skips it now; a later write re-reads it, deduped by message id
                    del self.offsets[k]
            except OSError:
                del self.offsets[k]


def agent_identity(f):
    """(agent key, run) for a log file: a workflow agent's run is its workflow folder, else the session id."""
    parts = f.parts
    if "workflows" in parts:
        i = parts.index("workflows")
        return f.stem, parts[i + 1] if i + 1 < len(parts) else "workflow"
    if "subagents" in parts:
        i = parts.index("subagents")
        return f.stem, "session:" + parts[i - 1][:8]
    return f.stem, "session:" + f.stem[:8]


def scan(ledger, roots, since_s, now_ts=None, min_t=None, max_t=None):
    now = time.time() if now_ts is None else now_ts
    if min_t is None and since_s:
        cutoff = now - since_s
        min_t = to_dt(cutoff)
    elif min_t is not None:
        cutoff = min_t.timestamp()
    else:
        cutoff = 0
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                if not name.endswith(".jsonl"):
                    continue
                f = Path(dirpath) / name
                try:
                    if f.stat().st_mtime < cutoff:
                        continue
                except OSError:
                    continue
                if name == "journal.jsonl":
                    _journal(ledger, f)
                    continue
                key, run = agent_identity(f)
                ledger.ingest_file(f, key, run, min_t=min_t, max_t=max_t)


def _journal(ledger, f):
    try:
        with open(f, "rb") as fh:
            for raw in fh:
                if b'"result"' in raw:
                    d = json.loads(raw)
                    aid = d.get("agentId") if isinstance(d, dict) else None
                    if aid:
                        ledger.done_agents.setdefault("agent-" + str(aid), dt.datetime.now(dt.timezone.utc))
    except (OSError, ValueError):
        pass


def calibrate(ledger, at, default=UNITS_PER_POINT):
    """Units per point from the two most recent real readings 3+ points apart in the last 12 h, else the default."""
    rs = sorted(v for v in ledger.readings.values() if v[3] != "replay start" and (at - v[0]).total_seconds() < 12 * 3600 and v[0] <= at)
    for i in range(len(rs) - 1, 0, -1):
        for j in range(i - 1, -1, -1):
            dp = rs[i][1] - rs[j][1]
            if dp >= 3 and abs((rs[i][2] - rs[j][2]).total_seconds()) < 3600:
                u = sum(m[1] for m in ledger.msgs.values() if rs[j][0] <= m[0] < rs[i][0])
                upp = u / dp
                if default / 3 <= upp <= default * 3:
                    return upp, f"measured {local(rs[j][0])}-{local(rs[i][0])} ({dp:.0f} points)"
    return default, f"default {default / 1e6:.1f}M"


def assess(ledger, at, start_pct=None, reset=None, rate_max=4.0, window_s=3600, idle_min=4, idle_ctx=200_000,
           list_ctx=400_000):
    upp, cal = calibrate(ledger, at)
    msgs = [m for m in ledger.msgs.values() if m[0] <= at]
    first = min((m[0] for m in msgs), default=at)
    win_start = at - dt.timedelta(seconds=window_s)
    recent = [m for m in msgs if m[0] > win_start]
    span_s = min(window_s, (at - first).total_seconds())
    units_h = sum(m[1] for m in recent)
    reload_h = sum(m[2] for m in recent)
    rate = (units_h / upp) / (span_s / 3600) if span_s >= 1200 else None
    w20 = at - dt.timedelta(seconds=1200)
    rate20 = (sum(m[1] for m in msgs if m[0] > w20) / upp) * 3 if (at - first).total_seconds() >= 1200 else None
    readings = sorted(v for v in ledger.readings.values() if v[0] <= at)
    if readings:
        rt, rp, reset_at, src = readings[-1]
        since = sum(m[1] for m in msgs if m[0] > rt) / upp
        plan = {"pct": round(rp + since, 1), "reading_pct": rp, "reading_at": rt.isoformat(), "reading_source": src,
                "spent_since_reading": round(since, 1), "resets_at": reset_at.isoformat()}
    elif start_pct is not None:
        since = sum(m[1] for m in msgs) / upp
        reset_at = reset
        plan = {"pct": round(start_pct + since, 1), "reading_pct": start_pct, "reading_source": "replay start",
                "spent_since_reading": round(since, 1), "resets_at": reset.isoformat() if reset else None}
    else:
        reset_at, plan = None, {"pct": None, "reading_source": "no reading yet"}
    hours_to_reset = (reset_at - at).total_seconds() / 3600 if reset_at else None
    line = None
    alerts = []
    if plan["pct"] is not None and hours_to_reset and hours_to_reset > 0:
        line = max(0.0, (100 - plan["pct"]) / hours_to_reset)
    if rate is not None and rate > rate_max:
        alerts.append("rate")
    runout = None
    if rate and plan["pct"] is not None and hours_to_reset and rate > 0.5:
        h_to_100 = max(0.0, (100 - plan["pct"]) / rate)
        runout = at + dt.timedelta(hours=h_to_100)
        if h_to_100 < hours_to_reset - 1:
            alerts.append("runout")
    agents = {}
    for t, u, rl, key, ctx, run in msgs:
        a = agents.setdefault(key, {"agent": key, "run": run, "last": t, "ctx": ctx, "units_h": 0.0})
        if t >= a["last"]:
            a["last"], a["ctx"] = t, ctx
        if t > win_start:
            a["units_h"] += u
    # A run is live while any of its agents wrote in the last 10 min. A stopped run's agents look idle forever,
    # so only live runs' agents are listed.
    run_last = {}
    for a in agents.values():
        run_last[a["run"]] = max(run_last.get(a["run"], a["last"]), a["last"])
    live = [a for a in agents.values() if a["agent"] not in ledger.done_agents
            and (at - run_last[a["run"]]).total_seconds() < 600 and (at - a["last"]).total_seconds() < 3 * 3600]
    for a in live:
        a["idle_min"] = round((at - a["last"]).total_seconds() / 60, 1)
    reloading = sorted((a for a in live if a["idle_min"] >= idle_min and a["ctx"] > idle_ctx and not a["run"].startswith("session:")),
                       key=lambda a: -a["ctx"])
    biggest = sorted((a for a in live if a["ctx"] > list_ctx), key=lambda a: -a["ctx"])
    runs = {}
    for a in agents.values():
        if a["units_h"]:
            runs[a["run"]] = runs.get(a["run"], 0) + a["units_h"] / upp
    pick = lambda a: {"agent": a["agent"], "run": a["run"], "idle_min": a["idle_min"], "ctx": a["ctx"]}  # noqa: E731
    return {
        "at": at.isoformat(), "plan": plan, "calibration": cal, "units_per_point": round(upp),
        "rate_pts_h": round(rate, 2) if rate is not None else None,
        "rate20_pts_h": round(rate20, 2) if rate20 is not None else None,
        "pace_line_pts_h": round(line, 2) if line is not None else None,
        "hours_to_reset": round(hours_to_reset, 1) if hours_to_reset else None,
        "runout_at": runout.isoformat() if runout else None,
        "cache_reload_share_h": round(reload_h / units_h, 2) if units_h else 0.0,
        "units_h": round(units_h), "alerts": alerts,
        "reloading": [pick(a) for a in reloading],
        "biggest": [pick(a) for a in biggest[:5]],
        "live": [pick(a) for a in sorted(live, key=lambda a: -a["ctx"])],
        "runs_pts_h": {k: round(v, 2) for k, v in sorted(runs.items(), key=lambda kv: -kv[1])[:5]},
        "run_last": {k: v.isoformat() for k, v in run_last.items()},
        "last_msg_at": max((m[0] for m in msgs), default=None).isoformat() if msgs else None,
        "messages": len(msgs),
    }


def label_of(agent, run, root):
    """A workflow agent's label from its meta file, else its id."""
    if root and not run.startswith("session:"):
        for meta in Path(root).glob(f"*/*/subagents/workflows/{run}/{agent}.meta.json"):
            try:
                return json.loads(meta.read_text(encoding="utf-8")).get("description") or agent
            except (OSError, ValueError):
                break
    return agent


# ---------------------------------------------------------------- probe

def _claude_pool(ctx):
    names = [n for n, p in ctx["pools"].items() if p["probe"] == "claude"]
    return "claude" if "claude" in names else (names[0] if names else "claude")


def read_ledger(ctx):
    cfg, now = ctx["cfg"], ctx["now"]
    root = cfg.path_value("usage", "claude_logs")
    mem = ctx.get("mem")
    led = (mem or {}).get("ledger") or Ledger()
    if root is None or not root.exists():
        return {"absent": True, "root": str(root)}  # no Claude Code on this machine: nothing to judge, not a failure
    scan(led, [root], since_s=KEEP_S, now_ts=now)
    at = to_dt(now)
    led.prune(at)
    pool = _claude_pool(ctx)
    st = ((ctx.get("readings") or {}).get("usage") or {}).get(pool)
    if st:
        from .usage import pool_used
        u = pool_used(st, "weekly")
        if u and u.get("reset_ts"):
            src = "runplan" if st.get("via") == "runplan" else f"{st.get('source', pool)} /usage"
            led.add_reading(to_dt(min(u.get("at") or now, now)), u["used"], to_dt(u["reset_ts"]), src)
    if mem is not None:
        mem["ledger"] = led
    a = assess(led, at, rate_max=cfg.num("usage", "rate_max", 4.0), idle_min=cfg.num("spend", "idle_min", 4),
               idle_ctx=cfg.num("spend", "idle_ctx_k", 200) * 1000, list_ctx=cfg.num("spend", "context_list_k", 400) * 1000)
    a["pool"] = pool
    a["root"] = str(root)
    g = goal_for(load_goals(now), pool)
    if g:
        a["goal"] = g
    a["brakes"] = {}
    for run in ctx.get("runs") or []:  # reads stay here so judge() is pure
        stops = [e for lvl, e in brakes_applying(ctx["brake_dir"], run["name"]) if lvl == "stop"]
        if stops:
            a["brakes"][run["name"]] = min(e.get("since_ts", now) for e in stops)
    for lst in ("reloading", "biggest", "live"):
        for x in a[lst]:
            x["label"] = label_of(x["agent"], x["run"], root)
    if a.get("last_msg_at"):
        ctx.setdefault("state", {})["last_activity"] = parse_ts(a["last_msg_at"]).timestamp()
    return a


def _top(a):
    bits = []
    if a["runs_pts_h"]:
        k, v = next(iter(a["runs_pts_h"].items()))
        bits.append(f"top run {k} {v} pts/h")
    return "; ".join(bits)


def judge(a, ctx):
    if a.get("absent"):
        return []
    cfg, now = ctx["cfg"], ctx["now"]
    out = []
    pool = a.get("pool", "claude")
    P = pool.capitalize()
    p = a["plan"]
    rate, rate20, line = a["rate_pts_h"], a.get("rate20_pts_h"), a["pace_line_pts_h"]
    rate_max = cfg.num("usage", "rate_max", 4.0)
    margin = cfg.num("usage", "runout_margin", 60)
    est_note = (f"plan {p['pct']:.0f}% = {p.get('reading_pct', 0):g}% read by {p.get('reading_source', '?')} + {p.get('spent_since_reading', 0):g} "
                f"estimated from logs since" if p.get("pct") is not None else "plan percent unknown")
    base_facts = {"inputs": {"burn, last hour": f"{rate} pts/h", "burn, last 20 min": f"{rate20} pts/h",
                             "plan": est_note, "units per point": a["calibration"],
                             "cache reload share": a["cache_reload_share_h"]},
                  "notes": ["Use on other machines, web chats and cloud sessions is not in local logs; the next real reading corrects it."]}
    top = _top(a)
    goal = goal_active(a.get("goal"), now)
    if goal:  # a spend goal: a fast burn is the plan; judge the quota left unused at the deadline instead
        out.extend(_goal_judge(a, goal, ctx, base_facts))
    if rate is not None and rate > rate_max and not goal:
        out.append(finding(f"usage.rate:{pool}", "crit",
                           f"{P} burned {rate:.1f} points in the last hour, over the {rate_max:g} a-hour ceiling"
                           + (f"; {top}." if top else "."),
                           facts={**base_facts, "rule": "burn over the last 60 min above rate_max",
                                  "thresholds": {"rate_max": [rate_max, cfg.source("usage", "rate_max")]}},
                           suggest="runwatch status"))
    if rate and p.get("pct") is not None and a.get("hours_to_reset") and rate > 0.5 and not goal:
        h_to_100 = max(0.0, (100 - p["pct"]) / rate)
        early_h = a["hours_to_reset"] - h_to_100
        if early_h * 60 > margin:
            runout = to_dt(now) + dt.timedelta(hours=h_to_100)
            out.append(finding(f"usage.runout:{pool}", "crit",
                               f"{P} is burning {rate:.1f} points an hour" + (f" against a {line:.1f} line" if line is not None else "") + " and runs out "
                               + f"{local(runout)}, {fmt_duration(early_h * 3600)} before reset" + (f"; {top}." if top else "."),
                               facts={**base_facts, "rule": "at this rate the plan reaches 100% before its reset",
                                      "math": f"(100 - {p['pct']:.1f}) / {rate:.2f} = {h_to_100:.1f} h to 100%; reset in {a['hours_to_reset']} h",
                                      "thresholds": {"runout_margin": [margin, cfg.source("usage", "runout_margin")]}},
                               suggest=_brake_suggest(ctx)))
    # Named budgets for this pool.
    factor = cfg.num("usage", "pace_factor", 1.5)
    for run in ctx.get("runs") or []:
        b = (run.get("budgets") or {}).get(pool)
        if not b or p.get("pct") is None or b.get("window", "weekly") == "5h":
            continue  # 5-hour budgets are judged in usage.judge against the 5-hour window
        cur = p["pct"]
        brate = line_rate(b) or 0
        nnw, stop = lines(b)
        if cur >= stop:
            out.append(finding(f"budget.stop:{run['name']}", "crit",
                               f"{run['name']}: {P} is at {cur:.0f}%, at the run's {stop:.0f}% stop line.",
                               facts={"rule": "plan at the stop line", "inputs": {"plan": est_note},
                                      "thresholds": {"stop": [b.get("stop"), run.get("path")]}},
                               suggest=f"runwatch brake set {run['name']} --why \"stop line\""))
        elif cur >= nnw:
            out.append(finding(f"budget.no_new_work:{run['name']}", "warn",
                               f"{run['name']}: {P} is at {cur:.0f}%, past the no-new-work line ({nnw:.0f}%); stop at {stop:.0f}%.",
                               facts={"rule": "plan at the no-new-work line", "inputs": {"plan": est_note},
                                      "thresholds": {"no_new_work": [b.get("no_new_work"), run.get("path")]}},
                               suggest=f"runwatch brake set {run['name']} --hold --why \"no-new-work line\""))
        if rate is not None and rate20 is not None and brate > 0 and rate > factor * brate and rate20 > factor * brate:
            hits = now + (stop - cur) / rate * 3600 if rate > 0 and cur < stop else now
            if hits < b.get("until_ts", 0):
                early = b["until_ts"] - hits
                out.append(finding(f"usage.pace:{pool}", "warn",
                                   f"{P} is burning {rate:.1f} points an hour against a {brate:.1f} line; at this rate it "
                                   f"reaches the stop line ({stop:.0f}%) at {local_day_hm(hits, now)}, {fmt_duration(early)} early.",
                                   facts={**base_facts, "rule": f"burn over {factor:g}x the pace line for 20 min and the projection crosses the stop line before the run ends",
                                          "math": f"{rate:.2f} > {factor:g} x {brate:.2f}; ({stop:.1f} - {cur:.1f}) / {rate:.2f} h",
                                          "thresholds": {"pace_factor": [factor, cfg.source("usage", "pace_factor")]}},
                                   suggest=f"runwatch brake set {run['name']} --hold --why \"over pace\""))
        if b.get("target", 0) > b.get("start", 0) and now - b.get("start_ts", now) >= 3600 and now < b.get("until_ts", 0):
            exp = expected_at(b, now)
            behind = exp - cur
            if behind > 0.25 * (b["target"] - b["start"]):
                out.append(finding(f"usage.behind:{pool}", "info",
                                   f"{run['name']}: {P} is at {cur:.0f}%, {behind:.0f} points behind the {exp:.0f}% checkpoint; "
                                   f"a budget is a target, so there is room to add lanes.",
                                   facts={"rule": "spend more than 25% of the budget behind the checkpoint",
                                          "inputs": {"expected": f"{exp:.1f}%", "plan": est_note}}))
    # Spend.
    share_line = cfg.num("spend", "reload_share", 0.20)
    if rate is not None and a["cache_reload_share_h"] >= share_line and a.get("units_h", 0) > 0:
        out.append(finding("spend.reload_share", "warn",
                           f"Cache reloads were {a['cache_reload_share_h']:.0%} of the last hour's cost; idle agents are paying to re-read their context.",
                           facts={"rule": "cache reload share of the last hour", "thresholds": {"reload_share": [share_line, cfg.source("spend", "reload_share")]}}))
    for x in a["reloading"]:
        out.append(finding(f"spend.idle_big:{x['agent']}", "warn",
                           f"Agent {x.get('label', x['agent'])} ({x['run']}) has a {x['ctx'] // 1000}k context and has been idle "
                           f"{x['idle_min']:.0f} min; its next wake re-writes the whole context.",
                           facts={"rule": "live agent over idle_ctx_k idle for idle_min",
                                  "thresholds": {"idle_ctx_k": [cfg.num("spend", "idle_ctx_k", 200), cfg.source("spend", "idle_ctx_k")],
                                                 "idle_min": [cfg.num("spend", "idle_min", 4), cfg.source("spend", "idle_min")]}}))
    cw = cfg.num("spend", "context_warn_k", 300) * 1000
    for x in a["live"]:
        if x["ctx"] > cw:
            out.append(finding(f"spend.context:{x['agent']}", "warn",
                               f"Agent {x.get('label', x['agent'])} ({x['run']}) is at {x['ctx'] // 1000}k tokens of context; "
                               f"end it and start fresh from its handoff.",
                               facts={"rule": "live agent context over context_warn_k",
                                      "thresholds": {"context_warn_k": [cw / 1000, cfg.source("spend", "context_warn_k")]}}))
    # Runs: agents quiet, brake ignored (needs the run's workflow id to know its agents).
    quiet = cfg.num("runs", "agent_quiet", 15) * 60
    ign = cfg.num("runs", "brake_ignored", 10) * 60
    for run in ctx.get("runs") or []:
        wf = run.get("workflow")
        if not wf:
            continue
        lt = parse_ts(a["run_last"][wf]) if wf in a["run_last"] else None
        # No message from the run's agents yet: count quiet from when the run started.
        last = lt.timestamp() if lt else run.get("started_ts") or run.get("start_ts")
        if last is None:
            continue
        if now - last >= quiet and now < run.get("until_ts", 0):
            out.append(finding(f"runs.agent_quiet:{run['name']}", "warn",
                               f"{run['name']}: none of its agents has written for {fmt_duration(now - last)}.",
                               facts={"rule": "open run, no agent wrote for agent_quiet minutes",
                                      "thresholds": {"agent_quiet": [quiet / 60, cfg.source("runs", "agent_quiet")]}},
                               suggest=f"runwatch explain runs.agent_quiet:{run['name']}"))
        since = (a.get("brakes") or {}).get(run["name"])
        if since is not None and lt is not None:
            if now - since >= ign and last > since + ign and now - last < ign:
                sev = "crit" if last > since + 2 * ign and now - since >= 2 * ign else "warn"
                out.append(finding(f"runs.brake_ignored:{run['name']}", sev,
                                   f"{run['name']}: a stop brake has applied for {fmt_duration(now - since)} and its agents still write.",
                                   facts={"rule": "agents of a braked run still writing",
                                          "thresholds": {"brake_ignored": [ign / 60, cfg.source("runs", "brake_ignored")]}}))
    return out


def _goal_judge(a, goal, ctx, base_facts):
    """Fallback when run-planner gave no verdict, or an unknown one: goal.behind (INFO) / goal.early / goal.reached
    for the log pool, from the plan estimate and the last hour's burn in this machine's logs."""
    cfg, now = ctx["cfg"], ctx["now"]
    pool, pct, rate = a.get("pool", "claude"), a["plan"].get("pct"), a["rate_pts_h"]
    to = goal["to"]
    from .usage import pool_used
    ust = ((ctx.get("readings") or {}).get("usage") or {}).get(pool) or {}
    if judged_by_planner(ust.get("goal")):
        return []  # run-planner's known verdict is the one judge; the usage probe raises it
    if pct is None:
        return []
    u = pool_used(ust, "weekly")
    if u and u["used"] >= to:
        return []  # the usage probe already reports goal.reached from the reading itself
    if pct >= to:
        return [reached_finding(pool, pct, goal, now, "reading + log estimate")]
    if rate is None:
        return []  # under 20 minutes of data: no measured rate, so no projection
    hours_left = (goal["by_ts"] - now) / 3600
    need = (to - pct) / hours_left
    unused = to - (pct + rate * hours_left)
    short = cfg.num("usage", "goal_short", 10)
    early_min = cfg.num("usage", "goal_early", 30)
    grace = cfg.num("usage", "goal_grace", 30)
    notes = base_facts["notes"] + ["No run-planner verdict, or an unknown one: the rate is from this machine's logs "
                                   "only, so spending elsewhere is not counted. That is why goal.behind is INFO here."]
    if a.get("hours_to_reset") and a["hours_to_reset"] < hours_left:
        notes = notes + ["The plan resets before the goal's deadline; the projection ignores the reset."]
    facts = {**base_facts, "notes": notes, "inputs": {**base_facts["inputs"], "goal": f"spend to {to:g}% by {goal['by']}"}}
    if unused > short:
        if behind_held(goal, now, grace, now - LOG_SPAN_S):
            return []  # the grace, or the last hour of logs still reaches back before the goal was set
        return [behind_finding(pool, "info", rate, unused, need, goal, now,
                               {**facts, "rule": "at this machine's burn the plan ends the goal's deadline more than goal_short points under its target",
                                "math": f"{to:g} - ({pct:.1f} + {rate:.2f} x {hours_left:.1f} h) = {unused:.1f} points unused; "
                                        f"({to:g} - {pct:.1f}) / {hours_left:.1f} h = {need:.2f} pts/h needed",
                                "thresholds": {"goal_short": [short, cfg.source("usage", "goal_short")],
                                               "goal_grace": [grace, cfg.source("usage", "goal_grace")]}})]
    if rate > 0:
        h_to = (to - pct) / rate
        ahead = (hours_left - h_to) * 3600
        if ahead > early_min * 60:
            return [early_finding(pool, rate, ahead, goal, now,
                                  {**facts, "rule": "at this machine's burn the plan reaches the goal's target more than goal_early minutes before its deadline",
                                   "math": f"({to:g} - {pct:.1f}) / {rate:.2f} = {h_to:.1f} h to target; deadline in {hours_left:.1f} h",
                                   "thresholds": {"goal_early": [early_min, cfg.source("usage", "goal_early")]}})]
    return []


def _brake_suggest(ctx):
    runs = ctx.get("runs") or []
    return f"runwatch brake set {runs[0]['name']} --hold --why \"usage\"" if runs else "runwatch brake set all --hold --why \"usage\""


def summary(a, ctx):
    if a.get("absent"):
        return [("spend", "no Claude Code logs on this machine")]
    p = a["plan"]
    out = []
    pool = a.get("pool", "claude")
    if p.get("pct") is not None:
        read_at = parse_ts(p.get("reading_at")) if p.get("reading_at") else None
        txt = (f"{pool} weekly ~{p['pct']:.0f}% used (read " + (local(read_at) + " " if read_at else "")
               + f"by {p['reading_source']}, +{p['spent_since_reading']:g} estimated since)")
    else:
        txt = f"{pool} weekly unknown ({p['reading_source']})"
    if a["pace_line_pts_h"] is not None:
        txt += f" · weekly line {a['pace_line_pts_h']:.1f} pts/h"
    txt += f" · last hour {a['rate_pts_h']:.1f} pts/h" if a["rate_pts_h"] is not None else " · last hour n/a (under 20 min of data)"
    out.append(("pace", txt))
    bits = []
    if a["runs_pts_h"]:
        k, v = next(iter(a["runs_pts_h"].items()))
        bits.append(f"top run {k} {v} pts/h")
    if a["biggest"]:
        b = a["biggest"][0]
        bits.append(f"biggest {b.get('label', b['agent'])} {b['ctx'] // 1000}k ctx")
    idle = [x for x in a["live"] if x["idle_min"] >= ctx["cfg"].num("spend", "idle_min", 4)]
    bits.append(f"idle {len(idle)} agent{'s' if len(idle) != 1 else ''} over {ctx['cfg'].num('spend', 'idle_min', 4):g} min "
                f"(reload share {a['cache_reload_share_h']:.0%})")
    out.append(("spend", " · ".join(bits)))
    return out


PROBES = [{
    "name": "logs", "groups": {"usage", "spend", "runs"}, "cadence": ("usage", "logs_active", "logs_idle"),
    "read": read_ledger, "judge": judge, "summary": summary,
}]


# ---------------------------------------------------------------- replay

def _as_dt(v):
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return to_dt(v)
    return parse_ts(v)


def replay_dir(folder, start_pct, reset_iso, every=120, rate_max=4.0, since_ts=None, until_ts=None):
    """Replay a finished run's logs: when would the rate or runout alert have fired?"""
    if not every or every <= 0:
        raise ValueError("every must be positive")
    since_dt = _as_dt(since_ts)
    until_dt = _as_dt(until_ts)
    led = Ledger()
    scan(led, [Path(folder)], since_s=None, min_t=since_dt, max_t=until_dt)
    led.readings.clear()  # the replay's plan comes from --start, not readings taken later
    reset = parse_ts(reset_iso) if reset_iso else None
    times = sorted(m[0] for m in led.msgs.values())
    if not times:
        return ["no usage in that time window" if (since_dt or until_dt) else "no usage in that folder"]
    t, end, alerting, fired = times[0], times[-1], False, []
    step = dt.timedelta(seconds=every)
    while t <= end:
        a = assess(led, t, start_pct=start_pct, reset=reset, rate_max=rate_max)
        if a["alerts"] and not alerting:
            fired.append(f"{t.isoformat(timespec='minutes')} ({(t - times[0]).total_seconds() / 60:.0f} min in) "
                         f"{', '.join(a['alerts'])} at {a['rate_pts_h']} pts/h, plan ~{a['plan']['pct']}%")
        alerting = bool(a["alerts"])
        t += step
    final = assess(led, end, start_pct=start_pct, reset=reset, rate_max=rate_max)
    out = [f"run {times[0].isoformat(timespec='minutes')} -> {end.isoformat(timespec='minutes')}, "
           f"{len(led.msgs)} messages, estimated {final['plan']['spent_since_reading']} points",
           f"first alert: {fired[0] if fired else 'never'}"]
    out += [f"then: {f}" for f in fired[1:4]]
    return out

"""Usage: plan readings per pool. `runplan usage --json` when run-planner is installed, else the same zero-token
probes, vendored from run-planner (MIT, the run-planner authors): `claude -p /usage`, `agy usage --json`,
`codex app-server` account/rateLimits/read. Manual pools come from run-planner's budgets.ini.
"""
import configparser
import datetime as dt
import json
import math
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import __version__, cache_dir, runplan_home
from ..alerts import finding
from ..goals import (active as goal_active, goal_for, judge_verdict, judged_by_planner, keep as goal_keep, load_goals,
                     reached_finding, with_verdict)
from ..util import atomic_write, fmt_duration, local_day_hm, parse_reset, read_json

MIN_PROBE_GAP_S = 300
STALE_BUDGET_DAYS = 7
VENDOR_TIMEOUT = 60


# ---------------------------------------------------------------- vendored parsers (from run-planner)

def parse_claude_usage(text):
    windows, details = {}, {}
    pat = r"Current (week|session)[^(\n]*\(([^)]+)\)\s*[:\-]\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?(resets [^\n·(]+))?"
    for m in re.finditer(pat, text, re.I):
        kind, label, used = m.group(1).lower(), m.group(2).strip(), float(m.group(3))
        left = round(100.0 - used, 1)
        windows[label] = left
        details.setdefault(label, []).append({"label": kind, "left": left, "reset": (m.group(4) or "").strip()})
    for m in re.finditer(r"Current session\s*[:\-]\s*(\d+(?:\.\d+)?)% used(?:[^\n]*?(resets [^\n·(]+))?", text, re.I):
        left = round(100.0 - float(m.group(1)), 1)
        windows["session"] = left
        details["session"] = [{"label": "5h", "left": left, "reset": (m.group(2) or "").strip()}]
    if not windows:
        raise ValueError("no '% used' lines in claude /usage output")
    return {"windows": windows, "details": details, "credits": None, "note": ""}


def parse_agy_usage(data):
    windows, details = {}, {}
    for g in data["command"]["data"]["groups"]:
        buckets = [{"label": b.get("window") or b.get("id", "?"), "left": round(b["remaining_fraction"] * 100.0, 1),
                    "reset": b.get("reset_time") or ""} for b in g["buckets"]]
        if buckets:
            windows[g["name"]] = min(b["left"] for b in buckets)
            details[g["name"]] = buckets
    return {"windows": windows, "details": details, "credits": None, "note": ""}


def _codex_window(slot, minutes):
    """Codex can return a weekly limit in either slot, even on its own."""
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "weekly"
    if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
        return f"codex {slot} ({minutes} min)"
    return f"codex {slot} (duration unknown)"


def parse_codex_limits(result):
    rl = result["rateLimits"]
    windows, details = {}, {}
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if w:
            left = round(100.0 - float(w["usedPercent"]), 1)
            label = _codex_window(key, w.get("windowDurationMins"))
            windows[label] = min(left, windows.get(label, left))
            details.setdefault(label, []).append({"label": label, "left": left, "reset": w.get("resetsAt")})
    cr = rl.get("credits") or {}
    credits = float(cr["balance"]) if cr.get("hasCredits") and cr.get("balance") is not None else 0.0
    if cr.get("unlimited"):
        credits = "unlimited"
    note = "plan limit reached, running on credits" if not result.get("ordinaryUsageAllowed", True) else ""
    return {"windows": windows, "details": details, "credits": credits, "note": note}


def _quiet_flags():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW under a detached daemon


def _claude_probe_env():
    return {k: v for k, v in os.environ.items() if k != "CLAUDECODE" and not k.startswith("HERDR_")}


def probe_claude(ctx):
    exe = ctx["which"]("claude") or "claude"
    argv = [exe, "-p", "/usage", "--output-format", "json", "--no-session-persistence", "--strict-mcp-config"]
    out = ctx["runner"](argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=VENDOR_TIMEOUT, stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir(),
                        env=_claude_probe_env(), **_quiet_flags())
    if out.returncode != 0:
        raise RuntimeError(f"claude /usage exited {out.returncode}")
    return parse_claude_usage(json.loads(out.stdout).get("result") or "")


def probe_agy(ctx):
    exe = ctx["which"]("agy") or "agy"
    out = ctx["runner"]([exe, "usage", "--json"], capture_output=True, text=True, encoding="utf-8",
                        errors="replace", timeout=VENDOR_TIMEOUT, stdin=subprocess.DEVNULL, **_quiet_flags())
    if out.returncode != 0:
        raise RuntimeError(f"agy usage exited {out.returncode}")
    return parse_agy_usage(json.loads(out.stdout))


def probe_codex(ctx, timeout=20):
    """`codex app-server` JSON-RPC over stdio: account/rateLimits/read."""
    msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "runwatch", "version": __version__}}},
            {"jsonrpc": "2.0", "method": "initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"}]
    exe = ctx["which"]("codex") or "codex"
    p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         text=True, encoding="utf-8", errors="replace", **_quiet_flags())
    q = queue.Queue()

    def _reader():
        try:
            for line in p.stdout:
                q.put(line)
        except (OSError, ValueError):
            pass
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    try:
        p.stdin.write("".join(json.dumps(m) + "\n" for m in msgs))
        p.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                line = q.get(timeout=remaining)
            except queue.Empty:
                break
            if line is None:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == 2:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "codex error"))
                return parse_codex_limits(msg["result"])
        raise TimeoutError("codex app-server gave no rate limits")
    finally:
        for s in (p.stdin, p.stdout):
            try:
                if s:
                    s.close()
            except OSError:
                pass
        p.kill()
        p.wait()


VENDOR = {"claude": probe_claude, "agy": probe_agy, "codex": probe_codex}


# ---------------------------------------------------------------- reading

def _cache_path():
    return cache_dir() / "usage.json"


def _budgets():
    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(runplan_home() / "budgets.ini", encoding="utf-8")
    except configparser.Error:
        return {}
    return {s: dict(cp[s]) for s in cp.sections()}


def _vendored(ctx, pools):
    """Run the vendored probes (cached, never more often than every 5 min per CLI) -> run-planner-shaped states."""
    now = ctx["now"]
    cache = {} if ctx.get("fresh") else (read_json(_cache_path(), {}) or {})
    if not isinstance(cache, dict):
        cache = {}
    need = sorted({p["probe"] for p in pools.values() if p["probe"] in VENDOR})
    results, to_run = {}, []
    for n in need:
        e = cache.get(n)
        e = e if isinstance(e, dict) else None
        if not ctx["which"](n):
            results[n] = {"not_installed": True}
        elif e and "error" not in e and now - e.get("_ts", 0) < MIN_PROBE_GAP_S:
            results[n] = e
        else:
            to_run.append(n)
    if to_run:
        def one(n):
            try:
                return VENDOR[n](ctx)
            except Exception as e:
                return {"error": f"{type(e).__name__}: {e}"}
        with ThreadPoolExecutor(max_workers=len(to_run)) as ex:
            for n, r in zip(to_run, ex.map(one, to_run)):
                r["_ts"] = round(now, 1)
                results[n] = r
        atomic_write(_cache_path(), json.dumps({**cache, **{n: results[n] for n in to_run}}))
    budgets = _budgets()
    states = {}
    for name, p in pools.items():
        st = {"left": None, "credits": None, "source": p["probe"], "type": p["type"], "warn": "",
              "installed": True, "windows": [], "at": None}
        if p["probe"] == "manual":
            b = budgets.get(name)
            if b:
                try:
                    st["left"] = float(b["left"])
                    st["source"] = f"manual, set {b.get('set_on', '?')}"
                    st["set_on"] = b.get("set_on")
                except (KeyError, ValueError):
                    st["warn"] = f"invalid budget for {name}"
            else:
                st["warn"] = f"no budget set (runplan budget {name} <percent>)"
        elif p["probe"] == "unlimited":
            st["left"], st["source"] = 100.0, "unlimited"
        else:
            r = results.get(p["probe"], {})
            if r.get("not_installed"):
                st["installed"], st["source"] = False, "not installed"
            elif "error" in r:
                st["warn"] = f"usage check failed: {r['error']}"
            else:
                wanted = p["windows"] or list(r["windows"])
                found = [r["windows"][w] for w in wanted if w in r["windows"]]
                st["left"] = min(found) if found else None
                st["credits"] = r.get("credits")
                st["at"] = r.get("_ts")
                for w in wanted:
                    for item in (r.get("details") or {}).get(w, []):
                        lbl = f"{w} {item['label']}" if len(wanted) > 1 and item["label"] != w else item["label"]
                        st["windows"].append({"label": lbl, "left": item["left"], "reset": item.get("reset")})
                if r.get("note"):
                    st["warn"] = r["note"]
        states[name] = st
    return states


def read_usage(ctx):
    """{pool: {"left", "credits", "windows": [{label, left, reset, reset_ts}], "source", "at", "warn", "installed"}}."""
    cfg, now = ctx["cfg"], ctx["now"]
    mode = cfg.text("watch", "run_planner", "auto")
    states = None
    rp = ctx["which"]("runplan") if mode != "off" else None
    if rp:
        argv = [rp, "usage", "--json"] + (["--fresh"] if ctx.get("fresh") else [])
        try:
            out = ctx["runner"](argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                timeout=VENDOR_TIMEOUT * 2, stdin=subprocess.DEVNULL, **_quiet_flags())
            if out.returncode == 0:
                states = json.loads(out.stdout)
                if not isinstance(states, dict) or not all(isinstance(v, dict) for v in states.values()):
                    raise ValueError("runplan usage --json is not {pool: state}")
                for st in states.values():
                    st.setdefault("at", now)  # run-planner's cache is at most 5 minutes old
                    st["via"] = "runplan"
                    if not isinstance(st.get("windows"), list):
                        st["windows"] = []
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            states = None
    if states is None:
        states = _vendored(ctx, ctx["pools"])
    _merge_codex_log(states, ctx)
    last_ok = read_json(cache_dir() / "usage-last.json", {}) or {}
    if not isinstance(last_ok, dict):
        last_ok = {}
    for name, st in states.items():
        for w in st.get("windows") or []:
            rts = w.get("reset_ts")
            if isinstance(rts, (int, float)) and not isinstance(rts, bool) and math.isfinite(rts) and rts > now:
                w["reset_ts"] = float(rts)  # run-planner's own reset time: keep it rather than re-parse its text
                continue
            try:
                w["reset_ts"] = parse_reset(w.get("reset"), now)
            except (ValueError, OverflowError, TypeError):
                w["reset_ts"] = None
        if st.get("left") is not None and st.get("installed", True) and "failed" not in (st.get("warn") or ""):
            if not str(st.get("source", "")).startswith("manual"):
                last_ok[name] = st.get("at") or now
        st["last_ok"] = last_ok.get(name)
    try:
        atomic_write(cache_dir() / "usage-last.json", json.dumps(last_ok))
    except OSError:
        pass
    goals = load_goals(now)
    for name, st in states.items():
        g = goal_for(goals, name)
        if g:
            st["goal"] = with_verdict(g, st.get("goal") if st.get("via") == "runplan" else None)
        else:
            st.pop("goal", None)
    return states


def codex_log_reading(root, now, within_s=6 * 3600, tail_bytes=262144):
    """The newest rate-limit snapshot Codex wrote into its own session logs (a free reading between probes)."""
    best = None
    if not root or not os.path.isdir(root):
        return None
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                continue
            f = os.path.join(dirpath, name)
            try:
                mt = os.stat(f).st_mtime
            except OSError:
                continue
            if now - mt < within_s and (best is None or mt > best[0]):
                best = (mt, f)
    if not best:
        return None
    try:
        with open(best[1], "rb") as fh:
            fh.seek(max(0, os.path.getsize(best[1]) - tail_bytes))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return None
    for ln in reversed(data.splitlines()):
        if '"rate_limits"' not in ln:
            continue
        try:
            d = json.loads(ln)
            rl = d["payload"]["rate_limits"]
            ts = parse_reset(d.get("timestamp"), now)
            if not isinstance(rl, dict) or ts is None:
                continue
            windows = []
            for key in ("primary", "secondary"):
                w = rl.get(key)
                if isinstance(w, dict) and w.get("used_percent") is not None:
                    label = _codex_window(key, w.get("window_minutes"))
                    windows.append({"label": label, "left": round(100.0 - float(w["used_percent"]), 1), "reset": w.get("resets_at")})
            cr = rl.get("credits") if isinstance(rl.get("credits"), dict) else {}
            credits = "unlimited" if cr.get("unlimited") else (float(cr["balance"]) if cr.get("has_credits") and cr.get("balance") else 0.0)
        except (ValueError, KeyError, TypeError):
            continue
        if not windows:
            continue
        return {"at": ts, "windows": windows, "credits": credits, "left": min(w["left"] for w in windows)}
    return None


def _merge_codex_log(states, ctx):
    root = ctx["cfg"].path_value("usage", "codex_logs")
    snap = codex_log_reading(str(root) if root else None, ctx["now"])
    if not snap or snap.get("left") is None:
        return
    for name, p in ctx["pools"].items():
        st = states.get(name)
        if p["probe"] != "codex" or not st or not st.get("installed", True):
            continue
        if st.get("left") is None or (st.get("at") or 0) < snap["at"]:
            st.update(left=snap["left"], windows=[dict(w) for w in snap["windows"]], credits=snap["credits"],
                      at=snap["at"], source="codex session log")
            if "failed" in (st.get("warn") or ""):
                st["warn"] = ""


def _is_5h(label):
    low = (label or "").lower()
    return "5h" in low or "session" in low or "5-hour" in low


def pool_used(st, window="weekly"):
    """{"used", "reset_ts", "source", "at"} for one pool's weekly (tightest non-5h) or 5h window."""
    if not st or st.get("left") is None:
        return None
    wins = [w for w in st.get("windows") or [] if w.get("left") is not None]
    pick = [w for w in wins if _is_5h(w["label"]) == (window == "5h")
            and not (w["label"] or "").startswith(("codex primary (", "codex secondary ("))]
    if window != "5h" and any("all models" in (w["label"] or "").lower() for w in pick):
        pick = [w for w in pick if "all models" in (w["label"] or "").lower()]  # the plan-wide window, not a per-model one
    if pick:
        w = min(pick, key=lambda w: w["left"])
        return {"used": round(100 - w["left"], 1), "reset_ts": w.get("reset_ts"), "source": st.get("source"), "at": st.get("at")}
    # A five-hour reading alone cannot establish weekly usage. Keep manual budgets.
    if window == "5h" or wins:
        return None
    return {"used": round(100 - st["left"], 1), "reset_ts": None, "source": st.get("source"), "at": st.get("at")}


def fmt_credits(cr):
    if cr == "unlimited":
        return "unlimited"
    if isinstance(cr, (int, float)) and not isinstance(cr, bool):
        return f"{cr:,.0f}"
    return "unknown"


def on_credits(st):
    cr = st.get("credits")
    return ("credits" in (st.get("warn") or "")) or (st.get("left") == 0.0 and (cr == "unlimited" or (isinstance(cr, (int, float)) and cr > 0)))


# ---------------------------------------------------------------- judge (pure)

def judge(states, ctx):
    cfg, now, pools = ctx["cfg"], ctx["now"], ctx["pools"]
    out = []
    win_low = cfg.num("usage", "window5h_low", 10)
    stale_min = cfg.num("usage", "stale_reading", 120)
    for name, st in sorted(states.items()):
        if not st.get("installed", True):
            continue
        p = pools.get(name, {})
        reserve = p.get("reserve", cfg.num("usage", "reserve", 15))
        goal = goal_active(st.get("goal"), now)
        reserve_src = ctx.get("pools_src", "default")
        if goal:
            reserve, reserve_src = goal_keep(reserve, goal), "spend goal: min(reserve, 100 - to)"
            if judged_by_planner(goal):
                out.extend(judge_verdict(name, st, goal, cfg, now))
            else:  # no verdict, or an unknown one: the pool's own reading (and, for the log pool, the log ledger)
                out.extend(_goal_reached(name, st, goal, now))
        if "failed" in (st.get("warn") or ""):
            out.append(finding(f"probe.failed:usage.{name}", "info", f"Could not read {name} usage ({st['warn']}).",
                               facts={"inputs": {"warn": st["warn"]}}))
        if on_credits(st):
            cr = st.get("credits")
            mc = p.get("min_credits")
            low = isinstance(cr, (int, float)) and mc is not None and cr < mc
            out.append(finding(f"usage.on_credits:{name}", "warn" if low else "info",
                               f"{name.capitalize()} is past its plan limit and running on bought credits"
                               + (f" ({fmt_credits(cr)} left, under {mc:,.0f})." if low else f" ({fmt_credits(cr)} left)."),
                               facts={"rule": "plan window at 0% with credits", "inputs": {"credits": cr},
                                      "thresholds": {"min_credits": [mc, "run-planner picks.ini"]}}))
        else:
            wins = st.get("windows") or ([{"label": "budget", "left": st["left"]}] if st.get("left") is not None else [])
            for w in wins:
                if w.get("left") is not None and w["left"] < reserve:
                    out.append(finding(f"usage.reserve:{name}", "warn",
                                       f"{name.capitalize()} {w['label']} has {w['left']:.0f}% left, under its {reserve:.0f}% reserve.",
                                       facts={"rule": "a plan window below the pool's reserve",
                                              "thresholds": {"reserve": [reserve, reserve_src]},
                                              "inputs": {w["label"]: f"{w['left']}% left"}},
                                       suggest=f"runplan usage --fresh"))
                    break
            for w in st.get("windows") or []:
                rts = w.get("reset_ts")
                if _is_5h(w["label"]) and w.get("left") is not None and w["left"] < win_low and rts and rts - now > 3600:
                    out.append(finding(f"usage.window5h:{name}", "warn",
                                       f"{name.capitalize()} 5-hour window has {w['left']:.0f}% left and resets at "
                                       f"{local_day_hm(rts, now)}, {fmt_duration(rts - now)} away.",
                                       facts={"rule": "5-hour window under the line, reset over 60 min away",
                                              "thresholds": {"window5h_low": [win_low, cfg.source("usage", "window5h_low")]}}))
        for run in ctx.get("runs") or []:
            b = (run.get("budgets") or {}).get(name)
            if not b or b.get("window") != "5h":
                continue
            u = pool_used(st, "5h")
            if not u:
                continue
            from ..pace import lines
            nnw, stop = lines(b)
            if u["used"] >= stop:
                out.append(finding(f"budget.stop:{run['name']}", "crit", f"{run['name']}: {name} 5-hour window is at {u['used']:.0f}%, at the stop line ({stop:.0f}%).",
                                   suggest=f"runwatch brake set {run['name']} --why \"stop line\""))
            elif u["used"] >= nnw:
                out.append(finding(f"budget.no_new_work:{run['name']}", "warn", f"{run['name']}: {name} 5-hour window is at {u['used']:.0f}%, past the no-new-work line ({nnw:.0f}%).",
                                   suggest=f"runwatch brake set {run['name']} --hold --why \"no-new-work line\""))
        lo = st.get("last_ok")
        # An old reading only hurts a budget's pace line; with only watch-only runs open, warning would be a false alarm.
        budgeted = any(r.get("budgets") for r in ctx.get("runs") or [])
        if ctx.get("active") and budgeted and lo and now - lo > stale_min * 60 and not str(st.get("source", "")).startswith("manual"):
            out.append(finding(f"usage.stale:{name}", "warn",
                               f"The newest real {name} reading is {fmt_duration(now - lo)} old during an open run.",
                               facts={"rule": "no real reading for stale_reading minutes while a run with a budget is open",
                                      "thresholds": {"stale_reading": [stale_min, cfg.source("usage", "stale_reading")]}},
                               suggest="runplan usage --fresh"))
        if str(st.get("source", "")).startswith("manual") and st.get("set_on"):
            try:
                age = (dt.date.fromtimestamp(now) - dt.date.fromisoformat(st["set_on"])).days
            except ValueError:
                age = 0
            if age > STALE_BUDGET_DAYS:
                out.append(finding(f"usage.stale:{name}", "info", f"The manual {name} budget is {age} days old.",
                                   suggest=f"runplan budget {name} <percent left>"))
    return out


def _goal_reached(name, st, goal, now):
    """goal.reached from the pool's own reading (the weekly window, else its single budget)."""
    u = pool_used(st, "weekly")
    if not u or u["used"] < goal["to"]:
        return []
    return [reached_finding(name, u["used"], goal, now, "plan reading")]


def _probe_key(name, st, pools):
    p = (pools or {}).get(name) or {}
    if p.get("probe"):
        return p["probe"]
    src = str(st.get("source") or "")
    return src.split()[0] if src else name


def _win_sig(w):
    reset_key = w.get("reset_ts") if w.get("reset_ts") is not None else (w.get("reset") or "")
    return (w.get("left"), reset_key, _is_5h(w.get("label")))


def summary(states, ctx):
    parts = []
    pools = ctx.get("pools") or {}
    seen_win = {}  # probe_key -> {win_sig: first_pool_name}
    for name, st in states.items():
        if not st.get("installed", True):
            continue
        is_manual = (str(st.get("source", "")).startswith("manual")
                     or (pools.get(name) or {}).get("probe") == "manual"
                     or "no budget set" in (st.get("warn") or "").lower())
        if st.get("left") is None:
            parts.append(f"{name} manual (unset)" if is_manual else f"{name} unknown")
            continue
        wins = st.get("windows") or []
        pkey = _probe_key(name, st, pools)
        show_wins = wins
        alias_of = None
        if wins and pkey not in ("manual", "unlimited", ""):
            prev_map = seen_win.get(pkey, {})
            sigs = [_win_sig(w) for w in wins]
            unique_wins = [w for w, s in zip(wins, sigs) if s not in prev_map]
            if unique_wins:
                show_wins = unique_wins
            else:
                owners = {prev_map[s] for s in sigs}
                alias_of = next(iter(owners)) if len(owners) == 1 else None
            bucket = seen_win.setdefault(pkey, {})
            for s in sigs:
                bucket.setdefault(s, name)
        if alias_of:
            txt = f"(same as {alias_of})"
        elif show_wins:
            txt = ", ".join(f"{w['label']} {w['left']:.0f}% left"
                            + (f" (resets {local_day_hm(w['reset_ts'], ctx['now'])})" if w.get("reset_ts") else "")
                            for w in show_wins)
        else:
            txt = f"{st['left']:.0f}% left"
        if str(st.get("source", "")).startswith("manual"):
            txt += f" ({st['source']})"
        if on_credits(st):
            cr = st.get("credits")
            txt += f", on credits ({fmt_credits(cr)})"
        g = goal_active(st.get("goal"), ctx["now"])
        if g:
            txt += f", goal {g['to']:g}% used by {local_day_hm(g['by_ts'], ctx['now'])}"
        parts.append(f"{name} {txt}")
    return [("usage", " · ".join(parts))] if parts else []


PROBES = [{
    "name": "usage", "groups": {"usage"}, "cadence": ("usage", "probe_active", "probe_idle"),
    "read": read_usage, "judge": judge, "summary": summary,
}]

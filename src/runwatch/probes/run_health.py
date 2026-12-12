"""Run health: lane outputs (quiet, empty, dead) and worktrees (no commit, stalled). Reads only; judges pure.

Agents quiet and the brake ignored need the Claude log ledger, so they are judged in ledger.py.
"""
import glob
import json
import os
import subprocess
from pathlib import Path

from ..alerts import finding
from ..util import fmt_duration
from .host import pid_alive

GIT_TIMEOUT = 5
MAX_RESULT_READ = 1024 * 1024  # 1 MB cap so large active logs never spike RSS


def _safe_result_state(path, size):
    if size == 0:
        return "zero bytes"
    if size > MAX_RESULT_READ:
        return "ok"
    return result_state(path)


def _quiet():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}


def _pid_of(path):
    for cand in (Path(str(path) + ".pid"), Path(path).with_suffix(".pid")):
        try:
            return int(cand.read_text(encoding="utf-8").strip().split()[0])
        except (OSError, ValueError, IndexError):
            continue
    return None


def result_state(path):
    """'ok', or why a finished lane's result is empty: 'zero bytes', 'empty JSON', 'invalid JSON', 'empty result'."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return "missing"
    text = raw.decode("utf-8", "replace").strip()
    if not raw:
        return "zero bytes"
    if text in ("{}", "[]", "null", '""'):
        return "empty JSON"
    looks_json = Path(path).suffix.lower() in (".json", ".jsonl") or text[:1] in ("{", "[")
    if looks_json:
        try:
            data = json.loads(text)
        except ValueError:
            try:  # a JSON-lines result: judge the last line
                data = json.loads(text.splitlines()[-1])
            except (ValueError, IndexError):
                return "invalid JSON"
        if isinstance(data, dict):
            for k in ("result", "output", "response"):
                if k in data:
                    v = data[k]
                    return "ok" if (v not in (None, "", [], {}) and str(v).strip()) else "empty result"
    return "ok"


def read_lanes(ctx, alive=pid_alive):
    now = ctx["now"]
    lanes = []
    for run in ctx.get("runs") or []:
        run_pids = list(dict.fromkeys(run.get("pids") or []))
        pid_state = {p: bool(alive(p)) for p in run_pids}
        run_alive = any(pid_state.values()) if run_pids else None
        seen, seen_pid, sidecar_pids = set(), set(), set()
        unowned_ok = 0
        unowned_empty_dead = 0
        for pattern in run.get("lanes") or []:
            pat = os.path.expanduser(pattern)
            for f in sorted(glob.glob(pat)):
                if f.endswith(".pid") or f in seen or os.path.isdir(f):
                    continue
                seen.add(f)
                try:
                    st = os.stat(f)
                except OSError:
                    continue
                pid = _pid_of(f)
                if pid:
                    sidecar_pids.add(pid)
                    is_alive = bool(alive(pid))
                else:
                    is_alive = run_alive
                res = None if is_alive else _safe_result_state(f, st.st_size)
                if not pid:
                    file_res = _safe_result_state(f, st.st_size) if is_alive else res
                    if file_res == "ok":
                        unowned_ok += 1
                    elif is_alive is False and res not in (None, "ok"):
                        unowned_empty_dead += 1
                lanes.append({"run": run["name"], "lane": Path(f).stem, "path": f, "size": st.st_size,
                              "quiet_s": max(0.0, now - st.st_mtime), "pid": pid, "alive": is_alive,
                              "result": res})
            for pf in sorted(glob.glob(os.path.join(os.path.dirname(pat) or ".", "*.pid"))):
                if pf in seen_pid:
                    continue
                seen_pid.add(pf)
                try:
                    pid = int(Path(pf).read_text(encoding="utf-8").strip().split()[0])
                except (OSError, ValueError, IndexError):
                    continue
                sidecar_pids.add(pid)
                out = pf[:-4]
                stem = Path(out).stem
                others = [x for x in glob.glob(glob.escape(out) + ".*") if not x.endswith(".pid")]
                if any(Path(x).stem == stem or x == out for x in seen) or others or os.path.exists(out):
                    continue
                if not alive(pid):
                    lanes.append({"run": run["name"], "lane": stem, "path": out, "size": None, "quiet_s": None,
                                  "pid": pid, "alive": False, "result": "missing"})
        live_unowned = [p for p in run_pids if p not in sidecar_pids and pid_state[p]]
        dead_unowned = [p for p in run_pids if p not in sidecar_pids and not pid_state[p]]
        covered = max(0, unowned_ok - len(live_unowned)) + unowned_empty_dead
        for p in dead_unowned[covered:]:
            lanes.append({"run": run["name"], "lane": f"pid-{p}", "path": None, "size": None,
                          "quiet_s": None, "pid": p, "alive": False, "result": "missing"})
    return {"lanes": lanes}


def judge_lanes(r, ctx):
    cfg = ctx["cfg"]
    warn_m, crit_m = cfg.num("runs", "lane_quiet_warn", 10), cfg.num("runs", "lane_quiet_crit", 20)
    out = []
    for ln in r["lanes"]:
        key = ln["lane"]
        if ln["alive"] is True and ln["quiet_s"] is not None and ln["quiet_s"] >= warn_m * 60:
            sev = "crit" if ln["quiet_s"] >= crit_m * 60 else "warn"
            out.append(finding(f"runs.lane_quiet:{key}", sev,
                               f"Lane {key} has written nothing for {fmt_duration(ln['quiet_s'])} while its process is still alive.",
                               facts={"rule": "output not growing while the lane's process lives",
                                      "inputs": {"file": ln["path"], "pid": ln["pid"], "size": ln["size"]},
                                      "thresholds": {"lane_quiet_warn": [warn_m, cfg.source("runs", "lane_quiet_warn")],
                                                     "lane_quiet_crit": [crit_m, cfg.source("runs", "lane_quiet_crit")]}},
                               suggest=f"runwatch explain runs.lane_quiet:{key}"))
        elif ln["alive"] is None and ctx.get("active", True) and ln["quiet_s"] is not None and ln["quiet_s"] >= warn_m * 60:
            if ln.get("result") not in (None, "ok"):
                out.append(finding(f"runs.lane_empty:{key}", "warn",
                                   f"Lane {key} is still empty ({ln['result']}) after {fmt_duration(ln['quiet_s'])} (no PID tracked).",
                                   facts={"rule": "empty lane output aged past lane_quiet_warn with no PID tracked",
                                          "inputs": {"file": ln["path"], "result": ln["result"], "size": ln["size"]},
                                          "thresholds": {"lane_quiet_warn": [warn_m, cfg.source("runs", "lane_quiet_warn")]},
                                          "notes": ["Pass --pid or write a <lane>.pid sidecar so run-watcher can tell whether the process is still alive."]}))
            else:
                sev = "crit" if ln["quiet_s"] >= crit_m * 60 else "warn"
                out.append(finding(f"runs.lane_quiet:{key}", sev,
                                   f"Lane {key} has written nothing for {fmt_duration(ln['quiet_s'])} during an active run (no PID tracked).",
                                   facts={"rule": "output not growing during an active run (no PID tracked)",
                                          "inputs": {"file": ln["path"], "pid": None, "size": ln["size"]},
                                          "thresholds": {"lane_quiet_warn": [warn_m, cfg.source("runs", "lane_quiet_warn")],
                                                         "lane_quiet_crit": [crit_m, cfg.source("runs", "lane_quiet_crit")]},
                                          "notes": ["Pass --pid or write a <lane>.pid sidecar so run-watcher can distinguish finished lanes from stuck ones."]},
                                   suggest=f"runwatch explain runs.lane_quiet:{key}"))
        elif ln["alive"] is False and ln["result"] == "missing":
            if ln.get("path"):
                msg = f"Lane {key}'s process ({ln['pid']}) is gone and it left no result file."
                inp = {"expected": ln["path"], "pid": ln["pid"]}
            else:
                msg = f"Run {ln['run']}: tracked process {ln['pid']} is gone with no valid result."
                inp = {"run": ln["run"], "pid": ln["pid"]}
            out.append(finding(f"runs.lane_dead:{key}", "warn", msg, facts={"inputs": inp}))
        elif ln["alive"] is False and ln["result"] not in (None, "ok"):
            out.append(finding(f"runs.lane_empty:{key}", "warn",
                               f"Lane {key} has finished but its result is empty ({ln['result']}); it may have stopped half way.",
                               facts={"inputs": {"file": ln["path"], "result": ln["result"]},
                                      "notes": ["A headless CLI that hits its timeout often leaves empty JSON; check the lane's uncommitted work before treating it as nothing done."]}))
    return out


def summary_lanes(r, ctx):
    if not r["lanes"]:
        return []
    writing = sum(1 for x in r["lanes"] if x["alive"] is not False and (x["quiet_s"] or 0) < 60 and x.get("path"))
    bits = [f"{writing} lane{'s' if writing != 1 else ''} writing"]
    for x in r["lanes"]:
        if x["alive"] is not False and x["quiet_s"] is not None and x["quiet_s"] >= 60 * 5:
            bits.append(f"lane {x['lane']} quiet {fmt_duration(x['quiet_s'])}")
        elif x["alive"] is False:
            bits.append(f"lane {x['lane']} finished ({x['result']})")
    return [("runs", " · ".join(bits))]


# ---------------------------------------------------------------- worktrees

def _git(ctx, path, *args):
    r = ctx["runner"](["git", "-C", str(path)] + list(args), capture_output=True, text=True, timeout=GIT_TIMEOUT,
                      stdin=subprocess.DEVNULL, **_quiet())
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} exited {r.returncode} in {path}")
    return r.stdout


def read_worktrees(ctx):
    out = []
    for run in ctx.get("runs") or []:
        for wt in run.get("worktrees") or []:
            item = {"run": run["name"], "path": wt, "run_start": run.get("started_ts")}
            try:
                item["last_commit_ts"] = float((_git(ctx, wt, "log", "-1", "--format=%ct").strip() or 0))
                porcelain = _git(ctx, wt, "status", "--porcelain")
            except Exception as e:
                item["error"] = f"{type(e).__name__}: {e}"
                out.append(item)
                continue
            changed = []
            for line in porcelain.splitlines():
                p = line[3:].split(" -> ")[-1].strip().strip('"')
                if p:
                    changed.append(os.path.join(wt, p))
            mt = []
            for p in changed:
                try:
                    mt.append(os.stat(p).st_mtime)
                except OSError:
                    continue
            item.update(dirty=bool(changed), newest_change_ts=max(mt) if mt else None)
            out.append(item)
    return {"worktrees": out}


def judge_worktrees(r, ctx):
    cfg, now = ctx["cfg"], ctx["now"]
    w, c, st = cfg.num("runs", "no_commit_warn", 45), cfg.num("runs", "no_commit_crit", 90), cfg.num("runs", "stalled_min", 30)
    out = []
    for wt in r["worktrees"]:
        name = Path(wt["path"]).name
        if wt.get("error"):
            out.append(finding(f"probe.failed:worktree.{name}", "info", f"Could not read worktree {name} ({wt['error']})."))
            continue
        since = max(wt.get("last_commit_ts") or 0, wt.get("run_start") or 0)
        age = now - since
        if age >= w * 60:
            sev = "crit" if age >= c * 60 else "warn"
            out.append(finding(f"runs.no_commit:{name}", sev, f"Worktree {name} has no new commit for {fmt_duration(age)}.",
                               facts={"rule": "minutes since the later of run start and the last commit",
                                      "inputs": {"path": wt["path"], "dirty": wt.get("dirty")},
                                      "thresholds": {"no_commit_warn": [w, cfg.source("runs", "no_commit_warn")],
                                                     "no_commit_crit": [c, cfg.source("runs", "no_commit_crit")]}}))
        if wt.get("dirty") and wt.get("newest_change_ts") and now - wt["newest_change_ts"] >= st * 60:
            out.append(finding(f"runs.stalled:{name}", "warn",
                               f"Worktree {name} has uncommitted changes and no file changed for {fmt_duration(now - wt['newest_change_ts'])}.",
                               facts={"thresholds": {"stalled_min": [st, cfg.source("runs", "stalled_min")]}}))
    return out


def summary_worktrees(r, ctx):
    bits = []
    for wt in r["worktrees"]:
        if wt.get("last_commit_ts"):
            bits.append(f"worktree {Path(wt['path']).name} last commit {fmt_duration(ctx['now'] - wt['last_commit_ts'])} ago"
                        + (" (dirty)" if wt.get("dirty") else ""))
    return [("runs", " · ".join(bits))] if bits else []


PROBES = [
    {"name": "lanes", "groups": {"runs"}, "cadence": 60, "active_only": True,
     "read": read_lanes, "judge": judge_lanes, "summary": summary_lanes},
    {"name": "worktrees", "groups": {"runs"}, "cadence": 300, "active_only": True,
     "read": read_worktrees, "judge": judge_worktrees, "summary": summary_worktrees},
]

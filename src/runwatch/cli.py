"""CLI entrypoint for runwatch: argument parsing and the plain-text / JSON renderers."""
import argparse
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import sys
import time
import traceback
from pathlib import Path

from . import __version__, state_dir, user_home
from .alerts import SEV, exit_code, read_alerts, record_line, sinks_from_config
from .config import ConfigError, ensure_config, load_config

DOC = """runwatch: watches a long multi-agent run while it goes (usage pace, host health, stuck lanes, the brake).

  runwatch status                    one look: usage pace, who is spending, host, runs, brakes
  runwatch explain KEY|last          why one alert fired: rule, threshold, inputs, arithmetic
  runwatch run start NAME --budget claude:+20 --until 07:00
                                     a named budget: pace line, checkpoints, no-new-work and stop lines
  runwatch run start NAME --until +6h
                                     no agreed budget: a watch-only run (lanes, worktrees, PIDs, the brake)
  runwatch brake check NAME          exit 0 go, 30 hold, 31 stop (what every agent runs)
  runwatch daemon --ensure           the long-running watcher (one per user)
  runwatch tail --follow             alert lines, for a session monitor
  runwatch install                   install the CLI and wire skills into claude/agy/codex/grok
  runwatch install --hooks           Claude Code hooks: the harness checks the brake (prints them; opt-in)
  runwatch uninstall --hooks         take runwatch's hooks out of Claude Code's settings (nothing else)
  runwatch doctor                    check CLI, PATH, skills, config, probes, daemon, sinks, hooks
"""

GROUP_ORDER = ("usage", "pace", "spend", "host", "runs", "ext")


# ---------------------------------------------------------------- shared

def _cfg(a):
    return load_config(a.config, quiet=bool(a.json))


def _readings_for_runs(cfg, a, pools_wanted=None):
    """{pool: {"used", "reset_ts"}} from --reading flags, else the usage probe (fail soft)."""
    out = {}
    for spec in getattr(a, "reading", None) or []:
        pool, _, pct = spec.partition(":")
        try:
            out[pool] = {"used": float(pct.rstrip("%")), "reset_ts": None, "source": "--reading"}
        except ValueError:
            raise SystemExit(f"run: bad --reading {spec!r}; use POOL:PERCENT_USED (claude:8)")
    need = [p for p in (pools_wanted or []) if p not in out]
    if need:
        try:
            from .context import make_ctx
            from .probes import usage
            ctx = make_ctx(cfg, fresh=a.fresh)
            states = usage.read_usage(ctx)
            window = getattr(a, "window", "weekly") or "weekly"
            for p in need:
                u = usage.pool_used(states.get(p), window)
                if u:
                    out[p] = u
        except ImportError:
            pass
    return out


def _print_findings(findings):
    for f in sorted(findings, key=lambda f: (-SEV[f["severity"]], f["key"])):
        if f["severity"] == "info" and f["key"].startswith("probe.failed"):
            print(f"INFO {f['key']}  {f['sentence']}")
        else:
            print(f"{f['severity'].upper()} {f['key']}  {f['sentence']}")


def _brake_lines(brakes):
    if not brakes:
        return ["brake   none"]
    return ["brake   " + " · ".join(f"{b['level']} {b['name']}" + (f" ({b['why']})" if b.get("why") else "") for b in brakes)]


# ---------------------------------------------------------------- commands

def cmd_status(a):
    from .brake import list_brakes
    from .context import make_ctx
    from .probes import collect
    cfg = _cfg(a)
    st = _load_state()
    ctx = make_ctx(cfg, run=a.run, fresh=a.fresh, state=st.get("probe_state", {}))
    only = [x.strip() for x in a.only.split(",")] if a.only else None
    readings, findings, summaries = collect(ctx, only=only)
    brakes = list_brakes(ctx["brake_dir"])
    if a.json:
        print(json.dumps({"at": ctx["now"], "run": ctx["run"]["name"] if ctx["run"] else None,
                          "runs": [r["name"] for r in ctx["runs"]], "readings": readings,
                          "findings": findings, "brakes": brakes}, indent=2, default=str))
        return exit_code(findings)
    from .runs import describe
    for r in ctx["runs"]:
        head = describe(r, ctx["now"])[0]
        bud = ", ".join(f"{p} +{b['target'] - b['start']:g} (target {b['target']:.0f}%)" for p, b in r["budgets"].items())
        print(f"{head} · budget {bud}" if bud else f"{head} · watch only")
    seen_groups = set(GROUP_ORDER)
    for g in GROUP_ORDER:
        for grp, text in summaries:
            if grp == g:
                print(f"{g:<7} {text}")
    for grp, text in summaries:
        if grp not in seen_groups:
            print(f"{grp:<7} {text}")
    for ln in _brake_lines(brakes):
        print(ln)
    _print_findings(findings)
    if not findings:
        print("all clear")
    return exit_code(findings)


def _load_state():
    from .util import read_json
    return read_json(state_dir() / "state.json", {}) or {}


def cmd_explain(a):
    from .context import make_ctx
    from .probes import collect
    cfg = _cfg(a)
    key = a.key
    rec = None
    alerts = read_alerts(state_dir())
    if key == "last":
        if not alerts:
            if a.json:
                print(json.dumps({"error": "no alerts yet", "key": "last", "finding": None, "history": [], "active": False}, indent=2))
            else:
                print("no alerts yet")
            return 2
        rec = alerts[-1]
        key = rec["key"]
    ctx = make_ctx(cfg, fresh=a.fresh, state=_load_state().get("probe_state", {}))
    _, findings, _ = collect(ctx)
    f = next((x for x in findings if x["key"] == key), None)
    history = [r for r in alerts if r["key"] == key]
    if f is None and not history:
        msg = f"no finding or alert with key {key!r}; `runwatch status` lists the active ones"
        if a.json:
            print(json.dumps({"error": msg, "key": key, "finding": None, "history": [], "active": False}, indent=2))
        else:
            print(msg)
        return 2
    active_now = f is not None
    f = f or {**history[-1], "facts": history[-1].get("facts", {})}
    if a.json:
        print(json.dumps({"finding": f, "history": history, "active": active_now}, indent=2, default=str))
        return 0
    facts = f.get("facts") or {}
    print(f"{f['severity'].upper()} {key}")
    print(f"  {f['sentence']}")
    print(f"  now: {'active' if any(x['key'] == key for x in findings) else 'not active (from the alert log)'}")
    if facts.get("rule"):
        print(f"  rule: {facts['rule']}")
    for name, val in (facts.get("thresholds") or {}).items():
        v, src = (val if isinstance(val, (list, tuple)) else (val, "default"))
        print(f"  threshold {name} = {v} ({src})")
    for name, val in (facts.get("inputs") or {}).items():
        print(f"  input {name}: {val}")
    if facts.get("math"):
        print(f"  arithmetic: {facts['math']}")
    for n in facts.get("notes") or []:
        print(f"  note: {n}")
    if history:
        print(f"  first fired {time.strftime('%a %H:%M', time.localtime(history[0]['ts']))}; "
              f"{len(history)} line(s) written ({', '.join(r['state'] for r in history[-6:])})")
    if f.get("suggest"):
        print(f"  suggest (for a human; runwatch never runs it): {f['suggest']}")
    return 0


def cmd_run(a):
    from .runs import describe, end_lines, end_run, list_runs, load_run, start_run, watch_only_line
    cfg = _cfg(a)
    if a.run_cmd == "start":
        from .pace import render_budget
        pools = [b.split(":", 1)[0] for b in a.budget or []]
        readings = _readings_for_runs(cfg, a, pools)
        plan_pools = []
        if a.plan:
            plan_pools = _plan_pools(a.plan)
        from .config import load_pools
        reserves = {k: v["reserve"] for k, v in load_pools(cfg)[0].items()}
        # A budget ends at its pool's reset unless told otherwise; a watch-only run has no pool, so it must be told.
        until = a.until or ("reset" if a.budget else None)
        run = start_run(a.name, a.budget or [], until, readings, window=a.window,
                        no_new_work=a.no_new_work, stop=a.stop, plan=a.plan, plan_pools=plan_pools,
                        worktrees=a.worktree or [], lanes=a.lane or [], workflow=a.workflow or "",
                        pids=a.pid or [], reserves=reserves)
        if a.json:
            print(json.dumps(run, indent=2))
            return 0
        print(f"run {run['name']} started; file {run['path']}")
        for pool, b in run["budgets"].items():
            for ln in render_budget(pool, b, b.get("reserve")):
                print(ln)
        if not run["budgets"]:
            # The file's own start: a second clock read could round +2h down to 1 h 59 m.
            print(watch_only_line(run, now=run["started_ts"]))
        print(f"brake: every agent runs `runwatch brake check {run['name']}` at start and at each check-in")
        return 0
    if a.run_cmd == "list":
        runs = list_runs()
        if a.json:
            print(json.dumps(runs, indent=2))
        elif not runs:
            print("no open runs")
        else:
            for r in runs:
                head = describe(r)[0]
                print(head if r["budgets"] else f"{head} · watch only")
        return 0
    if a.run_cmd == "show":
        r = load_run(a.name)
        print(json.dumps(r, indent=2) if a.json else "\n".join(describe(r)))
        return 0
    if a.run_cmd == "end":
        r = load_run(a.name)
        readings = _readings_for_runs(cfg, a, list(r["budgets"]))
        run, summary, dest = end_run(a.name, readings)
        if a.json:
            print(json.dumps({"run": run, "summary": summary, "archived": str(dest)}, indent=2))
        else:
            print("\n".join(end_lines(run, summary)))
            print(f"archived {dest}")
        return 0
    return 2


def _plan_pools(path):
    from .config import picks_models
    try:
        plan = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SystemExit(f"run: cannot read plan {path}: {e}")
    models = picks_models()
    pools = []
    for step in plan.get("steps") or []:
        m = step.get("model")
        pool = models.get(m) or ((plan.get("pools") or {}).get(m) and m)
        if pool and pool not in pools:
            pools.append(pool)
    return pools


def cmd_brake(a):
    from .brake import LEVELS, MESSAGES, BrakeRefused, check, lift_brake, list_brakes, set_brake
    cfg = _cfg(a)
    d = cfg.brake_dir()
    try:
        if a.brake_cmd == "check":
            code = check(d, a.name)
            level = LEVELS[code]
            msg = MESSAGES[code]
            if a.json:
                active = [b for b in list_brakes(d) if b["name"] in (a.name, "all")]
                print(json.dumps({"name": a.name, "code": code, "level": level, "message": msg, "brakes": active}, indent=2))
            elif not a.quiet:
                print(msg)
            return code
        if a.brake_cmd == "list":
            bs = list_brakes(d)
            if a.json:
                print(json.dumps(bs, indent=2))
            elif not bs:
                print(f"no brakes ({d})")
            else:
                for b in bs:
                    print(f"{b['level']:<4} {b['name']:<20} {b.get('at', '')} {b.get('why', '')}")
            return 0
        if a.brake_cmd == "set":
            p = set_brake(d, a.name, hold=a.hold, why=a.why or "", owner_said=a.owner_said or "", yes=a.yes)
            level = "hold" if a.hold else "stop"
            if a.json:
                print(json.dumps({"set": True, "name": a.name, "level": level, "path": str(p),
                                  "why": a.why or "", "owner_said": a.owner_said or ""}, indent=2))
            else:
                print(f"{level} brake set: {p}")
                print(f"lift: runwatch brake lift {a.name}{' --hold' if a.hold else ''}")
            return 0
        if a.brake_cmd == "lift":
            p = lift_brake(d, a.name, hold=a.hold, owner_said=a.owner_said or "", yes=a.yes)
            level = "hold" if a.hold else "stop"
            if p:
                if a.json:
                    print(json.dumps({"lifted": True, "name": a.name, "level": level, "path": str(p)}, indent=2))
                else:
                    print(f"brake lifted: {p}")
                return 0
            other_level = "stop" if a.hold else "hold"
            other = next((b for b in list_brakes(d) if b["name"] == a.name and b["level"] == other_level), None)
            if other:
                hint = (f"no {level} brake on {a.name}; a {other_level} brake is active "
                        f"({'pass --hold' if other_level == 'hold' else 'omit --hold'} to lift it)")
                if a.json:
                    print(json.dumps({"lifted": False, "name": a.name, "level": level,
                                      "active_level": other_level, "error": hint}, indent=2))
                else:
                    print(hint, file=sys.stderr)
                return 2
            msg = f"no {level} brake on {a.name}"
            if a.json:
                print(json.dumps({"lifted": False, "name": a.name, "level": level, "message": msg}, indent=2))
            else:
                print(msg)
            return 0
    except BrakeRefused as e:
        if a.json:
            print(json.dumps({"error": str(e), "code": e.code}, indent=2))
        else:
            print(str(e), file=sys.stderr)
        return e.code
    return 2


def _parse_positive_duration_s(val, cmd_name, flag, bare_unit="minutes"):
    from .util import parse_minutes
    s = str(val).strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        secs = float(s) if bare_unit == "seconds" else float(s) * 60.0
    elif re.fullmatch(r"(?:\d+(?:\.\d+)?\s*[dhms]\s*)+", s):
        secs = parse_minutes(s) * 60.0
    else:
        hint = "seconds (120) or a duration (15m, 2h, 30s)" if bare_unit == "seconds" else "a duration (30s, 15m, 2h)"
        raise SystemExit(f"{cmd_name}: bad {flag} {val!r}; use {hint}")
    if secs <= 0:
        raise SystemExit(f"{cmd_name}: {flag} must be > 0, got {val!r}")
    return secs


def cmd_tail(a):
    since = time.time() - _parse_positive_duration_s(a.since, "tail", "--since") if a.since else 0
    for_s = _parse_positive_duration_s(a.for_, "tail", "--for") if a.for_ else None
    follow = bool(a.follow or a.for_)
    sd = state_dir()

    def _emit(rec):
        print(json.dumps(rec, default=str) if a.json else record_line(rec), flush=True)

    for r in read_alerts(sd, since_ts=since, min_sev=a.min):
        _emit(r)
    if not follow:
        return 0
    deadline = time.time() + for_s if for_s is not None else None
    log = sd / "alerts.jsonl"
    pos = log.stat().st_size if log.exists() else 0
    while deadline is None or time.time() < deadline:
        time.sleep(min(1.0, max(0.05, deadline - time.time())) if deadline is not None else 1.0)
        try:
            size = log.stat().st_size
        except OSError:
            continue
        if size < pos:
            pos = 0
        if size > pos:
            with open(log, "r", encoding="utf-8") as f:
                f.seek(pos)
                chunk = f.read()
            pos = size
            for ln in chunk.splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if SEV.get(r.get("severity"), 0) >= SEV[a.min]:
                    _emit(r)
    return 0


def cmd_test_alert(a):
    from .alerts import finding
    cfg = _cfg(a)
    sinks = sinks_from_config(cfg, state_dir(), stdout=not a.json)
    f = finding("test.alert", "info", "run-watcher test alert: if this reached you, alerts work.")
    now = time.time()
    push, sinks.push = sinks.push, None
    sinks.write([{"state": "NEW", "finding": f, "peak": 0}], now)
    result = {"sent": True, "finding": f, "push_requested": bool(a.push), "push_sent": False, "push_errors": []}
    if a.push:
        if push is None:
            msg = "no push hook configured: add a [sink.push] section to watch.ini (see `runwatch config --show`)"
            result["error"] = msg
            if a.json:
                print(json.dumps(result, indent=2))
            else:
                print(msg)
            return 2
        push._send(f["sentence"], "info", f["key"], "NEW", now)
        if push.errors:
            result["push_errors"] = list(push.errors)
            if a.json:
                print(json.dumps(result, indent=2))
            else:
                print("push: " + "; ".join(push.errors))
            return 1
        result["push_sent"] = True
        if not a.json:
            print("push: sent through the hook")
    if a.json:
        print(json.dumps(result, indent=2))
    return 0


def cmd_config(a):
    target, created = ensure_config(a.config, quiet=True)
    if a.json:
        payload = {"path": str(target), "created": created}
        if a.show:
            payload["content"] = Path(target).read_text(encoding="utf-8")
        print(json.dumps(payload, indent=2))
        return 0
    print(target)
    if a.show:
        print()
        print(Path(target).read_text(encoding="utf-8").rstrip())
    return 0


def cmd_daemon(a):
    from .daemon import daemon_status, run_daemon, stop_daemon
    if getattr(a, "stop", False):
        res = stop_daemon()
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            print(res["message"])
        return 0
    if a.json and getattr(a, "ensure", False) and not getattr(a, "foreground", False):
        was_running = daemon_status().get("running", False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run_daemon(a)
        st = daemon_status()
        print(json.dumps({
            "running": bool(st.get("running")),
            "pid": st.get("pid"),
            "started": bool(not was_running and st.get("running")),
            "already_running": bool(was_running),
            "message": buf.getvalue().strip(),
        }, indent=2))
        return rc
    return run_daemon(a)


def cmd_service(a):
    from .service import install as svc_install, kind as svc_kind, service_command, uninstall as svc_uninstall, unit_path
    if a.json and a.action in ("install", "uninstall"):
        lines = []
        fn = svc_install if a.action == "install" else svc_uninstall
        rc = fn(dry=getattr(a, "dry_run", False), out=lines.append)
        print(json.dumps({
            "action": a.action,
            "dry_run": bool(getattr(a, "dry_run", False)),
            "kind": svc_kind(),
            "path": str(unit_path()),
            "ok": rc == 0,
            "output": lines,
        }, indent=2))
        return rc
    return service_command(a)


def _parse_replay_bound(val, flag):
    from .util import parse_iso
    if not val:
        return None
    ts = parse_iso(val)
    if ts is not None:
        return ts
    try:
        secs = _parse_positive_duration_s(val, "replay", flag)
        return time.time() - secs
    except SystemExit:
        raise SystemExit(f"replay: bad {flag} {val!r}; use an ISO timestamp (2026-12-10T22:00:00Z) or duration (24h, 7d)")


def cmd_replay(a):
    from .probes.ledger import replay_dir
    from .util import parse_iso
    if parse_iso(a.reset) is None:
        raise SystemExit(f"replay: bad --reset {a.reset!r}; use an ISO timestamp (e.g. 2026-12-14T03:00:00Z)")
    every_s = _parse_positive_duration_s(a.every, "replay", "--every", bare_unit="seconds")
    if a.rate_max <= 0:
        raise SystemExit(f"replay: --rate-max must be > 0, got {a.rate_max!r}")
    since_ts = _parse_replay_bound(a.since, "--since")
    until_ts = _parse_replay_bound(a.until, "--until")
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise SystemExit("replay: --since must be earlier than --until")
    lines = replay_dir(Path(a.dir), a.start, a.reset, every=every_s, rate_max=a.rate_max,
                       since_ts=since_ts, until_ts=until_ts)
    if a.json:
        print(json.dumps({
            "dir": str(a.dir), "start": a.start, "reset": a.reset,
            "every_seconds": every_s, "rate_max": a.rate_max,
            "since_ts": since_ts, "until_ts": until_ts, "lines": lines,
        }, indent=2))
        return 0
    for ln in lines:
        print(ln)
    return 0


def _print_install_receipt(info):
    cli = info["cli"]
    is_project = info.get("scope") == "project"
    bin_dir_path = Path(cli["cli_path"]).parent
    if cli["on_path"]:
        path_tag = "on PATH"
    elif is_project:
        path_tag = f"not on PATH yet; project skills keep bare `runwatch` for portability — add {bin_dir_path} to PATH before use"
    else:
        path_tag = "not on PATH yet; skills wired to full path"
    verb = "dry-run" if info.get("dry_run") else "installed"
    print(f"runwatch {info['version']} {verb} ({cli['mode']})")
    print(f"  cli:    {cli['cli_path']} ({path_tag})")
    if cli.get("home_dir"):
        print(f"  home:   {cli['home_dir']}")
    tag = ("would create from example" if info.get("dry_run") else "created from example") if info["config_created"] else "kept existing"
    print(f"  config: {info['config_path']} ({tag})")
    if info["skills"]:
        for i, (name, dest) in enumerate(info["skills"]):
            prefix = "  skills: " if i == 0 else "          "
            print(f"{prefix}{name:<6} ({dest})")
    else:
        print("  skills: none detected (pass --all or --cli claude,agy,codex,grok)")
    if not cli["on_path"]:
        print(f"  tip:    add {bin_dir_path} to PATH to run `runwatch` directly in your shell")
    run_cmd = "runwatch" if cli["on_path"] else cli["cli_path"]
    print(f"  note:   the daemon is not started and no service is installed; run `{run_cmd} service install` for that")
    for w in info.get("hooks_warnings") or []:
        print(f"  hooks:  {w}")
    if not info.get("dry_run"):
        print(f"  ready:  run `{run_cmd} status`")


HOOKS_OFF = ("`runwatch uninstall --hooks` takes them out again (other hooks stay). Run it before you downgrade,\n"
             "move or delete this runwatch, so no session is left with hooks that cannot run.")


def _print_hooks_receipt(info):
    from .install import claude_settings_paths
    paths = claude_settings_paths(info.get("project"))
    w = info.get("write")
    if w:
        verb = "would merge" if w["dry_run"] else "merged"
        if not w["changed"]:
            print(f"hooks: already wired in {w['path']} (unchanged)")
        else:
            print(f"hooks: {verb} runwatch's three hooks into {w['path']}; other hooks are kept")
            if w.get("backup"):
                print(f"  the file as it was: {w['backup']}")
        for n in w.get("notes") or []:
            print(f"  note: {n}")
        if w["dry_run"] or w["changed"]:
            print(json.dumps(info["fragment"], indent=2))
        print("`runwatch doctor` shows whether they are wired and still run.")
        print(HOOKS_OFF)
        return
    print("Claude Code hooks for run-watcher (opt-in; nothing was written):")
    print("  PreToolUse        pre-tool       a subagent, workflow, forked skill, remote run, background command or")
    print("                                   headless agent run meets the brake: hold or stop blocks it, go is silent")
    print("  SessionStart      session-start  starts the watcher when it is not running")
    print("  UserPromptSubmit  prompt         new WARN/CRIT alert lines and brake changes, as context")
    print("They never set or lift a brake. They keep a few notes per session in the state folder, and session-start")
    print("starts the watcher (it makes watch.ini from the example when there is none).")
    print("")
    print("Where it belongs: merge the \"hooks\" below into the \"hooks\" of")
    print(f"  {paths['user']}   every project (the watcher is per user)")
    print(f"  or {paths['local']}   this project only, just you")
    print("keeping any hooks already there. The paths are this machine's, so keep it out of a shared settings file.")
    print("Or let runwatch merge it: `runwatch install --hooks --write user` (or --write local); it runs the program")
    print("once first and writes nothing if it would not start or would exit non-zero.")
    print("")
    print(json.dumps(info["fragment"], indent=2))
    print("")
    print("Needs Claude Code 2.1.139 or later (hooks with \"args\"). `runwatch doctor` shows whether they are wired.")
    print(HOOKS_OFF)


def _cmd_install_hooks(a):
    from .install import hooks_fragment, wire_hooks
    info = {"project": a.project, "fragment": hooks_fragment(a.config), "write": None}
    if a.write:
        info["write"] = wire_hooks(a.write, project=a.project, config=a.config, dry_run=a.dry_run)
    if a.json:
        print(json.dumps(info, indent=2))
    else:
        _print_hooks_receipt(info)
    return 0


def cmd_install(a):
    from .install import install
    if a.hooks:
        return _cmd_install_hooks(a)
    if a.write:
        raise SystemExit("install: --write goes with --hooks (runwatch install --hooks --write user)")
    clis = [c.strip() for c in a.cli.split(",") if c.strip()] if a.cli else None
    info = install(project=a.project, dev=a.dev, clis=clis, install_all=a.install_all, dry_run=a.dry_run, force=a.force)
    print(json.dumps(info, indent=2)) if a.json else _print_install_receipt(info)
    return 0


def cmd_update(a):
    from .install import update
    info = update()
    if a.json:
        print(json.dumps(info, indent=2))
    else:
        print(info["update_note"])
        _print_install_receipt(info)
    return 0


def cmd_uninstall(a):
    from .install import uninstall
    if a.hooks and a.purge:
        raise SystemExit("uninstall: --hooks takes only the hooks out; --purge goes with a full uninstall")
    info = uninstall(project=a.project, purge=a.purge, hooks_only=a.hooks)
    if a.json:
        print(json.dumps(info, indent=2))
    else:
        if info["removed"]:
            for item in info["removed"]:
                print(f"removed {item}")
        elif not info.get("warnings"):
            print("no runwatch hooks in Claude Code's settings" if a.hooks else "nothing managed by runwatch to remove")
        for w in info.get("warnings") or []:
            print(f"warning: {w}")
    return 0


def _redact_cmd(cmd):
    from .util import split_cmd
    try:
        argv = split_cmd(cmd)
    except ValueError:
        argv = cmd.split()
    return f"{argv[0]} <redacted>" if argv else "<redacted>"


def _check_command_exec(cmd_str, label):
    from .util import split_cmd
    try:
        argv = split_cmd(cmd_str)
    except ValueError as e:
        return {"ok": False, "exe": None, "reason": f"invalid command syntax ({e})", "fix": f"fix cmd quoting in {label}"}
    if not argv:
        return {"ok": False, "exe": None, "reason": "empty cmd", "fix": f"set cmd = ... in {label}"}
    exe = argv[0]
    has_sep = (os.sep in exe) or ("/" in exe) or exe.startswith("~")
    if has_sep:
        if exe.startswith("~/"):
            p = user_home() / exe[2:]
        elif exe.startswith("~"):
            p = Path(exe).expanduser()
        else:
            p = Path(exe)
        if not p.exists():
            return {"ok": False, "exe": str(p), "reason": f"executable not found: {p}",
                    "fix": f"create {p} or update cmd in {label}"}
        if p.is_dir():
            return {"ok": False, "exe": str(p), "reason": f"cmd points to a directory: {p}",
                    "fix": f"point cmd to an executable file in {label}"}
        if os.name != "nt" and not os.access(str(p), os.X_OK):
            return {"ok": False, "exe": str(p), "reason": f"not executable: {p}",
                    "fix": f"run `chmod +x {shlex.quote(str(p))}`"}
        return {"ok": True, "exe": str(p), "reason": None, "fix": None}
    found = shutil.which(exe)
    if not found:
        return {"ok": False, "exe": exe, "reason": f"command not found on PATH: {exe}",
                "fix": f"install `{exe}` or use an absolute path in {label}"}
    return {"ok": True, "exe": found, "reason": None, "fix": None}


def cmd_doctor(a):
    from .install import doctor
    rep = doctor(config_path=a.config)
    issues = []
    try:
        from .probes import support_table
        rep["probes"] = support_table()
    except ImportError:
        rep["probes"] = []
    try:
        from .daemon import daemon_status
        rep["daemon"] = daemon_status()
    except ImportError:
        rep["daemon"] = {"running": False}
    try:
        from .service import status as svc_status
        rep["service"] = svc_status(dry=True)
    except ImportError:
        rep["service"] = {}

    rep["push"] = None
    rep["push_redacted"] = False
    rep["push_check"] = None
    rep["custom_probes"] = []
    if rep["config_ok"]:
        cfg = load_config(a.config, quiet=True)
        sec = cfg.sections("sink.").get("push")
        raw_push = (sec or {}).get("cmd") or None
        push_secret = any(s.lower() == "[sink.push] cmd" for s in (rep.get("config_secrets") or []))
        if raw_push:
            rep["push"] = _redact_cmd(raw_push) if push_secret else raw_push
            rep["push_redacted"] = push_secret
            rep["push_check"] = _check_command_exec(raw_push, "[sink.push]")
        for pname, psec in cfg.sections("probe.").items():
            pcmd = (psec.get("cmd") or "").strip()
            chk = _check_command_exec(pcmd, f"[probe.{pname}]") if pcmd else {
                "ok": False, "exe": None, "reason": "missing cmd", "fix": f"set cmd = ... in [probe.{pname}]"
            }
            rep["custom_probes"].append({"name": pname, **chk})
        if not a.no_probes:
            from .context import make_ctx
            from .probes import collect
            _, f, _ = collect(make_ctx(cfg, fresh=a.fresh))
            rep["probe_failures"] = [x for x in f if x["key"].startswith("probe.failed")]

    # Compute issues and status consistently for both JSON and plain text.
    if not rep["cli_exists"]:
        issues.append("cli missing")
    elif not rep["on_path"]:
        issues.append("cli not on PATH")
    if not rep["config_ok"]:
        issues.append("config")
    if rep.get("config_warnings"):
        issues.append("config warnings")
    if rep.get("config_secrets"):
        issues.append("secret in config")

    proj_skills = rep.get("project_skills") or []
    proj_claude_ok = any(p["name"] == "claude" and p["current"] for p in proj_skills)
    proj_agents_ok = any(p["name"] == "agents" and p["current"] for p in proj_skills)
    for p in proj_skills:
        if not p["current"]:
            issues.append(f"project-skill:{p['name']}")
    for c in rep["clis"]:
        covered = (c["name"] == "claude" and proj_claude_ok) or (c["name"] != "claude" and proj_agents_ok)
        if c["cli_installed"] and not c["current"] and not covered:
            issues.append(f"skill:{c['name']}")
    for cp in rep["custom_probes"]:
        if not cp["ok"]:
            issues.append(f"probe:{cp['name']}")
    for f in rep.get("probe_failures") or []:
        issues.append(f["key"])
    if rep["push_check"] and not rep["push_check"]["ok"]:
        issues.append("push hook")
    hk = rep.get("hooks") or {}
    if hk.get("broken"):
        issues.append("hooks: do not run")
    if hk.get("misplaced"):
        issues.append("hooks: wrong event")
    if hk.get("outdated"):
        issues.append("hooks: old form")
    if hk.get("unread"):
        issues.append("hooks: unread file")

    has_config_err = bool(rep.get("config_err"))
    rep["issues"] = issues
    rep["status"] = "FAIL" if has_config_err else ("PASS" if not issues else "WARN")
    rc = 2 if has_config_err else 0

    if a.json:
        print(json.dumps(rep, indent=2, default=str))
        return rc

    print(f"runwatch {rep['version']}")
    print(f"  cli:    {'ok' if rep['cli_exists'] else 'missing'} ({rep['cli_link']}, {'on PATH' if rep['on_path'] else 'not on PATH'})")
    if not rep["cli_exists"]:
        print("    fix: run `bin/runwatch install`")
    elif not rep["on_path"]:
        print(f"    fix: add {Path(rep['cli_link']).parent} to PATH")
    if not rep["config_ok"]:
        err = (rep.get("config_err") or "").strip()
        if err.startswith("config: "):
            err = err[len("config: "):]
        c_status = err or "not created yet"
    elif rep.get("config_secrets") or rep.get("config_warnings"):
        c_status = "warn"
    else:
        c_status = "ok"
    cfg_suffix = "" if rep["config_path"] in c_status else f" ({rep['config_path']})"
    print(f"  config: {c_status}{cfg_suffix}")
    if not rep["config_ok"]:
        print("    fix: run `runwatch config` to create or inspect watch.ini")
    for w in rep.get("config_warnings") or []:
        print(f"    warn: {w}")
    if rep.get("config_secrets"):
        print(f"    fix: move these out of watch.ini (a push hook reads its own secret): {', '.join(rep['config_secrets'])}")
    for p in proj_skills:
        sk_s = f"skill v{p['skill_version']}" if p.get("skill_version") else "skill (unmanaged)"
        print(f"  project {p['name']:<6} · {sk_s} ({p['skill_path']})")
        if not p["current"]:
            print("    fix: run `runwatch install --project`")
    for c in rep["clis"]:
        cli_s = "installed" if c["cli_installed"] else "not found"
        sk_s = f"skill v{c['skill_version']}" if c["skill_installed"] else "no skill"
        covered = (c["name"] == "claude" and proj_claude_ok) or (c["name"] != "claude" and proj_agents_ok)
        cov_s = " (covered by project skill)" if (c["cli_installed"] and not c["current"] and covered) else ""
        print(f"  {c['name']:<6} {cli_s:<10} · {sk_s}{cov_s} ({c['skill_path']})")
        if c["cli_installed"] and not c["current"] and not covered:
            print(f"    fix: run `runwatch install --cli {c['name']}`")
    for name, ok in rep["probes"]:
        print(f"  probe  {name:<10} {'supported' if ok else 'unsupported on this OS'}")
    for cp in rep["custom_probes"]:
        print(f"  probe  {cp['name']:<10} {'ok' if cp['ok'] else cp['reason']} (custom)")
        if not cp["ok"] and cp.get("fix"):
            print(f"    fix: {cp['fix']}")
    for f in rep.get("probe_failures") or []:
        print(f"    {f['key']}: {f['sentence']}")
    d = rep["daemon"]
    print(f"  daemon: {'running (pid ' + str(d.get('pid')) + ')' if d.get('running') else 'not running'}"
          + (f", last tick {d['last_tick']}" if d.get("last_tick") else ""))
    svc = rep.get("service") or {}
    if svc:
        if svc.get("installed"):
            svc_s = f"{svc.get('kind', 'service')} installed ({svc.get('path', '')})"
            if svc.get("loaded") is not None:
                svc_s += ", loaded" if svc["loaded"] else ", not loaded"
        else:
            svc_s = "not installed"
        print(f"  service: {svc_s}")
    print(f"  push:   {rep.get('push') or 'no hook configured (alerts stay on this machine)'}")
    if rep["push_check"] and not rep["push_check"]["ok"]:
        print(f"    warn: {rep['push_check']['reason']}")
        if rep["push_check"].get("fix"):
            print(f"    fix: {rep['push_check']['fix']}")
    if hk:
        where = "; ".join(f"{', '.join(f['hooks'])} in {f['path']}" for f in hk.get("files") or [])
        if hk["state"] == "not wired":
            print("  hooks:  Claude Code hooks not wired here (optional; `runwatch install --hooks` shows how)")
        else:
            print(f"  hooks:  {hk['state']} ({where})"
                  + (f"; not wired: {', '.join(hk['missing'])}" if hk.get("missing") else ""))
        for f in hk.get("elsewhere") or []:
            print(f"    note: also wired for one project only: {', '.join(f['hooks'])} in {f['path']}")
        for f in hk.get("unread") or []:
            print(f"    warn: {', '.join(f['hooks'])} in {f['path']}, which Claude Code does not read here "
                  "(CLAUDE_CONFIG_DIR points elsewhere)")
        for key in ("broken", "outdated", "misplaced"):
            for m in hk.get(key) or []:
                print(f"    warn: {m}")
        if hk.get("broken") or hk.get("outdated") or hk.get("misplaced") or hk.get("unread"):
            print("    fix: run `runwatch install --hooks --write user` (or --write local) to rewrite them, "
                  "or `runwatch uninstall --hooks` to take them out")
        for key in ("untried", "foreign"):
            for m in hk.get(key) or []:
                print(f"    note: {m}")
        for d in hk.get("disabled") or []:
            print(f"    note: disableAllHooks is set in {d}, so no hook runs")
        for e in hk.get("errors") or []:
            print(f"    warn: {e}")
    print(f"DOCTOR: {rep['status']}" + (f" ({', '.join(issues)})" if issues else ""))
    return rc


# ---------------------------------------------------------------- parser

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", default=argparse.SUPPRESS, help="watch.ini (default ~/.config/run-watcher/watch.ini)")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON instead of text")

    with_fresh = argparse.ArgumentParser(add_help=False)
    with_fresh.add_argument("--fresh", action="store_true", default=argparse.SUPPRESS, help="ignore probe caches")

    ap = argparse.ArgumentParser(prog="runwatch", description=DOC, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 parents=[common])
    ap.add_argument("--version", action="version", version=f"runwatch {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("status", parents=[common, with_fresh], help="one look at usage, spend, host, runs and brakes")
    s.add_argument("--run", help="only this run")
    s.add_argument("--only", help="comma-separated groups: usage,spend,host,runs,ext")
    e = sub.add_parser("explain", parents=[common, with_fresh], help="why one alert fired")
    e.add_argument("key", nargs="?", default="last")

    d = sub.add_parser("daemon", parents=[common], help="the long-running watcher (one per user)")
    d.add_argument("--every", type=float, default=None, help="seconds between ticks (default [watch] tick)")
    d.add_argument("--idle-exit", default=None, help="exit after this long with no run and no agent activity (90m)")
    d.add_argument("--ensure", action="store_true", help="start detached if not running, return at once")
    d.add_argument("--stop", action="store_true", help="stop the running daemon")
    d.add_argument("--foreground", action="store_true", help="stay attached (the default unless --ensure)")
    d.add_argument("--ticks", type=int, default=None, help=argparse.SUPPRESS)
    d.add_argument("--no-stdout", action="store_true", help=argparse.SUPPRESS)

    sv = sub.add_parser("service", parents=[common], help="install the daemon as a user service (launchd, systemd, Task Scheduler)")
    sv.add_argument("action", choices=("install", "uninstall", "status"))
    sv.add_argument("--dry-run", action="store_true", help="print what would be written and run")

    t = sub.add_parser("tail", parents=[common], help="print alert lines (for a session monitor)")
    t.add_argument("--follow", action="store_true", help="keep printing new alert lines as they arrive")
    t.add_argument("--since", default=None, metavar="DURATION", help="only lines newer than this (30m, 2h)")
    t.add_argument("--min", default="info", choices=("info", "warn", "crit"))
    t.add_argument("--for", dest="for_", default=None, metavar="DURATION",
                   help="follow and exit cleanly after this long (implies --follow)")

    r = sub.add_parser("run", parents=[common], help="runs, with a named budget or watch only: start, list, show, end")
    rs = r.add_subparsers(dest="run_cmd", required=True)
    st = rs.add_parser("start", parents=[common, with_fresh])
    st.add_argument("name")
    st.add_argument("--budget", action="append",
                    help="POOL:+POINTS or POOL:TARGET%% (repeatable); leave out for a watch-only run when no budget was agreed")
    st.add_argument("--until", default=None,
                    help="HH:MM, +DURATION (e.g. +6h), ISO time, or reset (default reset; with no --budget give a time)")
    # No defaults here: start_run refuses these when typed without a --budget, and fills in weekly, 90%, 100% otherwise.
    st.add_argument("--window", default=None, choices=("weekly", "5h"))
    st.add_argument("--no-new-work", default=None, help="share of the budget (90%%) or plan percent (85%%abs)")
    st.add_argument("--stop", default=None, help="share of the budget (100%%) or plan percent (95%%abs)")
    st.add_argument("--plan", help="run-planner plan JSON (runplan plan ... --json --out plan.json)")
    st.add_argument("--worktree", action="append", help="a worktree to watch for commits (repeatable)")
    st.add_argument("--lane", action="append", help="a glob of lane output files (repeatable; optional <stem>.pid sidecars tracked)")
    st.add_argument("--pid", action="append", type=int, help="a lane process id (repeatable)")
    st.add_argument("--workflow", help="the workflow id whose agents belong to this run")
    st.add_argument("--reading", action="append", help="POOL:PERCENT_USED when no probe can read it")
    rs.add_parser("list", parents=[common])
    sh = rs.add_parser("show", parents=[common])
    sh.add_argument("name")
    en = rs.add_parser("end", parents=[common, with_fresh])
    en.add_argument("name")
    en.add_argument("--reading", action="append", help="POOL:PERCENT_USED when no probe can read it")

    b = sub.add_parser("brake", parents=[common], help="set, lift, check or list brakes (a human decides)")
    bs = b.add_subparsers(dest="brake_cmd", required=True)
    bset = bs.add_parser("set", parents=[common])
    bset.add_argument("name", help="a run name or all")
    bset.add_argument("--hold", action="store_true", help="hold (start nothing new) instead of stop")
    bset.add_argument("--why", required=True)
    bset.add_argument("--owner-said", help="the owner's words approving this (required with no terminal)")
    bset.add_argument("--yes", action="store_true", help="skip the terminal confirmation")
    bl = bs.add_parser("lift", parents=[common])
    bl.add_argument("name")
    bl.add_argument("--hold", action="store_true")
    bl.add_argument("--owner-said")
    bl.add_argument("--yes", action="store_true")
    bc = bs.add_parser("check", parents=[common])
    bc.add_argument("name")
    bc.add_argument("--quiet", action="store_true")
    bs.add_parser("list", parents=[common])

    ins = sub.add_parser("install", parents=[common], help="install runwatch CLI and wire agent skills")
    ins.add_argument("--project", nargs="?", const=".", default=None, help="install skills into a project dir")
    ins.add_argument("--dev", action="store_true", help="link directly to this checkout instead of copying")
    ins.add_argument("--cli", help="comma-separated CLIs to install skills for (claude,agy,codex,grok)")
    ins.add_argument("--all", action="store_true", dest="install_all", help="install skills for all 4 CLIs")
    ins.add_argument("--dry-run", action="store_true", help="preview planned paths without writing anything")
    ins.add_argument("--force", action="store_true", help="replace an existing unmanaged run-watcher skill directory")
    ins.add_argument("--hooks", action="store_true",
                     help="print the Claude Code hooks fragment and where it belongs (installs nothing else)")
    ins.add_argument("--write", metavar="user|local|FILE",
                     help="with --hooks: merge them into that settings file, keeping its other hooks")
    hk = sub.add_parser("hook", help="Claude Code hook entry points: pre-tool, session-start, prompt "
                                     "(`runwatch hook --help`; the settings run runwatch-hook, the same code)")
    hk.add_argument("hook_args", nargs=argparse.REMAINDER)
    sub.add_parser("update", parents=[common], help="pull latest (git install) and refresh installed skills")
    un = sub.add_parser("uninstall", parents=[common],
                        help="remove managed skills, runwatch's Claude Code hooks and the CLI link")
    un.add_argument("--project", nargs="?", const=".", default=None)
    un.add_argument("--hooks", action="store_true",
                    help="only take runwatch's hooks out of Claude Code's settings (other hooks stay)")
    un.add_argument("--purge", action="store_true", help="also remove watch.ini, state, cache, and the git checkout")
    doc = sub.add_parser("doctor", parents=[common, with_fresh],
                         help="check CLI, PATH, skills, config, probes, daemon, sinks, hooks")
    doc.add_argument("--no-probes", action="store_true", help="skip live probes")
    cf = sub.add_parser("config", parents=[common], help="path to watch.ini (created from the example if missing)")
    cf.add_argument("--show", action="store_true", help="print the contents of watch.ini")
    ta = sub.add_parser("test-alert", parents=[common], help="one INFO line through every sink")
    ta.add_argument("--push", action="store_true", help="include the phone push hook")
    rp = sub.add_parser("replay", parents=[common], help="replay a finished run's Claude logs: when would it have fired")
    rp.add_argument("dir", help="folder of Claude Code JSONL logs to replay")
    rp.add_argument("--start", type=float, required=True, help="plan percent used when the run started")
    rp.add_argument("--reset", required=True, help="when the weekly plan resets (ISO timestamp)")
    rp.add_argument("--every", default="120", metavar="DURATION",
                    help="assessment step in seconds (120) or duration (15m, 2h; default 120s)")
    rp.add_argument("--rate-max", type=float, default=4.0, help="burn rate ceiling in points/hour (default 4.0)")
    rp.add_argument("--since", default=None, metavar="ISO|DURATION",
                    help="only include log messages at or after this ISO time or lookback (e.g. 24h)")
    rp.add_argument("--until", default=None, metavar="ISO|DURATION",
                    help="only include log messages at or before this ISO time or lookback")
    return ap


def cmd_hook(a):
    from .hooks import main as hook_main
    return hook_main(a.hook_args)


COMMANDS = {"status": cmd_status, "explain": cmd_explain, "run": cmd_run, "brake": cmd_brake, "tail": cmd_tail,
            "test-alert": cmd_test_alert, "config": cmd_config, "daemon": cmd_daemon, "service": cmd_service,
            "replay": cmd_replay, "install": cmd_install, "update": cmd_update, "uninstall": cmd_uninstall,
            "doctor": cmd_doctor, "hook": cmd_hook}


def _emit_error(a, msg):
    if getattr(a, "json", False):
        print(json.dumps({"error": msg}, indent=2))
    else:
        print(msg, file=sys.stderr)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    args = sys.argv[1:] if argv is None else list(argv)
    if args[:1] == ["hook"]:
        # Before argparse: a usage error exits 2, and a PreToolUse hook that exits 2 blocks the call.
        from .hooks import main as hook_main
        return hook_main(args[1:])
    a = build_parser().parse_args(argv)
    for k, v in (("config", None), ("fresh", False), ("json", False)):
        if not hasattr(a, k):
            setattr(a, k, v)
    try:
        return COMMANDS[a.cmd](a) or 0
    except ConfigError as e:
        _emit_error(a, str(e))
        return 2
    except SystemExit as e:
        if isinstance(e.code, str):
            _emit_error(a, e.code)
            return 2
        msg = getattr(e, "msg", None)
        if msg:
            _emit_error(a, msg)
        return e.code if isinstance(e.code, int) else 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        crash = state_dir() / "crash.log"
        try:
            crash.parent.mkdir(parents=True, exist_ok=True)
            with open(crash, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + traceback.format_exc() + "\n")
        except OSError:
            crash = None
        print(f"runwatch: internal error (a bug). Traceback: {crash or 'not saved'}", file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())

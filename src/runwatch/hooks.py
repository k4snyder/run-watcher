"""Claude Code hooks: the harness applies the brake, keeps the watcher running and passes on new alerts.

Opt-in: `runwatch install --hooks` prints the settings fragment, and nothing runs until the owner wires it.

  runwatch hook pre-tool        PreToolUse: a call that starts new work meets the brake; hold or stop blocks it
  runwatch hook session-start   SessionStart: start the watcher when it is not running (one line when it did)
  runwatch hook prompt          UserPromptSubmit: new WARN/CRIT alert lines and brake changes since the last prompt

Each hook reads Claude Code's JSON on stdin, prints at most one answer and exits 0. When the watcher's state cannot
be read, the call goes ahead with a visible note: a broken watcher must never stall a session. The hooks only read
the brake folder; setting or lifting a brake stays with the owner (`runwatch brake`).

A session obeys the brakes on `all` and on every run it belongs to: a run named by `--run` in the hook's arguments
or by RUNWATCH_RUN in its environment, a run whose `--worktree` holds its working directory, and a run it joined
itself by running `runwatch run start NAME` or `runwatch brake check NAME` (its subagents share the session).
"""
import argparse
import json
import math
import os
import re
import shlex
import shutil
import sys
import time
import traceback
from pathlib import Path

from . import config_dir, state_dir
from .brake import GO, HOLD, LEVELS, MESSAGES, STOP, read_entry, valid_name

EVENTS = ("pre-tool", "session-start", "prompt")
SPAWN_TOOLS = ("Agent", "Task", "Workflow")   # every call starts an agent; Task is Agent's older name
SHELL_TOOLS = ("Bash", "PowerShell")          # new work when backgrounded, or when they launch an agent CLI
MATCHER = "|".join(SPAWN_TOOLS + SHELL_TOOLS)
SESSIONS_DIR = "hook-sessions"
DEFAULT_MAX = 4
DEFAULT_LOOKBACK = "30m"
MAX_LOOKBACK_S = 24 * 3600
PRUNE_AFTER_S = 14 * 86400
MAX_LINE = 300

HELP = """usage: runwatch hook {pre-tool,session-start,prompt} [options]   (Claude Code's hook JSON on stdin)

  pre-tool        PreToolUse: a call that starts new work (a subagent, a workflow, a background shell
                  command, a headless claude -p / codex exec / agy -p / grok -p run) meets the brake:
                  hold or stop blocks it with the brake's message; go stays silent
  session-start   SessionStart: `runwatch daemon --ensure`, one line only when it started the watcher
  prompt          UserPromptSubmit: new WARN/CRIT alert lines and brake changes since the last prompt

options:
  --run NAME        this session belongs to run NAME (repeatable; RUNWATCH_RUN=NAME[,NAME] works too)
  --tool NAME       pre-tool: every call of this tool also counts as new work (add it to the matcher too)
  --config PATH     watch.ini (default ~/.config/run-watcher/watch.ini)
  --idle-exit DUR   session-start: a watcher it starts exits after this long with no run and no activity
  --max N           prompt: at most N alert lines (default 4)
  --lookback DUR    prompt: how far back the first prompt of a session looks (default 30m)

`runwatch install --hooks` prints the settings that wire them. Every hook exits 0; one that cannot read
the watcher's state lets the call through and says so. The hooks never set or lift a brake.
"""


# ---------------------------------------------------------------- which calls start work

_PUNCT = "();<>|&\n"
_ASSIGN_RX = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_RX = re.compile(r"(?:python(?:\d+(?:\.\d+)*)?w?|py)")
_HEREDOC_RX = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
# Commands that run the next word as the command, with the options of theirs that take a value.
_WRAPPERS = {
    "nohup": (), "exec": (), "command": (), "builtin": (), "time": (), "setsid": (),
    "env": ("-u", "--unset", "-C", "--chdir", "-S", "--split-string"),
    "nice": ("-n", "--adjustment"),
    "timeout": ("-s", "--signal", "-k", "--kill-after"),
    "caffeinate": ("-t", "-w"),
    "stdbuf": ("-i", "-o", "-e", "--input", "--output", "--error"),
}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_PWSH = {"pwsh", "powershell"}
_PS_BACKGROUND = {"start-process", "saps", "start-job", "start-threadjob"}
# Background commands that start no work: run-watcher itself (`runwatch tail --follow`) and waiting.
_QUIET = {"runwatch", "cd", "sleep", "echo", "printf", "true", ":", "tail", "wait"}
_LOCAL_SLASH = {"/usage", "/cost"}  # `claude -p /usage` reads the plan; it runs no model


def _base(word):
    """'/usr/local/bin/claude' or 'C:\\Tools\\claude.exe' -> 'claude'."""
    base = re.split(r"[\\/]", word)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def _strip_heredocs(text):
    """Drop here-document bodies: they are text fed to a command, not commands."""
    keep, pending = [], []
    for line in text.split("\n"):
        if pending:
            delim, dash = pending[0]
            if (line.lstrip("\t") if dash else line).rstrip("\r") == delim:
                pending.pop(0)
            continue
        keep.append(line)
        pending += [(m.group(3), m.group(1) == "-") for m in _HEREDOC_RX.finditer(line)]
    return "\n".join(keep)


def _segments(command):
    """[(words, backgrounded)]: the simple commands of a shell line, separators and redirections dropped."""
    text = _strip_heredocs(command)
    try:
        lx = shlex.shlex(text, posix=True, punctuation_chars=_PUNCT)
        lx.whitespace = " \t\r"
        lx.whitespace_split = True
        tokens = list(lx)
    except ValueError:  # unbalanced quotes: plain words are still better than nothing
        tokens = text.replace("\n", " ; ").split()
    segs, cur, skip = [], [], False
    for tok in tokens:
        if skip:
            skip = False
            continue
        if tok and all(c in _PUNCT for c in tok):
            if "<" in tok or ">" in tok:
                skip = True  # a redirection; the next word is its target
                continue
            if cur:
                segs.append((cur, tok == "&"))
            cur = []
            continue
        cur.append(tok)
    if cur:
        segs.append((cur, False))
    return segs


def _command(words):
    """(name, args) of one simple command, past VAR=value assignments and wrappers such as nohup and timeout."""
    i, n = 0, len(words)
    while i < n:
        word = words[i]
        if _ASSIGN_RX.match(word):
            i += 1
            continue
        name = _base(word)
        if name in _WRAPPERS:
            takes = _WRAPPERS[name]
            i += 1
            while i < n and words[i].startswith("-") and words[i] != "-":
                flag = words[i]
                i += 1
                if flag in takes and i < n:
                    i += 1
            if name == "timeout" and i < n:  # its duration
                i += 1
            continue
        args = words[i + 1:]
        if _PYTHON_RX.fullmatch(name):  # python -m runwatch ..., python /path/to/bin/runwatch ...
            j = 0
            while j < len(args) and args[j].startswith("-") and args[j] != "-m":
                j += 1
            if args[j:j + 2] == ["-m", "runwatch"]:
                return "runwatch", args[j + 2:]
            if j < len(args) and _base(args[j]) == "runwatch":
                return "runwatch", args[j + 1:]
        return name, args
    return "", []


def _inner_script(name, args):
    """The script of `bash -c SCRIPT`, `pwsh -Command SCRIPT` or `cmd /c SCRIPT`; None for anything else."""
    if name in _SHELLS:
        for i, a in enumerate(args):
            if a.startswith("-") and not a.startswith("--") and "c" in a[1:]:
                return args[i + 1] if i + 1 < len(args) else None
            if not a.startswith("-"):
                return None  # a script file, which the hook does not read
        return None
    if name in _PWSH or name == "cmd":
        for i, a in enumerate(args):
            if a.lower() in ("-c", "-command", "/c", "/k"):
                return " ".join(args[i + 1:])
    return None


def _agent_cli(name, args):
    """True when this command starts a headless agent run: claude -p, codex exec, agy/gemini/grok -p."""
    if name == "claude":
        return any(a in ("-p", "--print") for a in args) and not any(a in _LOCAL_SLASH for a in args)
    if name == "codex":
        return "exec" in args or args[:1] == ["e"]
    if name in ("agy", "gemini", "grok"):
        return any(a in ("-p", "--prompt") or a.startswith("--prompt=") for a in args)
    return False


def _truthy(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v == 1
    return isinstance(v, str) and v.strip().lower() in ("true", "1", "yes")


def _shell_work(command, background, depth=0):
    cmds = []
    for words, bg in _segments(command):
        name, args = _command(words)
        if not name:
            continue
        if _agent_cli(name, args):
            return f"starts a headless {name} run"
        inner = _inner_script(name, args) if depth < 2 else None
        if inner:
            found = _shell_work(inner, False, depth + 1)
            if found:
                return found
        cmds.append((name, bg))
    for name, bg in cmds:
        if name in _PS_BACKGROUND or (bg and name not in _QUIET):
            return "starts a background process"
    if background and cmds and not all(name in _QUIET for name, _ in cmds):
        return "runs a shell command in the background"
    return ""


def starts_work(tool, tool_input, extra_tools=()):
    """The new work this call would start, as a phrase ('spawns a subagent'); '' when it starts none."""
    if tool in SPAWN_TOOLS:
        return "starts a workflow" if tool == "Workflow" else "spawns a subagent"
    if tool in extra_tools:
        return f"calls {tool}, which the hook's --tool counts as new work"
    if tool not in SHELL_TOOLS:
        return ""
    return _shell_work(str(tool_input.get("command") or ""), _truthy(tool_input.get("run_in_background")))


# ---------------------------------------------------------------- which runs this session belongs to

_RUN_VALUE_OPTS = {"--config", "--budget", "--until", "--window", "--no-new-work", "--stop", "--plan",
                   "--worktree", "--lane", "--pid", "--workflow", "--reading"}
_CLAIMS = {("run", "start"): "join", ("brake", "check"): "join", ("run", "end"): "leave"}


def runwatch_claims(command):
    """[('join'|'leave', run)] from `runwatch run start NAME`, `brake check NAME` and `run end NAME` in a shell line."""
    out = []
    for words, _ in _segments(command):
        name, args = _command(words)
        if name != "runwatch":
            continue
        pos, i = [], 0
        while i < len(args):
            a = args[i]
            if a.startswith("-"):
                i += 2 if (a in _RUN_VALUE_OPTS and "=" not in a) else 1
                continue
            pos.append(a)
            i += 1
        act = _CLAIMS.get(tuple(pos[:2])) if len(pos) >= 3 else None
        if act and pos[2] != "all" and valid_name(pos[2]):
            out.append((act, pos[2]))
    return out


def session_key(data):
    """A file-safe key for the Claude session ('unknown' when the input has none)."""
    raw = str((data or {}).get("session_id") or "")
    return re.sub(r"[^A-Za-z0-9_-]", "", raw)[:80] or "unknown"


def _agent_key(data):
    return re.sub(r"[^A-Za-z0-9_-]", "", str((data or {}).get("agent_id") or ""))[:80] or "main"


def _session_dir(sid):
    return state_dir() / SESSIONS_DIR / sid


def learn(sid, command):
    """Remember the runs this session joined or left through its own runwatch commands (best effort)."""
    for act, run in runwatch_claims(command):
        p = _session_dir(sid) / "runs" / run
        try:
            if act == "join":
                p.parent.mkdir(parents=True, exist_ok=True)
                p.touch()
            elif p.exists():
                p.unlink()
        except OSError:
            pass  # the run is still found from RUNWATCH_RUN, --run or its worktree


def learned_runs(sid):
    d = _session_dir(sid) / "runs"
    try:
        return sorted(p.name for p in d.iterdir() if valid_name(p.name))
    except FileNotFoundError:
        return []


def _inside(child, parent):
    try:
        c = os.path.normcase(os.path.realpath(os.path.expanduser(child)))
        p = os.path.normcase(os.path.realpath(os.path.expanduser(parent)))
        return os.path.commonpath([c, p]) == p
    except (OSError, ValueError):
        return False


def bound_runs(data, opts, env=None):
    """(run names this session obeys besides 'all', notes on anything that could not be read)."""
    env = os.environ if env is None else env
    names, notes = [], []

    def add(name, source):
        name = (name or "").strip()
        if not name or name == "all":
            return
        if not valid_name(name):
            notes.append(f"ignored the bad run name {name!r} from {source}")
        elif name not in names:
            names.append(name)

    for name in getattr(opts, "run", None) or []:
        add(name, "--run")
    for name in re.split(r"[,\s]+", env.get("RUNWATCH_RUN") or ""):
        add(name, "RUNWATCH_RUN")
    try:
        for name in learned_runs(session_key(data)):
            add(name, "this session")
    except OSError as e:
        notes.append(f"this session's runs could not be read ({e.__class__.__name__})")
    cwd = data.get("cwd") if isinstance(data, dict) else None
    if isinstance(cwd, str) and cwd:
        try:
            from .runs import list_runs
            for run in list_runs():
                if any(_inside(cwd, w) for w in run.get("worktrees") or []):
                    add(run["name"], "its worktree")
        except (Exception, SystemExit) as e:  # an unreadable run file must not stall the session
            notes.append(f"open runs could not be read ({e.__class__.__name__})")
    return names, notes


# ---------------------------------------------------------------- the brake, read only

def _short(e):
    text = str(e).strip().splitlines()[0] if str(e).strip() else e.__class__.__name__
    return text if len(text) <= 160 else text[:159] + "…"


def brake_dir_for(config=None):
    """(the brake folder named in watch.ini, notes). Reads watch.ini without creating or validating anything."""
    from .config import Config, ConfigError
    path = Path(config).expanduser() if config else config_dir() / "watch.ini"
    notes = []
    if config and not path.exists():
        notes.append(f"{path} does not exist, so the default brake folder was checked")
    try:
        return Config(path).brake_dir(), notes
    except (ConfigError, OSError, ValueError) as e:
        notes.append(f"watch.ini could not be read ({_short(e)}), so the default brake folder was checked")
        return state_dir() / "brake", notes


def read_brakes(brake_dir, names):
    """(code, entries, notes): the strongest brake on 'all' or these runs, decided as `runwatch brake check` does.

    The same files per run (NAME and all stop, NAME.hold and all.hold hold); stop beats hold. A file that
    cannot be stat'ed (not merely absent) becomes a note instead of a crash."""
    d = Path(brake_dir)
    found, notes = [], []
    for name in ["all"] + [n for n in names if n != "all"]:
        for fname, level in ((name, STOP), (f"{name}.hold", HOLD)):
            p = d / fname
            try:
                os.stat(p)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as e:
                notes.append(f"the brake folder could not be read ({e.__class__.__name__})")
                continue
            found.append((level, read_entry(p)))
    code = max((lvl for lvl, _ in found), default=GO)
    return code, [e for lvl, e in found if lvl == code], list(dict.fromkeys(notes))


def describe(code, entries, now=None):
    """'hold brake on night-run (over pace, set 22:10)' for the brakes of one level."""
    from .util import local_day_hm, parse_iso
    parts = []
    for e in entries:
        bits = []
        why = " ".join(str(e.get("why") or "").split())
        if why:
            bits.append(why if len(why) <= 80 else why[:79] + "…")
        ts = parse_iso(e.get("at")) or e.get("since_ts")
        if isinstance(ts, (int, float)):
            bits.append(f"set {local_day_hm(ts, now)}")
        parts.append(e["name"] + (f" ({', '.join(bits)})" if bits else ""))
    return f"{LEVELS[code]} brake on " + " and ".join(parts)


def _signature(code, entries):
    return sorted(f"{LEVELS[code]}:{e['name']}" for e in entries) if code != GO else []


def _told_path(sid):
    return _session_dir(sid) / "told.json"


def _first_telling(sid, agent, sig):
    """True the first time this agent of this session meets these brakes (then remembered)."""
    from .util import atomic_write, read_json
    p = _told_path(sid)
    told = read_json(p, {})
    told = told if isinstance(told, dict) else {}
    if told.get(agent) == sig:
        return False
    told[agent] = sig
    try:
        atomic_write(p, json.dumps(told))
    except OSError:
        pass
    return True


def _forget_telling(sid, agent):
    """Once no brake applies, the next brake is told again (best effort)."""
    from .util import atomic_write, read_json
    p = _told_path(sid)
    try:
        if not p.exists():
            return
        told = read_json(p, {})
        if isinstance(told, dict) and told.pop(agent, None) is not None:
            atomic_write(p, json.dumps(told))
    except OSError:
        pass


# ---------------------------------------------------------------- the three hooks

def pre_tool(data, opts, env=None):
    """PreToolUse. -> the JSON answer as a dict, or None for silence (the call goes on as usual)."""
    tool = data.get("tool_name") if isinstance(data.get("tool_name"), str) else ""
    tin = data.get("tool_input") if isinstance(data.get("tool_input"), dict) else {}
    sid, agent = session_key(data), _agent_key(data)
    if tool in SHELL_TOOLS:
        learn(sid, str(tin.get("command") or ""))
    work = starts_work(tool, tin, getattr(opts, "tool", None) or ())
    bdir, notes = brake_dir_for(getattr(opts, "config", None))
    names, more = bound_runs(data, opts, env)
    code, entries, errs = read_brakes(bdir, names)
    notes = list(getattr(opts, "notes", None) or []) + notes + more + errs
    if code != GO:
        what = describe(code, entries)
        said = f"run-watcher: the owner's {what} says \"{MESSAGES[code]}\"."
        if work:
            return {"systemMessage": f"run-watcher: {what}; held back a call that {work}.",
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse", "permissionDecision": "deny",
                        "permissionDecisionReason": (f"{said} This call {work}, which is new work, so it was not run. "
                                                     "Only the owner lifts the brake.")}}
        # The call itself goes ahead (finishing a step, committing, a handoff); the agent still has to hear it.
        # A stop is repeated on every call, a hold is told once per agent.
        if code == STOP or _first_telling(sid, agent, _signature(code, entries)):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": (
                f"{said} Subagents, workflows and background commands stay blocked until the owner lifts it.")}}
        return None
    _forget_telling(sid, agent)
    if work and notes:
        note = "; ".join(dict.fromkeys(notes))
        return {"systemMessage": f"run-watcher could not fully check the brake ({note}); the call went ahead.",
                "hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": (
                    f"run-watcher could not fully check the brake before this call ({note}), so the call went ahead "
                    "unchecked. `runwatch brake check RUN` reads the brake by hand.")}}
    return None


def session_start(data, opts, status=None, spawn=None, sleep=time.sleep, load=None):
    """SessionStart: `runwatch daemon --ensure`. -> one line when it started the watcher, else None."""
    from . import daemon as dm
    from .config import ConfigError, load_config
    status = status or dm.daemon_status
    config = getattr(opts, "config", None)
    try:
        if status().get("running"):
            return None
        (load or load_config)(config, quiet=True)  # as `daemon --ensure` does: a broken watch.ini stops here
        extra = []
        if config:
            extra += ["--config", str(Path(config).expanduser())]
        if getattr(opts, "idle_exit", None):
            extra += ["--idle-exit", opts.idle_exit]
        pid = (spawn or dm.spawn_detached)(extra=extra)
    except ConfigError as e:
        return {"systemMessage": f"run-watcher did not start its watcher: {_short(e)}"}
    except (Exception, SystemExit) as e:
        return {"systemMessage": f"run-watcher could not start its watcher ({_short(e)}); "
                                 "`runwatch daemon --ensure` starts it by hand."}
    notes = list(getattr(opts, "notes", None) or [])
    tail = f" ({'; '.join(notes)})" if notes else ""
    for _ in range(int(dm.ENSURE_WAIT_S / 0.1)):  # confirm a watcher holds the lock (ours, or one that won a race)
        st = status()
        if st.get("running"):
            won = st.get("pid") or pid
            if won != pid:
                return None  # another session started it a moment earlier
            return f"run-watcher started its watcher (pid {won}); its alert lines go to `runwatch tail`.{tail}"
        sleep(0.1)
    return (f"run-watcher started its watcher (pid {pid}), which has not taken its lock yet; "
            f"see {state_dir() / 'daemon.out'}.{tail}")


def _rid(r):
    return f"{r.get('ts')}|{r.get('key')}|{r.get('state')}"


def _alert_ok(r):
    return isinstance(r, dict) and isinstance(r.get("ts"), (int, float)) and r.get("state") != "END" and all(
        isinstance(r.get(k), str) for k in ("severity", "state", "key", "sentence"))


def prompt(data, opts, env=None, now=None):
    """UserPromptSubmit. -> context lines (new WARN/CRIT alert lines, a brake change), or None when nothing is new."""
    from .alerts import SEV, read_alerts, record_line
    from .util import atomic_write, fmt_duration, iso_utc, read_json
    now = time.time() if now is None else now
    sid = session_key(data)
    cpath = _session_dir(sid) / "prompt.json"
    cur = read_json(cpath, {})
    cur = cur if isinstance(cur, dict) else {}
    first = not isinstance(cur.get("ts"), (int, float))
    lookback = getattr(opts, "lookback_s", None) or 30 * 60
    start = max(now - lookback if first else float(cur["ts"]), now - MAX_LOOKBACK_S)
    seen = set() if first else set(x for x in cur.get("seen") or [] if isinstance(x, str))

    rows = [r for r in read_alerts(state_dir(), since_ts=start, min_sev="warn") if _alert_ok(r)]
    latest = {}
    for r in rows:  # oldest first, so a later line for the same key replaces an earlier one
        if r["ts"] > start or _rid(r) not in seen:
            latest[r["key"]] = r
    chosen = sorted(latest.values(), key=lambda r: (-SEV.get(r["severity"], 0), -r["ts"]))
    limit = getattr(opts, "max", None) or DEFAULT_MAX

    bdir, _ = brake_dir_for(getattr(opts, "config", None))
    names, _ = bound_runs(data, opts, env)
    code, entries, _ = read_brakes(bdir, names)
    sig = _signature(code, entries)
    prev = [] if first else sorted(x for x in cur.get("brakes") or [] if isinstance(x, str))

    lines = []
    if sig != prev:
        if code != GO:
            lines.append(f"run-watcher: the owner's {describe(code, entries, now)} says \"{MESSAGES[code]}\".")
        else:
            lines.append("run-watcher: the brake was lifted; no brake applies to this session now.")
    if chosen:
        span = f"in the last {fmt_duration(now - start)}" if first else "since the last prompt"
        lines.append(f"run-watcher alert lines {span} (a suggested command is for the owner to approve):")
        for r in chosen[:limit]:
            ln = record_line(r)
            lines.append(ln if len(ln) <= MAX_LINE else ln[:MAX_LINE - 1] + "…")
        if len(chosen) > limit:
            mins = max(1, int(math.ceil((now - start) / 60)))
            lines.append(f"… and {len(chosen) - limit} more: `runwatch tail --since {mins}m --min warn`")

    top = max((r["ts"] for r in rows), default=None)
    new_ts = start if top is None else max(top, start)
    try:
        atomic_write(cpath, json.dumps({"ts": new_ts, "seen": [_rid(r) for r in rows if r["ts"] == new_ts],
                                        "brakes": sig, "at": iso_utc(now)}))
    except OSError:
        pass  # the next prompt may repeat a line; better than no line
    _prune(now)
    return "\n".join(lines) if lines else None


def _newest(d):
    times = []
    for p in (d, d / "prompt.json", d / "told.json", d / "runs"):
        try:
            times.append(p.stat().st_mtime)
        except OSError:
            pass
    try:
        times += [p.stat().st_mtime for p in (d / "runs").iterdir()]
    except OSError:
        pass
    return max(times, default=0)


def _prune(now):
    """Forget sessions untouched for two weeks, at most once a day."""
    root = state_dir() / SESSIONS_DIR
    mark = root / ".pruned"
    try:
        if now - mark.stat().st_mtime < 86400:
            return
    except OSError:
        pass
    try:
        for d in root.iterdir():
            if d.is_dir() and now - _newest(d) > PRUNE_AFTER_S:
                shutil.rmtree(d, ignore_errors=True)
        mark.touch()
    except OSError:
        pass


# ---------------------------------------------------------------- entry point

class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _parse(argv):
    """Options, read leniently: a hook must never fail on its own arguments (exit 2 would block the call)."""
    from .util import parse_minutes
    ap = _Parser(prog="runwatch hook", add_help=False)
    ap.add_argument("event", nargs="?")
    ap.add_argument("--run", action="append", default=[])
    ap.add_argument("--tool", action="append", default=[])
    ap.add_argument("--config")
    ap.add_argument("--idle-exit")
    ap.add_argument("--max", default=str(DEFAULT_MAX))
    ap.add_argument("--lookback", default=DEFAULT_LOOKBACK)
    ap.add_argument("-h", "--help", action="store_true")
    notes = []
    try:
        opts, unknown = ap.parse_known_args(argv)
    except ValueError as e:
        notes.append(f"hook options not understood ({e})")
        opts, unknown = ap.parse_known_args([])
        opts.event = argv[0] if argv and not argv[0].startswith("-") else None
    if unknown:
        notes.append(f"ignored unknown hook option(s) {' '.join(unknown)}")
    try:
        opts.max = min(20, max(1, int(opts.max)))
    except (TypeError, ValueError):
        notes.append(f"ignored --max {opts.max!r}")
        opts.max = DEFAULT_MAX
    try:
        opts.lookback_s = parse_minutes(opts.lookback) * 60.0
        if opts.lookback_s <= 0:
            raise ValueError(opts.lookback)
    except (TypeError, ValueError):
        notes.append(f"ignored --lookback {opts.lookback!r}")
        opts.lookback_s = parse_minutes(DEFAULT_LOOKBACK) * 60.0
    if opts.idle_exit:
        try:
            if parse_minutes(opts.idle_exit) <= 0:
                raise ValueError(opts.idle_exit)
        except (TypeError, ValueError):
            notes.append(f"ignored --idle-exit {opts.idle_exit!r}")
            opts.idle_exit = None
    opts.notes = notes
    return opts


def read_input(stream=None):
    """(the hook's JSON object, None) or ({}, why it could not be read)."""
    stream = sys.stdin if stream is None else stream
    if stream is None:
        return {}, "no hook input"
    try:
        if stream.isatty():
            return {}, "no hook input (stdin is a terminal)"
    except (AttributeError, OSError, ValueError):
        pass
    try:
        raw = stream.buffer.read() if hasattr(stream, "buffer") else stream.read()
    except (OSError, ValueError) as e:
        return {}, f"the hook input could not be read ({e.__class__.__name__})"
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    raw = raw.strip().lstrip("\ufeff")
    if not raw:
        return {}, "the hook input was empty"
    try:
        data = json.loads(raw)
    except ValueError:
        return {}, "the hook input was not JSON"
    if not isinstance(data, dict):
        return {}, "the hook input was not a JSON object"
    return data, None


def _crash_log(where):
    try:
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        with open(sd / "crash.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + f"hook {where}\n" + traceback.format_exc() + "\n")
        return sd / "crash.log"
    except OSError:
        return "not saved"


def _emit(out):
    if out is None:
        return
    text = out if isinstance(out, str) else json.dumps(out)
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def main(argv):
    """`runwatch hook EVENT [options]`. Always exits 0: every decision is in what it prints."""
    opts = _parse(list(argv))
    if opts.help or not opts.event:
        sys.stdout.write(HELP)
        return 0
    if opts.event not in EVENTS:
        _emit({"systemMessage": f"run-watcher: unknown hook {opts.event!r} (expected {', '.join(EVENTS)}); "
                                "nothing was checked."})
        return 0
    data, err = read_input()
    if os.environ.get("RUNWATCH_DAEMON") == "1":
        # The watcher's usage probes (its own and run-planner's `claude -p /usage`) start Claude Code, which runs
        # these hooks with the watcher's environment. Doing nothing there stops a probe that outlives a stopping
        # watcher from starting a second one.
        return 0
    try:
        if opts.event == "pre-tool":
            if err:
                if "terminal" in err:
                    sys.stderr.write("pipe Claude Code's hook JSON in, for example: "
                                     "echo '{\"tool_name\": \"Agent\"}' | runwatch hook pre-tool\n")
                out = {"systemMessage": f"run-watcher: {err}, so the brake was not checked for this call."}
            else:
                out = pre_tool(data, opts)
        elif opts.event == "session-start":
            out = session_start(data, opts)
        else:
            out = prompt(data, opts)
    except (Exception, SystemExit):
        where = _crash_log(opts.event)
        out = {"systemMessage": f"run-watcher hook {opts.event} failed (a bug; traceback in {where}); "
                                "the call went ahead unchecked."}
    _emit(out)
    return 0

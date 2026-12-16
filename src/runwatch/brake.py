"""The brake: a directory of files every agent checks. Only a human sets or lifts it; the daemon never writes here.

  all          stop: every run stops at its next check-in
  <run>        stop: that run stops
  all.hold     hold: every run finishes its step and starts nothing new
  <run>.hold   hold: that run starts nothing new
"""
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

from . import state_dir
from .util import iso_utc

NAME_RX = re.compile(r"[A-Za-z0-9_.-]{1,40}")
GO, HOLD, STOP = 0, 30, 31
LEVELS = {GO: "go", HOLD: "hold", STOP: "stop"}
# What `runwatch brake check` prints; the Claude Code hooks return the same words.
MESSAGES = {GO: "go", HOLD: "hold: finish the step you are on, start nothing new",
            STOP: "stop: commit or note your work, write your handoff, return"}


class BrakeRefused(SystemExit):
    def __init__(self, msg, code=2):
        super().__init__(code)
        self.msg = msg

    def __str__(self):
        return self.msg


def valid_name(name):
    if name == "all":
        return True
    return bool(NAME_RX.fullmatch(name or "")) and not name.endswith(".hold") and name not in (".", "..")


def _check_name(name):
    if not valid_name(name):
        raise BrakeRefused(f"brake: bad run name {name!r} (letters, digits, _ . -, up to 40, not ending in .hold)")


def check(brake_dir, name):
    """0 go, 30 hold, 31 stop. A stat of four paths; no probe work."""
    d = Path(brake_dir)
    _check_name(name)
    if (d / "all").exists() or (d / name).exists():
        return STOP
    if (d / "all.hold").exists() or (d / f"{name}.hold").exists():
        return HOLD
    return GO


def read_entry(path):
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    try:
        data = json.loads(text.splitlines()[0]) if text else {}
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, IndexError):
        data = {"why": text} if text else {}  # an older plain-text brake still counts as set
    name = p.name[:-5] if p.name.endswith(".hold") else p.name
    data.setdefault("level", "hold" if p.name.endswith(".hold") else "stop")
    data["name"] = name
    data["file"] = str(p)
    try:
        data.setdefault("since_ts", p.stat().st_mtime)
    except OSError:
        pass
    return data


def list_brakes(brake_dir):
    d = Path(brake_dir)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.iterdir()):
        if p.is_file() and not p.name.startswith(".") and (valid_name(p.name) or (p.name.endswith(".hold") and valid_name(p.name[:-5]))):
            out.append(read_entry(p))
    return out


def applies(brake_dir, name):
    """The brakes that apply to a run name: [(level, entry)]."""
    d = Path(brake_dir)
    out = []
    for fname in ("all", name, "all.hold", f"{name}.hold"):
        p = d / fname
        if p.exists():
            e = read_entry(p)
            out.append((e["level"], e))
    return out


def _check_not_daemon():
    if os.environ.get("RUNWATCH_DAEMON") == "1":
        raise BrakeRefused("brake: refused, the watcher itself never sets or lifts the brake (RUNWATCH_DAEMON=1)")


def _stdin_is_tty():
    """True only for an interactive terminal (Windows CRT reports NUL / DEVNULL as a tty)."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint()
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        except (OSError, ValueError, AttributeError):
            return False
    return True


def _guard(owner_said, yes, isatty, ask, action):
    _check_not_daemon()
    if (owner_said or "").strip():
        return
    tty = _stdin_is_tty() if isatty is None else isatty
    if tty:
        if not yes:
            try:
                reply = (ask or input)(f"{action}? [y/N] ")
            except EOFError:
                raise BrakeRefused("brake: with no terminal, pass --owner-said \"<the owner's words approving this>\"; "
                                   "set or lift the brake only after the owner's yes")
            if reply.strip().lower() not in ("y", "yes"):
                raise BrakeRefused("brake: not changed", code=0)
    else:
        raise BrakeRefused("brake: with no terminal, pass --owner-said \"<the owner's words approving this>\"; "
                           "set or lift the brake only after the owner's yes")


def _log(brake_dir, rec):
    log = state_dir() / "brakes.log"
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def set_brake(brake_dir, name, hold=False, why="", owner_said="", yes=False, isatty=None, ask=None, by=None, now=None):
    _check_not_daemon()
    _check_name(name)
    level = "hold" if hold else "stop"
    if not (why or "").strip():
        raise BrakeRefused("brake: --why is required")
    _guard(owner_said, yes, isatty, ask, f"Set a {level} brake on {name}")
    d = Path(brake_dir)
    d.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    rec = {"at": iso_utc(now), "level": level, "by": by or _who(owner_said, isatty), "why": why.strip(),
           "owner_said": (owner_said or "").strip(), "host": socket.gethostname()}
    p = d / (f"{name}.hold" if hold else name)
    tmp = d / f".{p.name}.tmp"
    tmp.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    _log(d, {"action": "set", "name": name, **rec})
    return p


def lift_brake(brake_dir, name, hold=False, owner_said="", yes=False, isatty=None, ask=None, by=None, now=None):
    _check_not_daemon()
    _check_name(name)
    level = "hold" if hold else "stop"
    p = Path(brake_dir) / (f"{name}.hold" if hold else name)
    if not p.exists():
        return None
    _guard(owner_said, yes, isatty, ask, f"Lift the {level} brake on {name}")
    p.unlink()
    now = time.time() if now is None else now
    _log(brake_dir, {"action": "lift", "name": name, "level": level, "at": iso_utc(now),
                     "by": by or _who(owner_said, isatty), "owner_said": (owner_said or "").strip()})
    return p


def _who(owner_said="", isatty=None):
    for k in ("RUNWATCH_BY",):
        if os.environ.get(k):
            return os.environ[k]
    if (owner_said or "").strip():
        return "agent"
    tty = sys.stdin.isatty() if isatty is None else isatty
    return "terminal" if tty else "agent"

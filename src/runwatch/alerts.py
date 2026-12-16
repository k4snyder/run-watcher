"""Findings, the alert line format, the dedup state machine, and the sinks (stdout, log, jsonl, push hook, notify)."""
import collections
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .config import ConfigError
from .util import iso_utc

SEV = {"info": 0, "warn": 1, "crit": 2}
SEV_NAME = {0: "INFO", 1: "WARN", 2: "CRIT"}
VALID_STATES = {"NEW", "UP", "STILL", "CLEAR", "END"}
_QUIET_RX = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})(?:\s+(crit-only|mute))?\s*$", re.I)
MAX_SENTENCE = 160
CLEAR_AFTER_TICKS = 2
FLAP_WINDOW_S = 600
ROTATE_BYTES = 5 * 1024 * 1024
ROTATE_KEEP = 3


def finding(key, severity, sentence, facts=None, suggest=""):
    """A judge's output. severity is info|warn|crit."""
    if severity not in SEV:
        raise ValueError(f"bad severity {severity!r}")
    return {"key": clean_key(key), "severity": severity, "sentence": clean_sentence(sentence),
            "facts": facts or {}, "suggest": one_line(suggest or "")}


# Control characters, and the line and paragraph separators that also end a line. Names in a key or a suggestion
# can come from files agents wrote (a lane's output file), so none of them may break an alert line in two.
_CONTROL_RX = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
MAX_KEY = 200


def one_line(s):
    """Text on one line: control characters become spaces, runs of spaces one."""
    return " ".join(_CONTROL_RX.sub(" ", str(s)).split())


def clean_key(key):
    """A key fit for one alert line: no control characters and no pipes (they separate the line's fields)."""
    return _CONTROL_RX.sub("_", str(key)).replace("|", "_")[:MAX_KEY]


def clean_sentence(s):
    """One line, no pipes, at most 160 characters (it is the exact text pushed to a phone)."""
    s = one_line(str(s).replace("|", "/"))
    if len(s) > MAX_SENTENCE:
        s = s[: MAX_SENTENCE - 1].rstrip() + "…"
    return s


def format_line(ts, severity, state, key, sentence, suggest=""):
    """One alert line. Every field is made one line here too, so a record written by an older version is safe."""
    line = f"{iso_utc(ts)} {one_line(severity).upper()} {one_line(state)} {clean_key(key)} | {clean_sentence(sentence)}"
    suggest = one_line(suggest)
    if suggest:
        line += f" | suggest: {suggest}"
    return line


def worst(findings):
    return max((SEV[f["severity"]] for f in findings), default=-1)


def exit_code(findings):
    w = worst(findings)
    return 20 if w >= 2 else 10 if w == 1 else 0


# ---------------------------------------------------------------- dedup

def _retired(f, now):
    """True once a finding's (or an active key's) retire_at, a goal's deadline, has passed."""
    r = f.get("retire_at")
    return isinstance(r, (int, float)) and not isinstance(r, bool) and r <= now


class Deduper:
    """Per-key state machine: NEW, UP, STILL reminders, CLEAR after 2 absent ticks, flap guard. State is JSON-able.

    A finding past its retire_at (one carried from an earlier probe run past a goal's deadline) is dropped before
    anything else: it is never presented or reminded, and its key retires without a CLEAR."""

    def __init__(self, state=None, remind_warn_s=3600, remind_crit_s=900):
        st = state if isinstance(state, dict) else {}
        self.active = st.get("active") if isinstance(st.get("active"), dict) else {}
        self.cleared = st.get("cleared") if isinstance(st.get("cleared"), dict) else {}
        self.remind = {1: remind_warn_s, 2: remind_crit_s}

    def to_state(self):
        return {"active": self.active, "cleared": self.cleared}

    def process(self, findings, now):
        """-> list of events {state, finding, peak} to write, in key order."""
        events = []
        seen = {}
        for f in findings:
            if _retired(f, now):  # the daemon carries findings between probe runs: after its deadline a goal's
                continue          # finding must not come back as a STILL reminder (or a NEW, or a CLEAR)
            prev = seen.get(f["key"])
            if prev is None or SEV[f["severity"]] > SEV[prev["severity"]]:
                seen[f["key"]] = f
        for key in sorted(seen):
            f = seen[key]
            sev = SEV[f["severity"]]
            a = self.active.get(key)
            if a is None:
                c = self.cleared.pop(key, None)
                state = "STILL" if c and now - c["at"] < FLAP_WINDOW_S else "NEW"
                self.active[key] = {"sev": sev, "first": now if state == "NEW" else c["first"],
                                    "last_emit": now, "absent": 0, "peak": max(sev, c["peak"] if c else sev),
                                    "count": 1 if state == "NEW" else c.get("count", 1) + 1}
                events.append({"state": state, "finding": f, "peak": self.active[key]["peak"]})
                continue
            a["absent"] = 0
            if sev > a["sev"]:
                a.update(sev=sev, last_emit=now, peak=max(a["peak"], sev), count=a.get("count", 1) + 1)
                events.append({"state": "UP", "finding": f, "peak": a["peak"]})
            elif sev < a["sev"]:
                a["sev"] = sev  # a drop writes nothing until the next reminder
            elif sev >= 1 and now - a["last_emit"] >= self.remind[sev]:
                a["last_emit"] = now
                a["count"] = a.get("count", 1) + 1
                events.append({"state": "STILL", "finding": f, "peak": a["peak"]})
        for key in [k for k in self.active if k not in seen]:
            a = self.active[key]
            a["absent"] += 1
            if a["absent"] >= CLEAR_AFTER_TICKS:
                del self.active[key]
                self.cleared[key] = {"at": now, "first": a["first"], "peak": a["peak"], "count": a.get("count", 1)}
                if a["peak"] >= 1 and not _retired(a, now):
                    sentence = f"Back under the line: {a.get('sentence') or key}"
                    events.append({"state": "CLEAR", "peak": a["peak"],
                                   "finding": {"key": key, "severity": SEV_NAME[a["sev"]].lower(),
                                               "sentence": clean_sentence(sentence), "facts": {}, "suggest": ""}})
        for key in [k for k, c in self.cleared.items() if now - c["at"] > FLAP_WINDOW_S]:
            del self.cleared[key]
        for key, f in seen.items():
            self.active[key].update(sentence=f["sentence"], suggest=f["suggest"], severity=f["severity"])
            if f.get("retire_at") is not None:  # past this time the key retires quietly (a goal's deadline)
                self.active[key]["retire_at"] = f["retire_at"]
        return events

    def end_event(self, sentence):
        return {"state": "END", "peak": 0, "finding": finding("daemon.end", "info", sentence)}


# ---------------------------------------------------------------- sinks

def _rotate(path):
    try:
        if path.stat().st_size < ROTATE_BYTES:
            return
    except OSError:
        return
    for i in range(ROTATE_KEEP - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        if src.exists():
            os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
    os.replace(path, path.with_name(f"{path.name}.1"))
    extra = path.with_name(f"{path.name}.{ROTATE_KEEP}")
    if extra.exists():
        extra.unlink()


def _parse_states(text):
    """'NEW, UP, STILL-crit, CLEAR-crit' -> {state: min peak/sev or None}."""
    out = {}
    for tok in [t.strip() for t in (text or "").split(",") if t.strip()]:
        st, sep, lvl = tok.partition("-")
        st_u = st.strip().upper()
        if st_u not in VALID_STATES:
            raise ConfigError(f"config: [sink.push] states: unknown state {st.strip()!r} (use NEW, UP, STILL, CLEAR, END)")
        if sep:
            lvl_l = lvl.strip().lower()
            if lvl_l not in SEV:
                raise ConfigError(f"config: [sink.push] states: unknown severity {lvl.strip()!r} in {tok!r} (use info, warn, crit)")
            out[st_u] = SEV[lvl_l]
        else:
            out[st_u] = None
    return out


def parse_quiet_hours(spec):
    """'off' | 'HH:MM-HH:MM [crit-only|mute]' (bare range defaults to crit-only) -> (start_min, end_min, mode) or None."""
    s = (spec or "").strip()
    if not s or s.lower() == "off":
        return None
    m = _QUIET_RX.match(s)
    if not m:
        raise ConfigError(f"config: [sink.push] quiet_hours: invalid {spec!r}; use 'off' or 'HH:MM-HH:MM [crit-only|mute]'")
    h1, m1, h2, m2 = int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))
    if not (0 <= h1 <= 23 and 0 <= m1 <= 59 and 0 <= h2 <= 23 and 0 <= m2 <= 59):
        raise ConfigError(f"config: [sink.push] quiet_hours: invalid time in {spec!r} (hours 0-23, minutes 0-59)")
    mode = (m.group(5) or "crit-only").lower()
    return (h1 * 60 + m1, h2 * 60 + m2, mode)


def _in_quiet(spec, now):
    """True when now is inside the parsed (a, b, mode) window or valid quiet_hours string."""
    parsed = spec if isinstance(spec, tuple) else parse_quiet_hours(spec)
    if not parsed:
        return False
    a, b, _ = parsed
    lt = time.localtime(now)
    cur = lt.tm_hour * 60 + lt.tm_min
    return (a <= cur < b) if a < b else (cur >= a or cur < b)


def split_cmd(cmd):
    from .util import split_cmd as _split_cmd
    try:
        return _split_cmd(cmd)
    except ValueError as e:
        raise ConfigError(f"config: [sink.push] cmd: invalid shell quoting: {e}")


def validate_push_section(cfg):
    """Validate [sink.push] with watch.ini file+line citations. Raises ConfigError on bad values."""
    if not cfg.cp.has_section("sink.push"):
        return
    sec = cfg.cp["sink.push"]
    raw_type = (sec.get("type") or "").strip()
    if raw_type and raw_type.lower() != "command":
        cfg._bad("sink.push", "type", f"must be 'command', got {raw_type!r}")
    raw_cmd = (sec.get("cmd") or "").strip()
    if raw_cmd:
        from .util import split_cmd as _split_cmd
        try:
            _split_cmd(raw_cmd)
        except ValueError as e:
            cfg._bad("sink.push", "cmd", f"has invalid shell quoting: {e}")
    raw_min = (sec.get("min") or "").strip()
    if raw_min and raw_min.lower() not in SEV:
        cfg._bad("sink.push", "min", f"must be info, warn, or crit, got {raw_min!r}")
    raw_states = (sec.get("states") or "").strip()
    if raw_states:
        try:
            _parse_states(raw_states)
        except ConfigError as e:
            detail = str(e).split("states: ", 1)[-1]
            cfg._bad("sink.push", "states", detail)
    raw_mph = (sec.get("max_per_hour") or "").strip()
    if raw_mph:
        try:
            mph = int(raw_mph)
        except ValueError:
            cfg._bad("sink.push", "max_per_hour", f"must be a positive integer, got {raw_mph!r}")
        if mph <= 0:
            cfg._bad("sink.push", "max_per_hour", f"must be > 0, got {mph}")
    raw_qh = (sec.get("quiet_hours") or "").strip()
    if raw_qh:
        try:
            parse_quiet_hours(raw_qh)
        except ConfigError as e:
            detail = str(e).split("quiet_hours: ", 1)[-1]
            cfg._bad("sink.push", "quiet_hours", detail)


class PushSink:
    """A command hook: the sentence on stdin, severity/key/state in env, no shell, 10 s timeout, rate limited."""

    def __init__(self, cmd, min_sev="warn", states="NEW, UP, STILL-crit, CLEAR-crit", max_per_hour=6,
                 quiet_hours="", runner=None, state=None):
        self.argv = split_cmd(cmd) if isinstance(cmd, str) else list(cmd)
        min_key = str(min_sev).strip().lower()
        if min_key not in SEV:
            raise ConfigError(f"config: [sink.push] min: must be info, warn, or crit, got {min_sev!r}")
        self.min = SEV[min_key]
        self.states = _parse_states(states)
        try:
            mph = int(str(max_per_hour).strip())
        except (ValueError, TypeError):
            raise ConfigError(f"config: [sink.push] max_per_hour: must be a positive integer, got {max_per_hour!r}")
        if mph <= 0:
            raise ConfigError(f"config: [sink.push] max_per_hour: must be > 0, got {mph}")
        self.max_per_hour = mph
        self.quiet = quiet_hours
        self._quiet_parsed = parse_quiet_hours(quiet_hours)
        self.runner = runner or subprocess.run
        st = state if isinstance(state, dict) else {}
        sent = st.get("sent")
        self.sent = [float(x) for x in sent if isinstance(x, (int, float))] if isinstance(sent, list) else []
        self.folded = int(st.get("folded", 0)) if isinstance(st.get("folded", 0), int) else 0
        self.errors = collections.deque(maxlen=50)

    def to_state(self):
        return {"sent": self.sent, "folded": self.folded}

    def wants(self, ev, now):
        f = ev["finding"]
        sev = SEV[f["severity"]]
        state = ev["state"]
        if state not in self.states:
            return False
        need = self.states[state]
        if state == "CLEAR":
            peak = ev.get("peak", 0)
            if need is not None and peak < need:
                return False
            if peak < self.min:
                return False
            if self._quiet_parsed and _in_quiet(self._quiet_parsed, now):
                mode = self._quiet_parsed[2]
                if mode == "mute" or (mode == "crit-only" and peak < 2):
                    return False
            return True
        if need is not None and sev < need:
            return False
        if sev < self.min:
            return False
        if self._quiet_parsed and _in_quiet(self._quiet_parsed, now):
            mode = self._quiet_parsed[2]
            if mode == "mute" or (mode == "crit-only" and sev < 2):
                return False
        return True

    def _slot(self, now):
        self.sent = [t for t in self.sent if now - t < 3600]
        return len(self.sent) < self.max_per_hour

    def _send(self, text, severity, key, state, now):
        env = dict(os.environ, RUNWATCH_SEVERITY=severity.upper(), RUNWATCH_KEY=key, RUNWATCH_STATE=state)
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if os.name == "nt" else {}
        try:
            r = self.runner(self.argv, input=text + "\n", env=env, shell=False, timeout=10,
                            capture_output=True, text=True, **kw)
            if getattr(r, "returncode", 0) != 0:
                err_text = (getattr(r, "stderr", None) or "").strip()
                first = err_text.splitlines()[0].strip() if err_text else ""
                if len(first) > 120:
                    first = first[:119].rstrip() + "…"
                msg = f"push hook exited {r.returncode}" + (f": {first}" if first else "")
                self.errors.append(msg)
        except (OSError, subprocess.SubprocessError) as e:
            self.errors.append(f"push hook failed: {type(e).__name__}: {e}")
        self.sent.append(now)

    def deliver(self, ev, now):
        if not self.wants(ev, now):
            return False
        f = ev["finding"]
        if not self._slot(now):
            self.folded += 1
            return False
        self._send(f["sentence"], f["severity"], f["key"], ev["state"], now)
        return True

    def flush(self, now):
        """Send the folded-alerts line at the next allowed slot."""
        if self.folded and self._slot(now):
            n, self.folded = self.folded, 0
            self._send(f"{n} more alert{'s' if n != 1 else ''}; run `runwatch status`", "info", "push.folded", "STILL", now)


class NotifySink:
    """macOS notification; the sentence goes in as an argument, never into the script text."""

    SCRIPT = ["-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "run-watcher"', "-e", "end run"]

    def __init__(self, min_sev="warn", runner=None):
        self.min = SEV[min_sev]
        self.runner = runner or subprocess.run

    def deliver(self, ev, now):
        f = ev["finding"]
        if sys.platform != "darwin" or SEV[f["severity"]] < self.min or ev["state"] not in ("NEW", "UP", "STILL"):
            return False
        try:
            self.runner(["osascript"] + self.SCRIPT + [f["sentence"]], shell=False, timeout=10,
                        capture_output=True, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return False
        return True


class Sinks:
    def __init__(self, state_path, stdout=True, push=None, notify=None, out=None):
        self.dir = Path(state_path)
        self.stdout = stdout
        self.push = push
        self.notify = notify
        self.out = out or sys.stdout

    def write(self, events, now):
        if not events:
            return []
        self.dir.mkdir(parents=True, exist_ok=True)
        log, jl = self.dir / "alerts.log", self.dir / "alerts.jsonl"
        _rotate(log)
        _rotate(jl)
        lines = []
        with open(log, "a", encoding="utf-8") as lf, open(jl, "a", encoding="utf-8") as jf:
            for ev in events:
                f = ev["finding"]
                line = format_line(now, f["severity"], ev["state"], f["key"], f["sentence"], f["suggest"])
                lines.append(line)
                lf.write(line + "\n")
                jf.write(json.dumps({"at": iso_utc(now), "ts": round(now, 1), "state": ev["state"], **f}, default=str) + "\n")
                if self.stdout:
                    print(line, file=self.out, flush=True)
                if self.push:
                    self.push.deliver(ev, now)
                if self.notify:
                    self.notify.deliver(ev, now)
        return lines


def sinks_from_config(cfg, state_path, stdout=None, runner=None, push_state=None):
    push = None
    validate_push_section(cfg)
    sec = cfg.sections("sink.").get("push")
    if sec and (sec.get("cmd") or "").strip():
        push = PushSink(sec["cmd"], min_sev=sec.get("min") or "warn",
                        states=sec.get("states") or "NEW, UP, STILL-crit, CLEAR-crit",
                        max_per_hour=sec.get("max_per_hour") or 6, quiet_hours=sec.get("quiet_hours", ""),
                        runner=runner, state=push_state)
    notify = NotifySink(runner=runner) if cfg.flag("alerts", "notify") else None
    return Sinks(state_path, stdout=cfg.flag("alerts", "stdout", True) if stdout is None else stdout,
                 push=push, notify=notify)


def read_alerts(state_path, since_ts=0, min_sev="info"):
    """Alert records from alerts.jsonl (and its rotations), oldest first."""
    rows = []
    p = Path(state_path) / "alerts.jsonl"
    files = [p.with_name(f"{p.name}.{i}") for i in range(ROTATE_KEEP, 0, -1)] + [p]
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
        except OSError:
            continue
        for ln in text.splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("ts", 0) >= since_ts and SEV.get(r.get("severity"), 0) >= SEV[min_sev]:
                rows.append(r)
    return rows


def record_line(r):
    return format_line(r.get("ts", 0), r["severity"], r["state"], r["key"], r["sentence"], r.get("suggest", ""))

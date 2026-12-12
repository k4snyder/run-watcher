"""Small shared helpers: atomic writes, durations, local times, reset-text parsing."""
import datetime as dt
import json
import os
import re
import shlex
import tempfile
import time
from pathlib import Path


def atomic_write(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, p)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def fmt_duration(seconds):
    """'4 min', '2 h 40 m', '3 d 2 h'."""
    if seconds is None:
        return "?"
    seconds = abs(seconds)
    mins = int(round(seconds / 60.0))
    if mins < 60:
        return f"{max(mins, 0)} min"
    h, m = divmod(mins, 60)
    if h < 48:
        return f"{h} h {m} m" if m else f"{h} h"
    d, h = divmod(h, 24)
    return f"{d} d {h} h" if h else f"{d} d"


def local_hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def local_day_hm(ts, now=None):
    now = time.time() if now is None else now
    if abs(ts - now) < 20 * 3600:
        return local_hm(ts)
    return time.strftime("%a %H:%M", time.localtime(ts))


def iso_utc(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.astimezone()
    ts = t.timestamp()
    return ts if ts > 86400 else None


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_DUR_RX = re.compile(r"(\d+)\s*(d|h|m)\b")


def parse_reset(val, now):
    """A reset as epoch seconds from: epoch number, ISO text, 'resets in 5h 9m', 'resets Dec 13 at 10pm'. None if unknown."""
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val) if val > 86400 else None
    s = str(val).strip()
    ts = parse_iso(s)
    if ts is not None:
        return ts
    low = s.lower()
    if low in ("resetting",):
        return now
    if " in " in f" {low}":
        secs = 0
        for n, unit in _DUR_RX.findall(low.split(" in ", 1)[1] if " in " in low else low):
            secs += int(n) * {"d": 86400, "h": 3600, "m": 60}[unit]
        return now + secs if secs else None
    m = re.search(r"([a-z]{3})[a-z]*\s+(\d{1,2})(?:,)?(?:\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", low)
    if m and m.group(1) in _MONTHS:
        hour = int(m.group(3)) % 12 if m.group(5) else int(m.group(3))
        if m.group(5) == "pm":
            hour += 12
        tz = dt.timezone.utc if "utc" in low else None
        base = dt.datetime.fromtimestamp(now, tz)
        cand = base.replace(month=_MONTHS[m.group(1)], day=int(m.group(2)), hour=hour,
                            minute=int(m.group(4) or 0), second=0, microsecond=0)
        if cand.timestamp() < now - 86400 * 180:
            cand = cand.replace(year=cand.year + 1)
        return cand.timestamp()
    return None


def parse_minutes(s):
    """'90m', '2h', '45' (minutes), '1h30m' -> minutes (float)."""
    s = str(s).strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    total, found = 0.0, False
    for n, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(d|h|m|s)", s):
        found = True
        total += float(n) * {"d": 1440, "h": 60, "m": 1, "s": 1 / 60}[unit]
    if not found:
        raise ValueError(f"not a duration: {s!r}")
    return total


def split_cmd(cmd, posix=None):
    """Split a command string into argv without a shell; strips matching outer quotes on Windows."""
    is_posix = (os.name != "nt") if posix is None else bool(posix)
    parts = shlex.split(cmd, posix=is_posix)
    if not is_posix:
        cleaned = []
        for tok in parts:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                tok = tok[1:-1]
            cleaned.append(tok)
        return cleaned
    return parts

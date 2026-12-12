"""Command probes, the plug-in point: any executable printing findings as JSON lines.

  [probe.my-lanes]
  type  = command
  cmd   = /path/to/lane-status --findings-json
  every = 120

Each line: {"key", "severity": "info|warn|crit", "sentence", "suggest"} or {"key", "clear": true}.
No shell, 20 s timeout, output capped at 64 KB, keys prefixed ext.<probe>.
"""
import json
import os
import subprocess
import threading

from ..alerts import MAX_SENTENCE, SEV, finding
from ..util import split_cmd

TIMEOUT = 20
CAP = 64 * 1024
STDERR_CAP = 4096
STDERR_LINE_MAX = 120
FAIL_WARN_AFTER = 3


class CommandError(RuntimeError):
    """Non-zero exit from a command probe, carrying the truncated first line of stderr."""

    def __init__(self, msg, returncode=None, stderr=""):
        super().__init__(msg)
        self.returncode = returncode
        self.stderr = stderr


def _first_line(text, limit=STDERR_LINE_MAX):
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if line:
            return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"
    return ""


def _short_cmd(argv, limit=48):
    if not argv:
        return ""
    s = argv[0]
    if len(s) <= limit:
        return s
    base = os.path.basename(s)
    if len(base) + 2 <= limit:
        return "…/" + base
    return "…" + base[-(limit - 1):]


def _fail_sentence(name, reason, n=1):
    suffix = f"; {n} times in a row." if n > 1 else "; it will retry."
    prefix = f"The {name} probe failed ("
    tail = f"){suffix}"
    budget = MAX_SENTENCE - len(prefix) - len(tail)
    if budget < 12:
        return f"The {name} probe failed{suffix}"
    if len(reason) > budget:
        reason = reason[: budget - 1].rstrip() + "…"
    return f"{prefix}{reason}{tail}"


def run_command(argv, timeout=TIMEOUT, cap=CAP):
    """-> stdout text (at most cap bytes). Raises on timeout, oversize or a non-zero exit."""
    kw = {"creationflags": 0x08000000} if os.name == "nt" else {}
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, **kw)
    killed = {"timeout": False}
    err_buf = bytearray()

    def _drain_stderr():
        try:
            while True:
                chunk = p.stderr.read(1024)
                if not chunk:
                    break
                if len(err_buf) < STDERR_CAP:
                    err_buf.extend(chunk[: STDERR_CAP - len(err_buf)])
        except (OSError, ValueError):
            pass

    def _kill():
        killed["timeout"] = True
        try:
            p.kill()
        except OSError:
            pass

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()
    timer = threading.Timer(timeout, _kill)
    timer.start()
    try:
        data = p.stdout.read(cap + 1)
        if len(data) > cap:
            p.kill()
            p.wait()
            raise ValueError(f"output over {cap // 1024} KB")
        p.wait()
    finally:
        timer.cancel()
        if p.poll() is None:
            p.kill()
            p.wait()
        err_thread.join(timeout=1.0)
        for s in (p.stdout, p.stderr):
            try:
                if s:
                    s.close()
            except OSError:
                pass
    if killed["timeout"]:
        raise TimeoutError(f"no answer in {timeout} s")
    if p.returncode != 0:
        stderr_line = _first_line(err_buf.decode("utf-8", "replace"))
        msg = f"exited {p.returncode}: {stderr_line}" if stderr_line else f"exited {p.returncode}"
        raise CommandError(msg, returncode=p.returncode, stderr=stderr_line)
    return data.decode("utf-8", "replace")


def parse_findings(name, text):
    out, bad = [], 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            key = str(d["key"])
        except (ValueError, KeyError, TypeError):
            bad += 1
            continue
        if d.get("clear"):
            continue
        sev = str(d.get("severity", "info")).lower()
        if sev not in SEV:
            bad += 1
            continue
        out.append(finding(f"ext.{name}.{key}", sev, d.get("sentence") or key, suggest=d.get("suggest") or "",
                           facts={"rule": f"reported by the command probe {name}", "inputs": d.get("facts") or {}}))
    if bad:
        out.append(finding(f"probe.failed:{name}", "info", f"The {name} probe printed {bad} line(s) that are not findings JSON."))
    return out


def make_probe(name, sec):
    argv = split_cmd(sec.get("cmd", ""))
    try:
        every = float(sec.get("every", 120))
    except ValueError:
        every = 120.0

    def read(ctx):
        st = ctx.get("state")
        counts = st.setdefault("cmd_fails", {}) if isinstance(st, dict) else {}
        try:
            if not argv:
                raise ValueError("no cmd")
            text = run_command(argv)
        except Exception as e:
            n = counts.get(name, 0) + 1
            counts[name] = n
            if isinstance(e, FileNotFoundError):
                reason = f"command not found: {_short_cmd(argv)}"
                stderr = ""
            elif isinstance(e, PermissionError):
                reason = f"not executable: {_short_cmd(argv)}"
                stderr = ""
            elif isinstance(e, CommandError):
                reason = str(e)
                stderr = e.stderr
            else:
                reason = f"{type(e).__name__}: {e}"
                stderr = ""
            return {"error": reason, "error_detail": f"{type(e).__name__}: {e}", "stderr": stderr,
                    "cmd": " ".join(argv), "failures": n}
        counts.pop(name, None)
        return {"text": text}

    def judge(r, ctx):
        if r.get("error"):
            n = r.get("failures", 1)
            sev = "warn" if n >= FAIL_WARN_AFTER else "info"
            inputs = {"cmd": r.get("cmd", "")}
            if r.get("stderr"):
                inputs["stderr"] = r["stderr"]
            facts = {"rule": f"command probe {name} failed", "inputs": inputs,
                     "error": r.get("error_detail") or r["error"], "failures": n}
            return [finding(f"probe.failed:{name}", sev, _fail_sentence(name, r["error"], n), facts=facts)]
        return parse_findings(name, r["text"])

    return {"name": name, "groups": {"ext"}, "cadence": every, "read": read, "judge": judge, "summary": None}


def PROBES(cfg):
    if cfg is None:
        return []
    return [make_probe(n, s) for n, s in cfg.sections("probe.").items() if (s.get("type") or "command") == "command"]

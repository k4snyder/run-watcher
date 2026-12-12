"""macOS host readers (no thresholds here): sysctl and pmset, each with a 5 s timeout and stdin closed."""
import re
import shutil
import subprocess

TIMEOUT = 5
BIN_FALLBACKS = {
    "sysctl": "/usr/sbin/sysctl",
    "pmset": "/usr/bin/pmset",
    "memory_pressure": "/usr/bin/memory_pressure",
}


def _resolve(ctx, name):
    which = ctx.get("which") or shutil.which
    return which(name) or BIN_FALLBACKS.get(name, name)


def _run(ctx, argv):
    cmd = [_resolve(ctx, argv[0])] + list(argv[1:])
    r = ctx["runner"](cmd, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}")
    return r.stdout


def parse_swapusage(text):
    """'total = 6144.00M  used = 4588.25M  free = 1555.75M  (encrypted)' -> GB."""
    vals = {}
    for k, n, unit in re.findall(r"(total|used|free)\s*=\s*([\d.]+)([KMGT])", text):
        vals[k] = float(n) * {"K": 1 / 1024 ** 2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}[unit]
    if "total" not in vals:
        raise ValueError("no swap totals in vm.swapusage")
    return {"total_gb": round(vals["total"], 2), "used_gb": round(vals.get("used", 0.0), 2)}


def parse_therm(text):
    """pmset -g therm: speed and scheduler limits (Intel), recorded thermal/performance warning levels (both)."""
    out = {"speed_limit": None, "scheduler_limit": None, "warnings": []}
    m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", text)
    if m:
        out["speed_limit"] = int(m.group(1))
    m = re.search(r"CPU_Scheduler_Limit\s*=\s*(\d+)", text)
    if m:
        out["scheduler_limit"] = int(m.group(1))
    for line in text.splitlines():
        low = line.strip().lower()
        if ("thermal warning level" in low or "performance warning level" in low) and "no " not in low[:12]:
            out["warnings"].append(line.strip())
    return out


def parse_batt(text):
    """pmset -g batt -> {"present", "percent", "on_ac", "state"}."""
    on_ac = "'AC Power'" in text
    m = re.search(r"(\d+)%;\s*([a-zA-Z ]+?);", text)
    if not m:
        return {"present": False, "on_ac": on_ac}
    return {"present": True, "percent": int(m.group(1)), "on_ac": on_ac, "state": m.group(2).strip()}


def parse_assertions(text):
    """Whether anything holds off idle system sleep (pmset -g assertions, system-wide section)."""
    m = re.search(r"PreventUserIdleSystemSleep\s+(\d+)", text)
    return bool(m and int(m.group(1)) > 0)


def read(ctx):
    out = {}
    out["memory"] = {"free_pct": float(_run(ctx, ["sysctl", "-n", "kern.memorystatus_level"]).strip()),
                     "source": "sysctl kern.memorystatus_level"}
    out["swap"] = parse_swapusage(_run(ctx, ["sysctl", "-n", "vm.swapusage"]))
    out["thermal"] = parse_therm(_run(ctx, ["pmset", "-g", "therm"]))
    out["battery"] = parse_batt(_run(ctx, ["pmset", "-g", "batt"]))
    if out["battery"].get("present") and not out["battery"].get("on_ac"):
        try:
            out["battery"]["sleep_held"] = parse_assertions(_run(ctx, ["pmset", "-g", "assertions"]))
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
    return out

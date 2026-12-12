"""Host health: one dispatcher over the OS readers, plus disk and load, and every host judge (pure).

Readers (host_macos, host_linux, host_windows) only read; thresholds live here. History for trends and sustained
checks (disk fall, swap rise, load for 10 min, CPU clock throttling) rides in the reading, so judges stay pure.
"""
import os
import shutil
import sys
from pathlib import Path

from .. import user_home
from ..alerts import finding
from ..util import fmt_duration

HIST_KEEP_S = 35 * 60
GB = 1024 ** 3


def os_reader(platform):
    if platform == "darwin":
        from . import host_macos
        return host_macos.read
    if platform.startswith("linux"):
        from . import host_linux
        return host_linux.read
    if platform in ("win32", "cygwin"):
        from . import host_windows
        return host_windows.read
    return None


def pid_alive(pid):
    """Whether a process exists, safely on every OS (never signals it)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        from .host_windows import pid_alive as win_alive
        return win_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def default_volumes(platform, runs=()):
    if platform == "darwin":
        vols = ["/System/Volumes/Data" if os.path.isdir("/System/Volumes/Data") else "/"]
    elif platform in ("win32", "cygwin"):
        vols = [Path(user_home()).anchor or "C:\\"]
    else:
        vols = ["/", str(user_home())]
    for r in runs:
        vols.extend(r.get("worktrees") or [])
    return vols


def _dedupe_volumes(paths):
    out, seen = [], set()
    for p in paths:
        if not os.path.exists(p):
            continue
        try:
            key = Path(p).anchor.upper() if os.name == "nt" else os.stat(p).st_dev
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def read_host(ctx, os_read=None, disk_usage=None, loadavg=None, cpu_count=None):
    cfg, now = ctx["cfg"], ctx["now"]
    vols_cfg = cfg.text("host", "volumes", "auto")
    vols = default_volumes(ctx["platform"], ctx.get("runs") or []) if vols_cfg in ("", "auto") else \
        [v.strip() for v in vols_cfg.split(",") if v.strip()]
    disk_usage = disk_usage or shutil.disk_usage
    out = {"platform": ctx["platform"], "disks": {}}
    for v in (_dedupe_volumes(vols) if disk_usage is shutil.disk_usage else vols):
        try:
            du = disk_usage(v)
        except OSError:
            continue
        out["disks"][v] = {"free_gb": round(du.free / GB, 1), "total_gb": round(du.total / GB, 1),
                           "free_pct": round(100.0 * du.free / du.total, 1) if du.total else None}
    la = loadavg if loadavg is not None else (os.getloadavg if hasattr(os, "getloadavg") else None)
    if la:
        try:
            out["load"] = list(la())
        except OSError:
            pass
    out["cores"] = (cpu_count or os.cpu_count)() or 1
    reader = os_read or os_reader(ctx["platform"])
    if reader:
        out.update(reader(ctx))
    # history for trends, kept in the probe state between ticks
    st = ctx.get("state")
    hist = list((st or {}).get("host_hist") or [])
    snap = {"ts": now, "disks": {k: v["free_gb"] for k, v in out["disks"].items()},
            "swap_used": (out.get("swap") or {}).get("used_gb"),
            "load5": out["load"][1] if out.get("load") else None, "busy": out.get("cpu_busy_pct"),
            "freq": (out.get("thermal") or {}).get("freq_frac")}
    hist = [h for h in hist if now - h["ts"] <= HIST_KEEP_S] + [snap]
    if st is not None:
        st["host_hist"] = hist
    out["history"] = hist
    return out


def _sustained(hist, key, line, now, minutes):
    """True when every sample in the last `minutes` is over the line and the samples span at least that long."""
    span = [h for h in hist if now - h["ts"] <= minutes * 60 + 30 and h.get(key) is not None]
    if not span or now - span[0]["ts"] < minutes * 60 - 30:
        return False
    return all(h[key] > line for h in span)


def _t(cfg, sec, key, default=None):
    return [cfg.num(sec, key, default), cfg.source(sec, key)]


def _disk_low(free, pct, gb_line, pct_line):
    """A level fires only when free space is under both of its lines (Kenny, 2026-12-10). A line of 0 is not used;
    a level with both lines at 0 is off."""
    conds = ([free < gb_line] if gb_line > 0 else []) + ([pct < pct_line] if pct_line > 0 else [])
    return bool(conds) and all(conds)


def _disk_lines(gb_line, pct_line):
    parts = ([f"{gb_line:g} GB"] if gb_line > 0 else []) + ([f"{pct_line:g}%"] if pct_line > 0 else [])
    return "the " + " and ".join(parts) + (" lines" if len(parts) > 1 else " line")


def _disk_target_gb(gb_line, pct_line, total_gb):
    """Free GB under which a level fires: under the lower of its active lines."""
    lines = ([gb_line] if gb_line > 0 else []) + ([total_gb * pct_line / 100.0] if pct_line > 0 else [])
    return min(lines) if lines else None


def judge(r, ctx):
    cfg, now = ctx["cfg"], ctx["now"]
    out = []
    hist = r.get("history") or []
    # disk
    wg, cg = cfg.num("host", "disk_warn_gb", 25), cfg.num("host", "disk_crit_gb", 15)
    wp, cp = cfg.num("host", "disk_warn_pct", 10), cfg.num("host", "disk_crit_pct", 5)
    for vol, d in r.get("disks", {}).items():
        free, pct = d["free_gb"], d.get("free_pct") or 100
        th = {"disk_warn_gb": _t(cfg, "host", "disk_warn_gb"), "disk_crit_gb": _t(cfg, "host", "disk_crit_gb"),
              "disk_warn_pct": _t(cfg, "host", "disk_warn_pct"), "disk_crit_pct": _t(cfg, "host", "disk_crit_pct")}
        notes = ["macOS 'available' leaves out purgeable space (Time Machine local snapshots); check with "
                 "`tmutil listlocalsnapshots /`. run-watcher never deletes anything."] if r.get("platform") == "darwin" else []
        facts = {"rule": "free space under both the GB line and the percent line of a level (a line set to 0 is not used)",
                 "thresholds": th, "inputs": {"free": f"{free} GB ({pct}%) of {d['total_gb']} GB"}, "notes": notes}
        sev = "crit" if _disk_low(free, pct, cg, cp) else "warn" if _disk_low(free, pct, wg, wp) else None
        if sev:
            gb_line, pct_line = (cg, cp) if sev == "crit" else (wg, wp)
            out.append(finding(f"host.disk:{vol}", sev, f"Disk has {free:.{1 if free < 100 else 0}f} GB free ({pct:.0f}%) on {vol}, "
                               f"under {_disk_lines(gb_line, pct_line)}.", facts=facts))
        crit_gb = _disk_target_gb(cg, cp, d["total_gb"])  # free GB at which the CRIT level fires
        pts = [(h["ts"], h["disks"].get(vol)) for h in hist if now - h["ts"] <= 30 * 60 + 30 and h["disks"].get(vol) is not None]
        if sev != "crit" and crit_gb and len(pts) >= 2 and pts[-1][0] - pts[0][0] >= 10 * 60:
            fall_per_s = (pts[0][1] - pts[-1][1]) / (pts[-1][0] - pts[0][0])
            if fall_per_s > 0:
                eta = (free - crit_gb) / fall_per_s
                if 0 < eta <= 2 * 3600:
                    out.append(finding(f"host.disk_trend:{vol}", "warn",
                                       f"Disk on {vol} fell {pts[0][1] - pts[-1][1]:.1f} GB in {fmt_duration(pts[-1][0] - pts[0][0])}; "
                                       f"at that rate it is under {_disk_lines(cg, cp)} in {fmt_duration(eta)}.",
                                       facts={**facts, "rule": "the last 30 minutes' fall reaches the CRIT line within 2 h"}))
    # memory and swap
    mem = r.get("memory") or {}
    if mem.get("free_pct") is not None:
        mw, mc = cfg.num("host", "mem_free_warn", 20), cfg.num("host", "mem_free_crit", 15)
        sev = "crit" if mem["free_pct"] < mc else "warn" if mem["free_pct"] < mw else None
        if sev:
            out.append(finding("host.memory", sev, f"Memory is {mem['free_pct']:.0f}% free, under the {mc if sev == 'crit' else mw:g}% line.",
                               facts={"rule": "percent of memory free", "inputs": {"free": f"{mem['free_pct']}% ({mem.get('source')})"},
                                      "thresholds": {"mem_free_warn": _t(cfg, "host", "mem_free_warn"), "mem_free_crit": _t(cfg, "host", "mem_free_crit")}}))
    sw = r.get("swap") or {}
    if sw.get("total_gb"):
        line = cfg.num("host", "swap_warn", 80)
        used_gb, total_gb = sw["used_gb"], sw["total_gb"]
        used_pct = 100.0 * used_gb / total_gb
        if r.get("platform") == "darwin":
            # macOS dynamic_pager allocates swapfiles in 1 GB chunks on demand, so used/total is routinely >80%
            # on healthy Macs. Gate on absolute swap used or pair high percent with low free memory.
            used_floor = cfg.num("host", "swap_used_warn_gb", 6)
            mw = cfg.num("host", "mem_free_warn", 20)
            free_pct = mem.get("free_pct")
            if used_floor > 0 and used_gb >= used_floor:
                out.append(finding(
                    "host.swap", "warn",
                    f"Swap is {used_gb:.1f} GB used (of {total_gb:.1f} GB allocated), over the {used_floor:g} GB line.",
                    facts={"rule": "macOS swap used at or over swap_used_warn_gb (dynamic_pager grows swap in chunks)",
                           "inputs": {"swap": f"{used_gb:.2f} of {total_gb:.2f} GB ({used_pct:.0f}%)",
                                      "memory_free_pct": free_pct},
                           "thresholds": {"swap_used_warn_gb": _t(cfg, "host", "swap_used_warn_gb", 6)}}))
            elif line > 0 and used_pct > line and free_pct is not None and free_pct < mw:
                out.append(finding(
                    "host.swap", "warn",
                    f"Swap is {used_gb:.1f} of {total_gb:.1f} GB used ({used_pct:.0f}%) with memory at {free_pct:.0f}% free.",
                    facts={"rule": "macOS swap used over swap_warn percent while memory is under mem_free_warn",
                           "inputs": {"swap": f"{used_gb:.2f} of {total_gb:.2f} GB ({used_pct:.0f}%)",
                                      "memory_free_pct": free_pct},
                           "thresholds": {"swap_warn": _t(cfg, "host", "swap_warn", 80),
                                          "mem_free_warn": _t(cfg, "host", "mem_free_warn", 20)}}))
        elif line > 0 and used_pct > line:
            out.append(finding("host.swap", "warn", f"Swap is {used_gb:.1f} of {total_gb:.1f} GB used ({used_pct:.0f}%), over {line:g}%.",
                               facts={"rule": "swap used over swap_warn percent", "thresholds": {"swap_warn": _t(cfg, "host", "swap_warn", 80)}}))
    rise_line = cfg.num("host", "swap_rise_gb", 2)
    pts = [h for h in hist if now - h["ts"] <= 15 * 60 + 30 and h.get("swap_used") is not None]
    if len(pts) >= 2 and pts[-1]["swap_used"] - min(h["swap_used"] for h in pts) >= rise_line:
        rise = pts[-1]["swap_used"] - min(h["swap_used"] for h in pts)
        out.append(finding("host.swap_rise", "warn", f"Swap rose {rise:.1f} GB in the last 15 minutes; memory is being pushed to disk.",
                           facts={"rule": "swap rise over swap_rise_gb in 15 min", "thresholds": {"swap_rise_gb": _t(cfg, "host", "swap_rise_gb")}}))
    psi = r.get("psi") or {}
    if psi.get("full", 0) > 5:
        out.append(finding("host.memory_pressure", "crit", f"Memory pressure: tasks fully stalled {psi['full']:.0f}% of the last minute."))
    elif psi.get("some", 0) > 10:
        out.append(finding("host.memory_pressure", "warn", f"Memory pressure: tasks stalled {psi['some']:.0f}% of the last minute."))
    # thermal
    th = r.get("thermal") or {}
    if r.get("platform") == "darwin":
        sl = th.get("speed_limit")
        if sl is not None and sl < 70:
            out.append(finding("host.thermal", "crit", f"The CPU is held to {sl}% speed by heat.", facts={"inputs": {"pmset -g therm": th}}))
        elif (sl is not None and sl < 100) or th.get("warnings"):
            what = f"CPU speed limit {sl}%" if sl is not None and sl < 100 else th["warnings"][0]
            out.append(finding("host.thermal", "warn", f"The Mac reports a thermal limit: {what}.", facts={"inputs": {"pmset -g therm": th}}))
    elif th.get("max_temp_c") is not None:
        tw, tc = cfg.num("host", "temp_warn_c", 90), cfg.num("host", "temp_crit_c", 95)
        t = th["max_temp_c"]
        sev = "crit" if t >= tc else "warn" if t >= tw else None
        if sev:
            out.append(finding("host.thermal", sev, f"The hottest thermal zone is at {t:.0f} °C (line {tc if sev == 'crit' else tw:g} °C).",
                               facts={"thresholds": {"temp_warn_c": _t(cfg, "host", "temp_warn_c"), "temp_crit_c": _t(cfg, "host", "temp_crit_c")}}))
    cores = r.get("cores") or 1
    if th.get("freq_frac") is not None and r.get("load"):
        slow = [h for h in hist if now - h["ts"] <= 5 * 60 + 30 and h.get("freq") is not None]
        if slow and now - slow[0]["ts"] >= 5 * 60 - 30 and all(h["freq"] < 0.6 for h in slow) and r["load"][0] > cores:
            out.append(finding("host.throttle", "warn", f"CPUs have run under 60% of their top clock for 5 minutes under load; likely throttling."))
    # load (POSIX) or CPU busy (Windows)
    if r.get("load"):
        l1, l5, l15 = r["load"]
        warn_line = cfg.num("host", "load_warn") or cfg.num("host", "load_warn_per_core", 2) * cores
        crit_line = cfg.num("host", "load_crit") or cfg.num("host", "load_crit_per_core", 4) * cores
        facts = {"rule": "5-minute load over the line (WARN for 10 min, CRIT over the higher line)",
                 "inputs": {"load": f"{l1:.1f} {l5:.1f} {l15:.1f}", "cores": cores},
                 "thresholds": {"load_warn": [warn_line, cfg.source("host", "load_warn") if cfg.num("host", "load_warn") else cfg.source("host", "load_warn_per_core")],
                                "load_crit": [crit_line, cfg.source("host", "load_crit") if cfg.num("host", "load_crit") else cfg.source("host", "load_crit_per_core")]}}
        if l5 > crit_line:
            out.append(finding("host.load", "crit", f"Load is {l5:.0f} over 5 minutes on {cores} cores, over the {crit_line:g} line.", facts=facts))
        elif l5 > warn_line and (l15 > warn_line or _sustained(hist, "load5", warn_line, now, 10)):
            out.append(finding("host.load", "warn", f"Load is {l5:.0f} over 5 minutes on {cores} cores, over the {warn_line:g} line for 10 minutes.", facts=facts))
    elif r.get("cpu_busy_pct") is not None:
        bw, bc = cfg.num("host", "cpu_busy_warn", 90), cfg.num("host", "cpu_busy_crit", 98)
        if _sustained(hist, "busy", bc, now, 5):
            out.append(finding("host.cpu", "crit", f"CPU has been over {bc:g}% busy for 5 minutes."))
        elif _sustained(hist, "busy", bw, now, 10):
            out.append(finding("host.cpu", "warn", f"CPU has been over {bw:g}% busy for 10 minutes."))
    # battery
    b = r.get("battery") or {}
    if b.get("present") and b.get("on_ac") is False:
        crit = cfg.num("host", "battery_crit", 20)
        pct = b.get("percent")
        if pct is not None and pct < crit:
            out.append(finding("host.battery", "crit", f"On battery at {pct}%, under {crit:g}%; plug in or the run stops when the machine sleeps."))
        elif ctx.get("active"):
            out.append(finding("host.battery", "warn", f"On battery ({pct if pct is not None else '?'}%) during an active run; plug in."))
        if ctx.get("active") and b.get("sleep_held") is False:
            out.append(finding("host.sleep", "info", "Nothing holds off idle sleep while on battery; the machine may sleep mid-run.",
                               suggest="caffeinate -i (macOS) for the length of the run"))
    return out


def summary(r, ctx):
    bits = []
    for vol, d in r.get("disks", {}).items():
        bits.append(f"disk {d['free_gb']:.0f} GB free on {vol}")
    mem = r.get("memory") or {}
    if mem.get("free_pct") is not None:
        txt = f"memory {mem['free_pct']:.0f}% free"
        sw = r.get("swap") or {}
        if sw.get("total_gb"):
            txt += f", swap {sw['used_gb']:.1f} of {sw['total_gb']:.0f} GB"
        bits.append(txt)
    th = r.get("thermal") or {}
    if th.get("unsupported"):
        bits.append("thermal unsupported")
    elif th.get("max_temp_c") is not None:
        bits.append(f"hottest {th['max_temp_c']:.0f} °C")
    elif r.get("platform") == "darwin":
        bits.append("no thermal limit" if not th.get("warnings") and (th.get("speed_limit") in (None, 100)) else "thermal limit")
    if r.get("load"):
        bits.append(f"load {r['load'][1]:.1f} ({r.get('cores')} cores)")
    elif r.get("cpu_busy_pct") is not None:
        bits.append(f"cpu {r['cpu_busy_pct']:.0f}% busy")
    b = r.get("battery") or {}
    if b.get("present"):
        bits.append(("on AC" if b.get("on_ac") else "on battery") + (f" {b['percent']}%" if b.get("percent") is not None else ""))
    return [("host", " · ".join(bits))]


PROBES = [{
    "name": "host", "groups": {"host"}, "cadence": ("host", "host_active", "host_idle"),
    "read": read_host, "judge": judge, "summary": summary,
    "supported": lambda: os_reader(sys.platform) is not None,
}]

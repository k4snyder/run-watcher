"""Linux host readers (no thresholds here): /proc and /sys only, no subprocess."""
import glob
import os


def _slurp(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _read(root, rel):
    with open(os.path.join(root, rel.lstrip("/")), "r", encoding="utf-8") as f:
        return f.read()


def parse_meminfo(text):
    kv = {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts and parts[0].isdigit():
            kv[k.strip()] = int(parts[0])  # kB
    total = kv.get("MemTotal")
    avail = kv.get("MemAvailable", kv.get("MemFree"))
    if not total or avail is None:
        raise ValueError("no MemTotal/MemAvailable in /proc/meminfo")
    return ({"free_pct": round(100.0 * avail / total, 1), "source": "/proc/meminfo MemAvailable/MemTotal"},
            {"total_gb": round(kv.get("SwapTotal", 0) / 1024 ** 2, 2),
             "used_gb": round((kv.get("SwapTotal", 0) - kv.get("SwapFree", 0)) / 1024 ** 2, 2)})


def parse_psi(text):
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        for p in parts[1:]:
            k, _, v = p.partition("=")
            if k == "avg60":
                out[parts[0]] = float(v)
    return out


def read(ctx, root="/"):
    out = {}
    out["memory"], out["swap"] = parse_meminfo(_read(root, "/proc/meminfo"))
    try:
        out["psi"] = parse_psi(_read(root, "/proc/pressure/memory"))
    except OSError:
        pass
    temps = []
    for p in glob.glob(os.path.join(root, "sys/class/thermal/thermal_zone*/temp")):
        try:
            temps.append(int(_slurp(p).strip()) / 1000.0)
        except (OSError, ValueError):
            continue
    fracs = []
    for cur in glob.glob(os.path.join(root, "sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq")):
        try:
            c = int(_slurp(cur).strip())
            m = int(_slurp(os.path.join(os.path.dirname(cur), "cpuinfo_max_freq")).strip())
            if m > 0:
                fracs.append(c / m)
        except (OSError, ValueError):
            continue
    out["thermal"] = {"max_temp_c": max(temps) if temps else None,
                      "freq_frac": round(sum(fracs) / len(fracs), 3) if fracs else None}
    bat = {"present": False, "on_ac": None}
    for d in glob.glob(os.path.join(root, "sys/class/power_supply/*")):
        try:
            typ = _slurp(os.path.join(d, "type")).strip()
        except OSError:
            typ = ""
        if typ == "Battery" or os.path.exists(os.path.join(d, "capacity")):
            try:
                bat.update(present=True, percent=int(_slurp(os.path.join(d, "capacity")).strip()),
                           state=_slurp(os.path.join(d, "status")).strip().lower())
            except (OSError, ValueError):
                pass
        elif os.path.exists(os.path.join(d, "online")):
            try:
                online = _slurp(os.path.join(d, "online")).strip() == "1"
                bat["on_ac"] = bool(bat.get("on_ac")) or online
            except OSError:
                pass
    if bat["present"] and bat["on_ac"] is None:
        bat["on_ac"] = bat.get("state") != "discharging"
    out["battery"] = bat
    return out

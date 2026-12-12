"""The probe registry and one pass over it. A probe is read (touches the machine) + judge (pure) + summary (text).

Each probe module exposes PROBES: a list of dicts
  {"name", "groups": {...}, "cadence": (section, active_key, idle_key) or seconds, "active_only": bool,
   "supported": fn() -> bool, "read": fn(ctx) -> reading, "judge": fn(reading, ctx) -> [finding],
   "summary": fn(reading, ctx) -> [(group, text)]}
Reads fail soft: an exception becomes a probe.failed:<name> INFO finding (WARN after 3 in a row).
"""
import importlib
import time
import traceback

from ..alerts import finding

MODULES = ("usage", "ledger", "host", "run_health", "command")
FAIL_WARN_AFTER = 3


def all_probes(cfg=None):
    out = []
    for mod in MODULES:
        try:
            m = importlib.import_module(f"{__name__}.{mod}")
        except ModuleNotFoundError as e:
            if e.name != f"{__name__}.{mod}":
                raise
            continue
        probes = getattr(m, "PROBES", None)
        if callable(probes):
            probes = probes(cfg)
        out.extend(probes or [])
    return out


def cadence(p, cfg, active):
    c = p.get("cadence", 60)
    if isinstance(c, (int, float)):
        return float(c)
    sec, a, i = c
    return float(cfg.num(sec, a if active else i, 60))


def selected(probes, only):
    if not only:
        return probes
    want = set(only)
    return [p for p in probes if p["groups"] & want or p["name"] in want]


def run_probe(p, ctx, fails):
    """-> (reading or None, findings). Never raises."""
    name = p["name"]
    try:
        reading = p["read"](ctx)
        fails.pop(name, None)
    except Exception as e:  # fail soft: one probe never stops the others or the daemon
        n = fails.get(name, 0) + 1
        fails[name] = n
        sev = "warn" if n >= FAIL_WARN_AFTER else "info"
        return None, [finding(f"probe.failed:{name}", sev,
                              f"The {name} probe failed ({type(e).__name__}: {e}); "
                              + (f"{n} times in a row." if n > 1 else "it will retry."),
                              facts={"error": f"{type(e).__name__}: {e}", "failures": n,
                                     "trace": traceback.format_exc(limit=3)})]
    try:
        found = p["judge"](reading, ctx) or []
    except Exception as e:
        found = [finding(f"probe.failed:{name}", "info", f"The {name} judge failed ({type(e).__name__}: {e}).",
                         facts={"error": str(e), "trace": traceback.format_exc(limit=3)})]
    return reading, found


def collect(ctx, only=None, fails=None):
    """One pass over every supported probe. -> (readings {name: reading}, findings, summaries [(group, text)])."""
    fails = {} if fails is None else fails
    readings, findings, summaries = {}, [], []
    for p in selected(all_probes(ctx.get("cfg")), only):
        if not p.get("supported", lambda: True)():
            continue
        if p.get("active_only") and not ctx.get("active"):
            continue
        reading, found = run_probe(p, ctx, fails)
        readings[p["name"]] = reading
        if reading is not None:
            ctx.setdefault("readings", {})[p["name"]] = reading
        findings.extend(found)
        if reading is not None and p.get("summary"):
            try:
                summaries.extend(p["summary"](reading, ctx) or [])
            except Exception:
                pass
    return readings, findings, summaries


def support_table(cfg=None):
    return [(p["name"], bool(p.get("supported", lambda: True)())) for p in all_probes(cfg)]


def now():
    return time.time()

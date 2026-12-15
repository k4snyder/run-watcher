"""watch.ini: defaults, seeding, typed reads, validation, and where each value came from."""
import configparser
import difflib
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from . import ASSETS_DIR, config_dir, runplan_home, state_dir, user_home

EXAMPLE = ASSETS_DIR / "watch.example.ini"

_UNIT_NUM_RX = re.compile(r"^\s*-?\d+(?:\.\d+)?\s*(?:s|sec|secs|m|min|mins|h|hr|hrs|d|gb|mb|kb|c)\s*$", re.I)
_LINE_SPEC_RX = re.compile(r"^\d+(?:\.\d+)?\s*%?\s*(?:abs)?$", re.I)
_SECRET_KEY_RX = re.compile(r"token|secret|password|passwd|api_?key|^key$", re.I)
_SECRET_FLAG_RX = re.compile(r"^--(?:token|api[-_]?key|apikey|secret|password|passwd|auth)(?:=.*)?$", re.I)
_SECRET_PREFIX_RX = re.compile(
    r"^(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,}|AIza[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|tk_[A-Za-z0-9]{16,})$"
)
_URL_CREDS_RX = re.compile(r"https?://[^\s/@:]+:[^\s/@]+@", re.I)
_URL_SECRET_PARAM_RX = re.compile(r"[?&](?:token|api_?key|key|secret|password|auth)=\S+", re.I)
_BEARER_RX = re.compile(r"\bBearer\s+\S+", re.I)
_OPAQUE_TOKEN_RX = re.compile(r"^[A-Za-z0-9+/_=-]{32,}$")
_WIN_PATH_RX = re.compile(r"^[A-Za-z]:[/\\]")

# Schema for known sections: {section: {key: kind}}
# Kinds: "text", "bool", "line", "pos" (>0), "nonneg" (>=0), "pct" (0..100), "frac" (0..1)
_SCHEMA = {
    "watch": {
        "tick": "pos",
        "brake_dir": "text",
        "run_planner": "text",
    },
    "usage": {
        "probe_active": "pos",
        "probe_idle": "pos",
        "logs_active": "pos",
        "logs_idle": "pos",
        "claude_logs": "text",
        "codex_logs": "text",
        "rate_max": "pos",
        "pace_factor": "pos",
        "runout_margin": "nonneg",
        "stale_reading": "pos",
        "window5h_low": "pct",
        "reserve": "pct",
        "goal_short": "pct",
        "goal_early": "nonneg",
        "goal_grace": "nonneg",
    },
    "budget": {
        "no_new_work": "line",
        "stop": "line",
    },
    "spend": {
        "reload_share": "frac",
        "idle_min": "nonneg",
        "idle_ctx_k": "nonneg",
        "context_warn_k": "nonneg",
        "context_list_k": "nonneg",
    },
    "host": {
        "volumes": "text",
        "disk_warn_gb": "nonneg",
        "disk_crit_gb": "nonneg",
        "disk_warn_pct": "pct",
        "disk_crit_pct": "pct",
        "mem_free_warn": "pct",
        "mem_free_crit": "pct",
        "swap_warn": "pct",
        "swap_used_warn_gb": "nonneg",
        "swap_used_crit_gb": "nonneg",
        "swap_rise_gb": "nonneg",
        "load_warn_per_core": "nonneg",
        "load_crit_per_core": "nonneg",
        "load_warn": "nonneg",
        "load_crit": "nonneg",
        "cpu_busy_warn": "pct",
        "cpu_busy_crit": "pct",
        "temp_warn_c": "nonneg",
        "temp_crit_c": "nonneg",
        "battery_crit": "pct",
        "host_active": "pos",
        "host_idle": "pos",
    },
    "runs": {
        "lane_quiet_warn": "nonneg",
        "lane_quiet_crit": "nonneg",
        "no_commit_warn": "nonneg",
        "no_commit_crit": "nonneg",
        "stalled_min": "nonneg",
        "agent_quiet": "nonneg",
        "brake_ignored": "nonneg",
    },
    "alerts": {
        "remind_warn": "nonneg",
        "remind_crit": "nonneg",
        "stdout": "bool",
        "notify": "bool",
    },
}
_PUSH_KEYS = {"type", "cmd", "min", "states", "max_per_hour", "quiet_hours"}


def _is_path_token(tok):
    return tok.startswith(("/", "~/", "./", "../", "http://", "https://")) or bool(_WIN_PATH_RX.match(tok))


def _value_looks_secret(val):
    if not val:
        return False
    if _BEARER_RX.search(val) or _URL_CREDS_RX.search(val) or _URL_SECRET_PARAM_RX.search(val):
        return True
    parts = [p.strip("\"'") for p in re.split(r"\s+", val.strip()) if p.strip("\"'")]
    if not parts:
        return False
    exe_base = os.path.basename(parts[0]).lower()
    is_python = exe_base.startswith("python")
    for idx, tok in enumerate(parts):
        if _SECRET_FLAG_RX.match(tok):
            return True
        if tok == "-u":
            nxt = parts[idx + 1] if idx + 1 < len(parts) else ""
            if not (is_python and (not nxt or ":" not in nxt or _is_path_token(nxt) or nxt.startswith("-"))):
                return True
        elif tok.startswith("-u") and ":" in tok[2:]:
            return True
        candidates = [tok]
        if "=" in tok:
            rhs = tok.split("=", 1)[1].strip("\"'")
            if rhs:
                candidates.append(rhs)
        for cand in candidates:
            if _SECRET_PREFIX_RX.match(cand):
                return True
            if not _is_path_token(cand) and _OPAQUE_TOKEN_RX.match(cand):
                return True
    return False


class ConfigError(SystemExit):
    """Bad config: exit 2 with the file and line."""

    def __init__(self, msg):
        super().__init__(2)
        self.msg = msg

    def __str__(self):
        return self.msg


def _parser():
    return configparser.ConfigParser(inline_comment_prefixes=(";", "#"), interpolation=None)


DEFAULTS = _parser()
DEFAULTS.read(EXAMPLE, encoding="utf-8")


def ensure_config(path=None, quiet=False):
    default_path = config_dir() / "watch.ini"
    target = Path(path).expanduser() if path else default_path
    created = False
    if not target.exists():
        if target == default_path:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(EXAMPLE, target)
            created = True
            if not quiet:
                print(f"(made {target} from the example; edit it to change thresholds)", file=sys.stderr)
        else:
            raise ConfigError(f"config: file not found: {target}")
    return target, created


class Config:
    def __init__(self, path=None, text=None):
        self.path = None
        self.cp = _parser()
        self.lines = {}
        if text is not None:
            self._read_text(text, "<text>")
        elif path is not None:
            self.path = Path(path).expanduser()
            if self.path.exists():
                self._read_text(self.path.read_text(encoding="utf-8"), str(self.path))

    def _read_text(self, text, name):
        try:
            self.cp.read_string(text, source=name)
        except configparser.Error as e:
            line = getattr(e, "lineno", None)
            if isinstance(e, configparser.ParsingError) and getattr(e, "errors", None):
                first_line, first_text = e.errors[0]
                line = line or first_line
                detail = f"syntax error near {first_text.strip()!r}"
            elif isinstance(e, configparser.MissingSectionHeaderError):
                detail = "missing [section] header"
            elif isinstance(e, configparser.DuplicateSectionError):
                detail = f"duplicate section [{e.section}]"
            elif isinstance(e, configparser.DuplicateOptionError):
                detail = f"duplicate key {e.option!r} in [{e.section}]"
            else:
                raw_msg = e.message if hasattr(e, "message") else str(e)
                detail = raw_msg.splitlines()[0]
            loc = f"{name} line {line}" if line else str(name)
            raise ConfigError(f"config: {loc}: {detail}")
        sec = None
        for i, raw in enumerate(text.splitlines(), 1):
            s = raw.strip()
            m = re.match(r"\[([^\]]+)\]", s)
            if m:
                sec = m.group(1).strip()
                continue
            m = re.match(r"([A-Za-z0-9_.-]+)\s*[=:]", s)
            if sec and m:
                self.lines[(sec, m.group(1).lower())] = i

    # -- raw access
    def raw(self, section, key):
        for cp in (self.cp, DEFAULTS):
            if cp.has_option(section, key):
                v = cp.get(section, key).strip()
                if v != "" or cp is DEFAULTS:
                    return v
        return None

    def source(self, section, key):
        if (section, key) in self.lines and self.cp.get(section, key, fallback="").strip() != "":
            return f"{self.path or 'watch.ini'} line {self.lines[(section, key)]}"
        if (section, key) in self.lines:
            return f"{self.path or 'watch.ini'} line {self.lines[(section, key)]}"
        return "default"

    def _bad(self, section, key, why):
        raise ConfigError(f"config: {self.source(section, key)}: [{section}] {key} {why}")

    def num(self, section, key, default=None):
        v = self.raw(section, key)
        if v is None or v == "":
            return default
        try:
            return float(v.rstrip("%"))
        except ValueError:
            if _UNIT_NUM_RX.match(v):
                self._bad(section, key, f"must be a plain number (no unit suffix), got {v!r}")
            self._bad(section, key, f"must be a number, got {v!r}")

    def text(self, section, key, default=""):
        v = self.raw(section, key)
        return default if v is None else v

    def flag(self, section, key, default=False):
        v = self.raw(section, key)
        if v is None or v == "":
            return default
        low = v.lower()
        if low in ("1", "on", "yes", "true"):
            return True
        if low in ("0", "off", "no", "false"):
            return False
        self._bad(section, key, f"must be on/off (or true/false), got {v!r}")

    def path_value(self, section, key):
        v = self.text(section, key)
        if not v:
            return None
        if v.startswith("~"):
            return user_home() / v[2:] if v.startswith("~/") else Path(v).expanduser()
        return Path(v)

    def sections(self, prefix):
        return {s[len(prefix):]: dict(self.cp[s]) for s in self.cp.sections() if s.startswith(prefix)}

    # -- derived
    def brake_dir(self):
        v = self.text("watch", "brake_dir")
        if v and v != DEFAULTS.get("watch", "brake_dir"):
            return self.path_value("watch", "brake_dir")
        return state_dir() / "brake"

    def secret_like(self):
        """Keys or values in watch.ini that look like secrets (doctor warns)."""
        hits = []
        for sec in self.cp.sections():
            for k, v in self.cp[sec].items():
                if _SECRET_KEY_RX.search(k):
                    hits.append(f"[{sec}] {k}")
                elif _value_looks_secret(v):
                    hits.append(f"[{sec}] {k}")
        return hits

    def validate(self):
        """Validate types/ranges/sections; raises ConfigError on invalid values, returns list[str] warnings."""
        from .alerts import validate_push_section
        warnings = []
        known_sections = list(_SCHEMA)
        for sec in self.cp.sections():
            if sec in _SCHEMA:
                spec = _SCHEMA[sec]
                for k, raw_v in self.cp[sec].items():
                    if k not in spec:
                        hint = difflib.get_close_matches(k, list(spec), n=1, cutoff=0.6)
                        suffix = f" (did you mean {hint[0]!r}?)" if hint else ""
                        warnings.append(f"{self.source(sec, k)}: unknown key [{sec}] {k}{suffix}")
                        continue
                    v = (raw_v or "").strip()
                    if v == "":
                        continue
                    kind = spec[k]
                    if kind == "text":
                        continue
                    if kind == "bool":
                        self.flag(sec, k)
                        continue
                    if kind == "line":
                        if not _LINE_SPEC_RX.match(v):
                            self._bad(sec, k, f"must be a share like 90% or absolute percent like 85%abs, got {v!r}")
                        continue
                    val = self.num(sec, k)
                    if kind == "pos" and val <= 0:
                        self._bad(sec, k, f"must be > 0, got {val:g}")
                    elif kind == "nonneg" and val < 0:
                        self._bad(sec, k, f"must be >= 0, got {val:g}")
                    elif kind == "pct" and not (0.0 <= val <= 100.0):
                        self._bad(sec, k, f"must be between 0 and 100, got {val:g}")
                    elif kind == "frac" and not (0.0 <= val <= 1.0):
                        self._bad(sec, k, f"must be between 0 and 1, got {val:g}")
            elif sec == "sink.push":
                for k in self.cp[sec]:
                    if k not in _PUSH_KEYS:
                        hint = difflib.get_close_matches(k, sorted(_PUSH_KEYS), n=1, cutoff=0.6)
                        suffix = f" (did you mean {hint[0]!r}?)" if hint else ""
                        warnings.append(f"{self.source(sec, k)}: unknown key [{sec}] {k}{suffix}")
                validate_push_section(self)
            elif sec.startswith("probe."):
                raw_type = (self.cp[sec].get("type") or "").strip()
                if raw_type and raw_type.lower() != "command":
                    self._bad(sec, "type", f"must be 'command', got {raw_type!r}")
                raw_every = (self.cp[sec].get("every") or "").strip()
                if raw_every:
                    ev = self.num(sec, "every")
                    if ev <= 0:
                        self._bad(sec, "every", f"must be > 0, got {ev:g}")
                raw_cmd = (self.cp[sec].get("cmd") or "").strip()
                if raw_cmd:
                    try:
                        shlex.split(raw_cmd, posix=(os.name != "nt"))
                    except ValueError as e:
                        self._bad(sec, "cmd", f"has invalid shell quoting: {e}")
            elif sec.startswith("pool."):
                raw_res = (self.cp[sec].get("reserve") or "").strip()
                if raw_res:
                    rv = self.num(sec, "reserve")
                    if not (0.0 <= rv <= 100.0):
                        self._bad(sec, "reserve", f"must be between 0 and 100, got {rv:g}")
                raw_mc = (self.cp[sec].get("min_credits") or "").strip()
                if raw_mc:
                    mc = self.num(sec, "min_credits")
                    if mc < 0:
                        self._bad(sec, "min_credits", f"must be >= 0, got {mc:g}")
            elif sec in ("pools",) or sec.startswith(("sink.", "model.")):
                continue
            else:
                hint = difflib.get_close_matches(sec, known_sections, n=1, cutoff=0.6)
                suffix = f" (did you mean [{hint[0]}]?)" if hint else ""
                warnings.append(f"unknown section [{sec}]{suffix}")
        return warnings


def load_config(path=None, quiet=False):
    target, _ = ensure_config(path, quiet=quiet)
    cfg = Config(target)
    cfg.validate()
    return cfg


def load_pools(cfg):
    """Pools: run-planner's picks.ini [pool.*] when present (and run_planner != off), else watch.ini [pool.*]."""
    mode = cfg.text("watch", "run_planner", "auto")
    pools, src = {}, "default"
    picks = None
    if mode not in ("off", ""):
        picks = Path(mode).expanduser() if mode != "auto" else runplan_home() / "picks.ini"
    cp = _parser()
    if picks is not None and picks.exists():
        try:
            cp.read(picks, encoding="utf-8")
            src = str(picks)
        except configparser.Error:
            cp = _parser()
    raw = {s[5:]: dict(cp[s]) for s in cp.sections() if s.startswith("pool.")}
    if not raw:
        raw = cfg.sections("pool.")
        src = "watch.ini" if raw else "default"
    default_reserve = cfg.num("usage", "reserve", 15.0)
    for name, p in raw.items():
        try:
            reserve = float(p.get("reserve", default_reserve))
        except ValueError:
            reserve = default_reserve
        pools[name] = {
            "probe": (p.get("probe") or "manual").strip(),
            "type": (p.get("type") or "").strip().lower(),
            "windows": [w.strip() for w in (p.get("windows") or "").split(",") if w.strip()],
            "reserve": reserve,
            "min_credits": float(p["min_credits"]) if p.get("min_credits") not in (None, "") else None,
        }
    if not pools:
        for name, probe in (("claude", "claude"), ("codex", "codex"), ("gemini", "agy")):
            pools[name] = {"probe": probe, "type": "", "windows": [], "reserve": default_reserve, "min_credits": None}
    return pools, src


def picks_models():
    """{model: pool} from run-planner's picks.ini, for reading a plan.json. Empty when absent."""
    p = runplan_home() / "picks.ini"
    cp = _parser()
    try:
        cp.read(p, encoding="utf-8")
    except configparser.Error:
        return {}
    return {s[6:]: cp[s].get("pool", "") for s in cp.sections() if s.startswith("model.")}

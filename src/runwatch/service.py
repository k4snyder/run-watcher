"""The daemon as a per-user service: a launchd agent (macOS), a systemd user unit (Linux), or a Task Scheduler
logon task (Windows). User level only: never sudo, never a system daemon, never admin. Only on the owner's own
`runwatch service install`; `runwatch install` never sets it up.

Every platform call goes through an injectable runner so the tests never touch the real service manager.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from xml.sax.saxutils import escape

from . import ASSETS_DIR, bin_dir, data_dir, state_dir, user_home
from .util import atomic_write, iso_utc, read_json

LABEL = "io.github.run-watcher"
UNIT = "run-watcher.service"
TASK = "run-watcher"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MARKER = "service.json"
DAEMON_ARGS = ["daemon", "--foreground", "--no-stdout"]


class ServiceError(Exception):
    pass


def kind(platform=None):
    p = platform or sys.platform
    if p == "darwin":
        return "launchd"
    if p.startswith("win"):
        return "schtasks"
    return "systemd"


def entry_script():
    """The active bin/runwatch (honoring a --dev symlink in bin_dir()), else data_dir(), else beside this package."""
    link = bin_dir() / "runwatch"
    if link.is_symlink():
        try:
            target = link.resolve()
            if target.exists():
                return target
        except OSError:
            pass
    installed = data_dir() / "bin" / "runwatch"
    if installed.exists():
        return installed
    return Path(__file__).resolve().parent.parent.parent / "bin" / "runwatch"


def python_exe(platform=None):
    exe = sys.executable
    if kind(platform) == "schtasks":
        w = Path(exe).with_name("pythonw.exe")  # no console window at logon
        if w.exists():
            return str(w)
    return exe


def unit_path(platform=None):
    k = kind(platform)
    if k == "launchd":
        return user_home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    if k == "systemd":
        base = os.environ.get("XDG_CONFIG_HOME")
        root = Path(base).expanduser() if base and not os.environ.get("RUNWATCH_USER_HOME") else user_home() / ".config"
        return root / "systemd" / "user" / UNIT
    return state_dir() / "run-watcher-task.xml"


def _q(s):
    """Quote one argument for display (dry-run output)."""
    s = str(s)
    return f'"{s}"' if any(c in s for c in ' \t"') else s


def _win_cmdline(args):
    return subprocess.list2cmdline([str(a) for a in args])


def _sd_quote(s):
    """One systemd ExecStart/Environment word: backslash, quote and % escaped, no newlines."""
    s = str(s).replace("\n", " ").replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{s}"' if any(c in s for c in ' \t') else s


def windows_user(env=None, getname=None):
    """DOMAIN\\user for the task's UserId. Raises ServiceError rather than guess another account."""
    if getname is None and os.name == "nt":
        getname = _sam_name
    if getname:
        try:
            name = getname()
            if name:
                return name
        except OSError:
            pass
    env = os.environ if env is None else env
    user = env.get("USERNAME")
    if not user:
        try:
            import getpass
            user = getpass.getuser()
        except (ImportError, KeyError, OSError):
            user = ""
    if not user:
        raise ServiceError("cannot tell which Windows account to run as (USERNAME is unset)")
    dom = env.get("USERDOMAIN") or env.get("COMPUTERNAME") or ""
    return f"{dom}\\{user}" if dom else user


def _sam_name():
    import ctypes
    buf = ctypes.create_unicode_buffer(512)
    size = ctypes.c_ulong(512)
    if ctypes.WinDLL("secur32").GetUserNameExW(2, buf, ctypes.byref(size)):  # NameSamCompatible
        return buf.value
    return None


def _expand_tilde(entry, home=None):
    h = Path(home) if home is not None else user_home()
    if entry == "~":
        return str(h)
    if entry.startswith("~/"):
        return str(h / entry[2:])
    return entry


def normalize_path(raw_path, platform=None, home=None):
    """Expand ~ against user_home(), deduplicate preserving order, and ensure standard macOS dirs."""
    k = kind(platform)
    h = Path(home) if home is not None else user_home()
    sep = ";" if k == "schtasks" else ":"
    raw_entries = (raw_path or "").split(";") if k == "schtasks" else re.split(r":(?!\\)", raw_path or "")
    out = []
    seen = set()
    for raw in raw_entries:
        part = raw.strip()
        if not part:
            continue
        if k != "schtasks":
            part = _expand_tilde(part, home=h)
            part = part.rstrip("/") or "/"
        key = part.lower() if k == "schtasks" else part
        if key not in seen:
            seen.add(key)
            out.append(part)
    if k == "launchd":
        for extra in (str(h / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/sbin"):
            norm = extra.rstrip("/") or "/"
            if norm not in seen:
                seen.add(norm)
                out.append(norm)
    return sep.join(out)


def render(platform=None, python=None, script=None, path=None, user=None, home=None):
    """-> the unit file text for this platform."""
    k = kind(platform)
    python = python or python_exe(platform)
    script = str(script or entry_script())
    raw_path = path if path is not None else os.environ.get("PATH", "")
    path = normalize_path(raw_path, platform=platform, home=home)
    if k == "launchd":
        t = (ASSETS_DIR / "launchd.plist.in").read_text(encoding="utf-8")
        return t.format(label=LABEL, python=escape(python), script=escape(script), path=escape(path),
                        log=escape(str(state_dir() / "daemon.out")))
    if k == "systemd":
        t = (ASSETS_DIR / "systemd.service.in").read_text(encoding="utf-8")
        exec_start = " ".join(_sd_quote(x) for x in [python, script] + DAEMON_ARGS)
        return t.format(exec_start=exec_start, path=_sd_quote("PATH=" + path).strip('"'))
    t = (ASSETS_DIR / "schtasks.xml.in").read_text(encoding="utf-8")
    user = user or windows_user()
    return t.format(user=escape(user), python=escape(_win_cmdline([python])),
                    arguments=escape(_win_cmdline([script] + DAEMON_ARGS)))


def _uid():
    return os.getuid() if hasattr(os, "getuid") else 0


def commands(action, platform=None):
    """The service-manager commands for install or uninstall, in order."""
    k = kind(platform)
    p = str(unit_path(platform))
    if k == "launchd":
        dom = f"gui/{_uid()}"
        if action == "install":
            return [["launchctl", "bootout", f"{dom}/{LABEL}"], ["launchctl", "bootstrap", dom, p]]
        return [["launchctl", "bootout", f"{dom}/{LABEL}"]]
    if k == "systemd":
        if action == "install":  # restart, not --now: a re-install must pick up the new unit
            return [["systemctl", "--user", "daemon-reload"], ["systemctl", "--user", "enable", UNIT],
                    ["systemctl", "--user", "restart", UNIT]]
        return [["systemctl", "--user", "disable", "--now", UNIT], ["systemctl", "--user", "daemon-reload"]]
    if action == "install":
        return [["schtasks", "/Create", "/TN", TASK, "/XML", p, "/F"], ["schtasks", "/Run", "/TN", TASK]]
    return [["schtasks", "/End", "/TN", TASK], ["schtasks", "/Delete", "/TN", TASK, "/F"]]


def _ok_to_fail(c):
    """Failures that are fine: unloading or deleting what is not there."""
    return c[:2] in (["launchctl", "bootout"], ["schtasks", "/End"], ["schtasks", "/Delete"]) \
        or c[:3] == ["systemctl", "--user", "disable"]


def _run(runner, cmd):
    kw = {"capture_output": True, "text": True, "timeout": 30, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = runner(cmd, **kw)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 127, f"{type(e).__name__}: {e}"


def _write_unit(text, platform):
    p = unit_path(platform)
    p.parent.mkdir(parents=True, exist_ok=True)
    if kind(platform) == "schtasks":
        p.write_bytes(text.encode("utf-16"))  # schtasks /XML wants UTF-16 with a BOM
    else:
        atomic_write(p, text)
    return p


def _run_key(set_to=None, remove=False):
    """The HKCU Run fallback for when Task Scheduler refuses (some UAC policies). Windows only."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
        if remove:
            try:
                winreg.DeleteValue(k, TASK)
                return True
            except FileNotFoundError:
                return False
        winreg.SetValueEx(k, TASK, 0, winreg.REG_SZ, set_to)
        return True


def _wait_unlocked(sleep, seconds=5.0):
    """After an unload, wait until the old daemon has let go of its lock."""
    from .daemon import daemon_status
    for _ in range(int(seconds / 0.25)):
        if not daemon_status()["running"]:
            return True
        sleep(0.25)
    return False


def _linger_off(user=None):
    """Linux: without lingering, systemd stops user services at logout (an SSH session closing ends the watch)."""
    user = user or os.environ.get("USER") or ""
    d = Path("/var/lib/systemd/linger")
    return bool(user) and d.is_dir() and not (d / user).exists()


def install(platform=None, runner=None, dry=False, out=print, sleep=time.sleep, spawn=None):
    runner = runner or subprocess.run
    k = kind(platform)
    try:
        text = render(platform)
    except ServiceError as e:
        out(f"service: {e}")
        return 1
    path = unit_path(platform)
    cmds = commands("install", platform)
    if dry:
        out(f"would write {path}:")
        out(text)
        for c in cmds:
            out("would run: " + " ".join(_q(x) for x in c))
        return 0
    state_dir().mkdir(parents=True, exist_ok=True)  # launchd opens daemon.out here before the daemon runs
    _write_unit(text, platform)
    method = k
    for c in cmds:
        rc, msg = _run(runner, c)
        if c[:2] == ["launchctl", "bootout"]:
            _wait_unlocked(sleep)
            continue
        if rc != 0 and c[:2] == ["launchctl", "bootstrap"] and (rc == 5 or "5: Input/output error" in msg):
            sleep(1.0)  # bootout finishes asynchronously; one retry
            rc, msg = _run(runner, c)
        if rc != 0 and not _ok_to_fail(c):
            if k == "schtasks" and c[1] == "/Create":
                # Task Scheduler refused (UAC policy): fall back to the per-user Run key, start it now ourselves.
                try:
                    _run_key(set_to=_win_cmdline([python_exe(platform), entry_script()] + DAEMON_ARGS))
                except (OSError, ImportError) as e:
                    out(f"service: Task Scheduler refused ({msg}) and the Run key failed ({e})")
                    _rollback(platform, runner)
                    return 1
                from .daemon import spawn_detached
                (spawn or spawn_detached)(script=entry_script())
                method = "run-key"
                out(f"service: Task Scheduler refused ({msg}); added a per-user Run key instead and started the daemon")
                break
            out(f"service: `{' '.join(c)}` failed ({rc}): {msg}; nothing left installed")
            _rollback(platform, runner)
            return 1
    atomic_write(state_dir() / MARKER, json.dumps({"kind": method, "path": str(path), "installed": iso_utc(time.time())}))
    out(f"service: installed ({method}) at {path}; it starts at login and now")
    if k == "systemd" and _linger_off():
        out("service: note: lingering is off, so systemd stops the watcher when you log out; "
            "`loginctl enable-linger` keeps it running (your call)")
    return 0


def _rollback(platform, runner):
    for c in commands("uninstall", platform):
        _run(runner, c)
    try:
        unit_path(platform).unlink()
    except OSError:
        pass


def uninstall(platform=None, runner=None, dry=False, out=print):
    runner = runner or subprocess.run
    k = kind(platform)
    path = unit_path(platform)
    cmds = commands("uninstall", platform)
    if dry:
        for c in cmds:
            out("would run: " + " ".join(_q(x) for x in c))
        out(f"would remove {path}")
        return 0
    for c in cmds:
        rc, msg = _run(runner, c)
        if rc != 0 and not _ok_to_fail(c):
            out(f"service: `{' '.join(c)}` failed ({rc}): {msg}")
    if k == "schtasks":
        try:
            _run_key(remove=True)
        except (OSError, ImportError):
            pass
        _stop_daemon(runner)  # after /End and /Delete, so Task Scheduler cannot restart it
    for p in (path, state_dir() / MARKER):
        try:
            p.unlink()
        except OSError:
            pass
    out("service: removed; the daemon no longer starts at login")
    return 0


def _run_key_present():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, TASK)
        return True
    except (ImportError, OSError):
        return False


def _stop_daemon(runner):
    from .daemon import daemon_status
    st = daemon_status()
    if st["running"] and st.get("pid"):
        _run(runner, ["taskkill", "/PID", str(st["pid"]), "/F"])


def status(platform=None, runner=None, dry=False):
    """{"kind", "installed", "path", "loaded", "summary", "daemon"}. dry: files only, no service-manager calls."""
    from .daemon import daemon_status
    k = kind(platform)
    marker = read_json(state_dir() / MARKER, {}) or {}
    path = unit_path(platform)
    installed = bool(marker) and (marker.get("kind") == "run-key" or path.exists())
    loaded = None
    if installed and not dry:
        if marker.get("kind") == "run-key":
            loaded = _run_key_present()
        else:
            runner = runner or subprocess.run
            q = {"launchd": ["launchctl", "print", f"gui/{_uid()}/{LABEL}"],
                 "systemd": ["systemctl", "--user", "is-active", UNIT],
                 "schtasks": ["schtasks", "/Query", "/TN", TASK]}[k]
            rc, _ = _run(runner, q)
            loaded = rc == 0
    d = daemon_status()
    bits = [f"{marker.get('kind', k)} installed" if installed else "not installed"]
    if loaded is not None:
        bits.append("loaded" if loaded else "not loaded")
    bits.append(f"daemon running (pid {d['pid']})" if d["running"] else "daemon not running")
    if d.get("last_tick"):
        bits.append(f"last tick {d['last_tick']}")
    return {"kind": k, "installed": installed, "path": str(path), "loaded": loaded, "daemon": d,
            "summary": ", ".join(bits)}


def service_command(a, runner=None, platform=None):
    dry = getattr(a, "dry_run", False)
    if a.action == "install":
        return install(platform, runner=runner, dry=dry)
    if a.action == "uninstall":
        return uninstall(platform, runner=runner, dry=dry)
    st = status(platform, runner=runner, dry=dry)
    if getattr(a, "json", False):
        print(json.dumps(st, indent=2, default=str))
        return 0
    print(f"service: {st['summary']}")
    if st["daemon"].get("last_line"):
        print(f"last line: {st['daemon']['last_line']}")
    return 0

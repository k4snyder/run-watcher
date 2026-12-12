"""The long-running watcher: one per user, ticks every [watch] tick seconds, each probe on its own cadence.

One instance: an exclusive lock on state_dir()/daemon.lock (fcntl.flock on POSIX, msvcrt.locking on Windows)
plus a pidfile for status. The lock is the truth; the pidfile is only for display. The daemon never sets or
lifts the brake: it runs with RUNWATCH_DAEMON=1 and brake.py refuses under that.
"""
import json
import os
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

from . import state_dir
from .alerts import Deduper, _rotate, sinks_from_config
from .util import atomic_write, iso_utc, parse_minutes, read_json

LOCK_NAME = "daemon.lock"
PID_NAME = "daemon.pid"
STATE_NAME = "state.json"
DEFAULT_TICK = 30.0
MIN_TICK = 1.0
ENSURE_WAIT_S = 3.0


class Stop(BaseException):
    """Raised by the SIGTERM handler so a service stop takes the same clean path as Ctrl-C."""


# ---------------------------------------------------------------- the lock

class Lock:
    """A non-blocking exclusive lock held for the life of the process. acquire() -> bool."""

    def __init__(self, path):
        self.path = Path(path)
        self.fh = None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)  # msvcrt locks a byte range from the current position
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self.fh = fh
        return True

    def release(self):
        if self.fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        self.fh.close()
        self.fh = None


def _pid_alive(pid):
    from .probes.host import pid_alive
    return pid_alive(pid)


def daemon_status():
    """{"running", "pid", "started", "last_tick", "last_line"}. Never starts or signals anything."""
    sd = state_dir()
    info = _dict(read_json(sd / PID_NAME, {}))
    st = _dict(read_json(sd / STATE_NAME, {}))
    running = False
    if (sd / LOCK_NAME).exists():
        probe = Lock(sd / LOCK_NAME)
        if probe.acquire():
            probe.release()  # nobody holds it: not running
        else:
            running = True
    return {"running": running, "pid": info.get("pid") if running else None, "started": info.get("started"),
            "last_tick": st.get("last_tick"), "last_line": st.get("last_line")}


def _dict(v):
    return v if isinstance(v, dict) else {}


def _lock_held(sd):
    lock_path = sd / LOCK_NAME
    if not lock_path.exists():
        return False
    probe = Lock(lock_path)
    if probe.acquire():
        probe.release()
        return False
    return True


def stop_daemon(state_dir=None, wait_s=5.0, sleep=time.sleep):
    """Stop the running daemon via SIGTERM. -> {"stopped": bool, "pid": int|None, "message": str}."""
    sd = Path(state_dir) if state_dir is not None else globals()["state_dir"]()
    info = _dict(read_json(sd / PID_NAME, {}))
    raw_pid = info.get("pid")
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
    lock_exists = (sd / LOCK_NAME).exists()
    held = _lock_held(sd)
    if lock_exists and not held:
        if pid is not None and not _pid_alive(pid):
            try:
                (sd / PID_NAME).unlink()
            except OSError:
                pass
        return {"stopped": False, "pid": None, "message": "daemon is not running"}
    if not lock_exists and (pid is None or not _pid_alive(pid)):
        return {"stopped": False, "pid": None, "message": "daemon is not running"}
    if pid is None:
        return {"stopped": False, "pid": None, "message": "daemon lock is held, but daemon.pid has no valid pid"}
    if pid == os.getpid():
        return {"stopped": False, "pid": pid, "message": f"refusing to signal current process (pid {pid})"}
    sig = getattr(signal, "SIGTERM", signal.SIGINT)
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return {"stopped": True, "pid": pid, "message": f"stopped daemon (pid {pid})"}
    except OSError as e:
        return {"stopped": False, "pid": pid, "message": f"failed to stop daemon (pid {pid}): {e}"}
    def _gone():
        if lock_exists:
            return not _lock_held(sd)
        return not _pid_alive(pid)

    steps = max(1, int(wait_s / 0.1))
    for _ in range(steps):
        if _gone():
            return {"stopped": True, "pid": pid, "message": f"stopped daemon (pid {pid})"}
        sleep(0.1)
    if _gone():
        return {"stopped": True, "pid": pid, "message": f"stopped daemon (pid {pid})"}
    return {"stopped": False, "pid": pid, "message": f"sent SIGTERM to daemon (pid {pid}), still shutting down"}


# ---------------------------------------------------------------- the daemon

class Daemon:
    def __init__(self, cfg, out=None, runner=None, which=None, clock=time.time, sleep=time.sleep, stdout=None):
        self.cfg = cfg
        self.sd = state_dir()
        self.clock, self.sleep = clock, sleep
        self.runner, self.which = runner, which
        st = _dict(read_json(self.sd / STATE_NAME, {}))  # a corrupt state file starts fresh, never crash-loops
        self.probe_state = _dict(st.get("probe_state"))
        self.last_run = {}        # probe name -> when it last ran (in memory: a restart runs everything once)
        self.last_found = {}      # probe name -> its last findings, carried between runs
        self.readings = {}
        self.fails = {}
        self.mem = {}             # in-memory objects probes keep between ticks (the log ledger)
        self.dedup = Deduper(st.get("dedup"), remind_warn_s=cfg.num("alerts", "remind_warn", 60) * 60,
                             remind_crit_s=cfg.num("alerts", "remind_crit", 15) * 60)
        self.sinks = sinks_from_config(cfg, self.sd, stdout=stdout, runner=runner, push_state=_dict(st.get("push")))
        if out is not None:
            self.sinks.out = out
        self.last_line = st.get("last_line") if isinstance(st.get("last_line"), str) else None
        self.ticks = 0
        self.idle_since = None

    def _ctx(self, now):
        from .context import make_ctx
        ctx = make_ctx(self.cfg, now=now, runner=self.runner, which=self.which, state=self.probe_state)
        ctx["mem"] = self.mem
        ctx["readings"] = dict(self.readings)
        ctx["daemon"] = True
        return ctx

    def due(self, p, ctx, now):
        from .probes import cadence
        last = self.last_run.get(p["name"])
        return last is None or now - last >= cadence(p, self.cfg, ctx["active"]) - 0.5

    def tick(self, now=None):
        """One pass: run the probes that are due, judge everything, write alert lines. -> (ctx, events)."""
        from .probes import all_probes, run_probe
        now = self.clock() if now is None else now
        ctx = self._ctx(now)
        for p in all_probes(self.cfg):
            name = p["name"]
            if not p.get("supported", lambda: True)():
                continue
            if p.get("active_only") and not ctx["active"]:
                self.last_found.pop(name, None)  # an idle machine has no lanes to judge
                continue
            if not self.due(p, ctx, now):
                continue
            self.last_run[name] = now
            reading, found = run_probe(p, ctx, self.fails)
            if reading is not None:
                self.readings[name] = reading
                ctx["readings"][name] = reading
            self.last_found[name] = found
        findings = [f for fs in self.last_found.values() for f in fs]
        events = self.dedup.process(findings, now)
        lines = self.sinks.write(events, now)
        if self.sinks.push:
            self.sinks.push.flush(now)
        if lines:
            self.last_line = lines[-1]
        self.ticks += 1
        self.save(now)
        return ctx, events

    def save(self, now):
        st = {"version": 1, "last_tick": iso_utc(now), "last_tick_ts": round(now, 1), "pid": os.getpid(),
              "probe_state": self.probe_state, "dedup": self.dedup.to_state(),
              "push": self.sinks.push.to_state() if self.sinks.push else {},
              "last_line": self.last_line, "fails": self.fails,
              "last_run": {k: round(v, 1) for k, v in self.last_run.items()}}
        atomic_write(self.sd / STATE_NAME, json.dumps(st, indent=1, default=str))

    def end(self, now, sentence):
        ev = self.dedup.end_event(sentence)
        lines = self.sinks.write([ev], now)
        if lines:
            self.last_line = lines[-1]
        self.save(now)

    def run(self, every=None, idle_exit_s=None, max_ticks=None):
        every = max(MIN_TICK, float(every or self.cfg.num("watch", "tick", DEFAULT_TICK)))
        while True:
            start = self.clock()
            try:
                ctx, _ = self.tick(start)
                active = ctx["active"]
            except Stop:
                raise
            except Exception:  # a bad tick is logged; the watcher keeps watching
                _crash_log("tick")
                self.ticks += 1
                active = None  # unknown: leave the idle clock as it was
            _rotate(self.sd / "daemon.out")
            if idle_exit_s and active is not None:
                if active:
                    self.idle_since = None
                else:
                    self.idle_since = self.idle_since or start
                    if start - self.idle_since >= idle_exit_s:
                        self.end(start, f"No open run and no agent activity for {idle_exit_s / 60:.0f} min; the watcher stopped.")
                        return 0
            if max_ticks is not None and self.ticks >= max_ticks:
                return 0
            self.sleep(max(0.0, every - (self.clock() - start)))


def _crash_log(where):
    try:
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        _rotate(sd / "crash.log")
        with open(sd / "crash.log", "a", encoding="utf-8") as f:
            f.write(f"{iso_utc(time.time())} daemon {where}\n{traceback.format_exc()}\n")
    except OSError:
        pass


# ---------------------------------------------------------------- entry points

def _entry_script():
    """The bin/runwatch script beside this package (a git clone or the installed home)."""
    return Path(__file__).resolve().parent.parent.parent / "bin" / "runwatch"


def spawn_detached(runner=None, extra=(), script=None):
    """Start `runwatch daemon --foreground` detached from this terminal. -> the child's pid."""
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    script = script or _entry_script()
    exe = sys.executable
    if os.name == "nt":
        w = Path(exe).with_name("pythonw.exe")
        exe = str(w) if w.exists() else exe
    # A detached daemon's alert lines already go to alerts.log; stdout is off so daemon.out holds only errors.
    cmd = [exe, str(script), "daemon", "--foreground", "--no-stdout"] + list(extra)
    env = dict(os.environ, RUNWATCH_DAEMON="1")
    kw = {"stdin": subprocess.DEVNULL, "close_fds": True, "env": env, "cwd": str(sd)}
    if os.name == "nt":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    out = open(sd / "daemon.out", "ab")
    try:
        p = (runner or subprocess.Popen)(cmd, stdout=out, stderr=out, **kw)
    finally:
        out.close()
    return getattr(p, "pid", None)


def run_daemon(a, runner=None, which=None, clock=time.time, sleep=time.sleep):
    if getattr(a, "stop", False):
        res = stop_daemon()
        print(res["message"])
        return 0
    from .config import load_config
    cfg = load_config(getattr(a, "config", None))
    sd = state_dir()
    if getattr(a, "ensure", False) and not getattr(a, "foreground", False):
        st = daemon_status()
        if st["running"]:
            print(f"already running (pid {st['pid']})")
            return 0
        extra = []
        if getattr(a, "config", None):
            extra += ["--config", str(a.config)]
        if getattr(a, "every", None):
            extra += ["--every", str(a.every)]
        if getattr(a, "idle_exit", None):
            extra += ["--idle-exit", str(a.idle_exit)]
        pid = spawn_detached(extra=extra)
        for _ in range(int(ENSURE_WAIT_S / 0.1)):  # confirm a daemon holds the lock (ours, or one that won a race)
            st = daemon_status()
            if st["running"]:
                won = st["pid"] or pid
                print(f"started (pid {won}); `runwatch tail --follow` shows its lines" if won == pid
                      else f"already running (pid {won})")
                return 0
            sleep(0.1)
        print(f"started (pid {pid}), but it does not hold the lock yet; see {sd / 'daemon.out'}")
        return 0
    lock = Lock(sd / LOCK_NAME)
    got = False
    for _ in range(5):  # daemon_status() takes the lock for an instant to test it: retry briefly
        got = lock.acquire()
        if got:
            break
        sleep(0.05)
    if not got:
        st = _dict(read_json(sd / PID_NAME, {}))
        print(f"already running (pid {st.get('pid', '?')})")
        return 0
    os.environ["RUNWATCH_DAEMON"] = "1"
    prev_term = None
    if hasattr(signal, "SIGTERM"):
        def _term(signum, frame):
            raise Stop()
        try:
            prev_term = signal.signal(signal.SIGTERM, _term)
        except ValueError:  # not the main thread (tests)
            prev_term = None
    try:
        atomic_write(sd / PID_NAME, json.dumps({"pid": os.getpid(), "started": iso_utc(clock())}))
        idle = getattr(a, "idle_exit", None)
        idle_s = parse_minutes(idle) * 60 if idle else None
        d = Daemon(cfg, runner=runner, which=which, clock=clock, sleep=sleep,
                   stdout=False if getattr(a, "no_stdout", False) else None)
        try:
            return d.run(every=getattr(a, "every", None), idle_exit_s=idle_s, max_ticks=getattr(a, "ticks", None))
        except KeyboardInterrupt:
            d.end(clock(), "The watcher was stopped by hand.")
            return 0
        except Stop:
            d.end(clock(), "The watcher was stopped by its service manager.")
            return 0
    finally:
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)
        try:
            (sd / PID_NAME).unlink()
        except OSError:
            pass
        lock.release()

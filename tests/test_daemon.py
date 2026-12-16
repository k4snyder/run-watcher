import json
import os
import plistlib
import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from helpers import NOW, ROOT, TMP, FakeRun, fresh_state

from runwatch import daemon as D
from runwatch import probes as P
from runwatch import service as S
from runwatch.alerts import finding
from runwatch.config import Config


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def probe(name, findings_fn, cadence=60, active_only=False, calls=None):
    def read(ctx):
        if calls is not None:
            calls.append(ctx["now"])
        return {"n": len(calls or [])}
    return {"name": name, "groups": {"host"}, "cadence": cadence, "active_only": active_only,
            "read": read, "judge": lambda r, ctx: findings_fn(ctx), "summary": None}


def daemon(probes, clock, cfg_text="[alerts]\nstdout = off\n"):
    d = D.Daemon(Config(text=cfg_text), clock=clock, sleep=clock.sleep, runner=FakeRun(), which=lambda b: None)
    return d, mock.patch.object(P, "all_probes", lambda cfg=None: probes)


class Lock(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_second_daemon_in_another_process_says_already_running(self):
        lk = D.Lock(TMP / "state" / D.LOCK_NAME)
        self.assertTrue(lk.acquire())
        try:
            (TMP / "state" / D.PID_NAME).write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
            out = subprocess.run([sys.executable, str(ROOT / "bin" / "runwatch"), "daemon", "--foreground", "--ticks", "1"],
                                 capture_output=True, text=True, timeout=60, env=dict(os.environ, PATH=os.path.dirname(sys.executable)))
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn(f"already running (pid {os.getpid()})", out.stdout)
            self.assertTrue(D.daemon_status()["running"])
        finally:
            lk.release()
        self.assertFalse(D.daemon_status()["running"])

    def test_a_real_daemon_runs_ticks_and_releases(self):
        out = subprocess.run([sys.executable, str(ROOT / "bin" / "runwatch"), "daemon", "--foreground", "--ticks", "1",
                              "--every", "1"], capture_output=True, text=True, timeout=120, env=dict(os.environ, PATH=os.path.dirname(sys.executable)))
        self.assertEqual(out.returncode, 0, out.stderr)
        st = json.loads((TMP / "state" / D.STATE_NAME).read_text(encoding="utf-8"))
        self.assertIn("last_tick", st)
        self.assertFalse((TMP / "state" / D.PID_NAME).exists())
        self.assertFalse(D.daemon_status()["running"])


class Ticks(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_cadence_with_a_fake_clock(self):
        fast, slow = [], []
        clock = Clock()
        d, patch = daemon([probe("fast", lambda c: [], 60, calls=fast), probe("slow", lambda c: [], 300, calls=slow)], clock)
        with patch:
            d.run(every=30, max_ticks=20)  # 20 ticks x 30 s = 10 min
        self.assertEqual(len(fast), 10)
        self.assertEqual(len(slow), 2)

    def test_active_and_idle_cadence(self):
        calls = []
        clock = Clock()
        d, patch = daemon([probe("h", lambda c: [], ("host", "host_active", "host_idle"), calls=calls)], clock)
        with patch:
            d.run(every=30, max_ticks=20)  # idle: no run, no agent activity -> host_idle 300 s
        self.assertEqual(len(calls), 2)

    def test_findings_carry_between_probe_runs_and_do_not_flap(self):
        clock = Clock()
        crit = lambda c: [finding("host.disk", "crit", "Disk is low.")]  # noqa: E731
        d, patch = daemon([probe("slow", crit, 300)], clock)
        with patch:
            d.run(every=30, max_ticks=10)
        log = (TMP / "state" / "alerts.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([ln.split()[2] for ln in log], ["NEW"])  # no CLEAR between the probe's runs

    def test_a_carried_goal_finding_is_not_reminded_past_its_deadline(self):
        clock = Clock()
        behind = lambda c: [{**finding("goal.behind:codex", "warn", "Codex is behind its goal."),  # noqa: E731
                             "retire_at": NOW + 3500}]
        d, patch = daemon([probe("usage", behind, 7200)], clock)
        with patch:
            d.run(every=30, max_ticks=140)  # 70 min: the probe runs once, its finding is carried past the deadline
        log = (TMP / "state" / "alerts.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([ln.split()[2] for ln in log], ["NEW"])  # no STILL at 60 min, and no CLEAR
        self.assertNotIn("goal.behind:codex", d.dedup.active)

    def test_hundred_crit_ticks_never_touch_the_brake(self):
        clock = Clock()
        bd = Config(text="").brake_dir()
        crit = lambda c: [finding("usage.runout:claude", "crit", "Claude runs out early.",  # noqa: E731
                                  suggest="runwatch brake set all --hold --why usage")]
        d, patch = daemon([probe("u", crit, 30)], clock)
        with patch, mock.patch.dict(os.environ, {"RUNWATCH_DAEMON": "1"}):
            d.run(every=30, max_ticks=100)
            from runwatch.brake import BrakeRefused, set_brake
            with self.assertRaises(BrakeRefused):
                set_brake(bd, "all", why="x", yes=True, isatty=True)
        self.assertFalse(bd.exists() and any(bd.iterdir()))
        lines = (TMP / "state" / "alerts.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([ln.split()[2] for ln in lines], ["NEW"] + ["STILL"] * 3)  # 50 min: reminders every 15

    def test_a_failing_probe_does_not_stop_the_tick(self):
        clock = Clock()

        def boom(ctx):
            raise RuntimeError("no sensor")
        bad = {"name": "bad", "groups": {"host"}, "cadence": 30, "read": boom, "judge": lambda r, c: []}
        d, patch = daemon([bad, probe("ok", lambda c: [], 30)], clock)
        with patch:
            d.run(every=30, max_ticks=4)
        st = json.loads((TMP / "state" / D.STATE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(st["fails"], {"bad": 4})
        self.assertIn("WARN", (TMP / "state" / "alerts.log").read_text(encoding="utf-8"))

    def test_idle_exit_writes_one_end_line(self):
        clock = Clock()
        d, patch = daemon([probe("h", lambda c: [], 60)], clock)
        with patch:
            rc = d.run(every=30, idle_exit_s=90 * 60)
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(clock.t - NOW, 90 * 60)
        lines = (TMP / "state" / "alerts.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn(" END daemon.end ", lines[0])

    def test_state_survives_a_restart(self):
        clock = Clock()
        crit = lambda c: [finding("host.disk", "crit", "Disk is low.")]  # noqa: E731
        d, patch = daemon([probe("p", crit, 30)], clock)
        with patch:
            d.run(every=30, max_ticks=2)
            d2, _ = daemon([], clock)
            clock.t += 60
            d2.tick()
        lines = (TMP / "state" / "alerts.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([ln.split()[2] for ln in lines], ["NEW"])  # the restarted daemon remembers the key


class Resilience(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_corrupt_state_starts_fresh(self):
        (TMP / "state").mkdir(parents=True, exist_ok=True)
        (TMP / "state" / D.STATE_NAME).write_text('{"probe_state": [1], "dedup": "x", "push": 3, "last_line": 4}', encoding="utf-8")
        clock = Clock()
        d, patch = daemon([probe("p", lambda c: [finding("host.disk", "warn", "Disk.")], 30)], clock)
        with patch:
            d.run(every=30, max_ticks=1)
        self.assertIn("NEW host.disk", (TMP / "state" / "alerts.log").read_text(encoding="utf-8"))

    def test_failing_ticks_still_count_and_every_is_clamped(self):
        clock = Clock()
        d, patch = daemon([], clock)
        with patch, mock.patch.object(D.Daemon, "tick", side_effect=RuntimeError("bad")):
            self.assertEqual(d.run(every=0, max_ticks=3), 0)
        self.assertGreaterEqual(clock.t - NOW, 2.0)  # 0 s ticks are raised to 1 s, no busy spin
        self.assertIn("RuntimeError: bad", (TMP / "state" / "crash.log").read_text(encoding="utf-8"))

    @unittest.skipIf(os.name == "nt", "SIGTERM is POSIX")
    def test_sigterm_ends_cleanly(self):
        import signal
        import time
        env = dict(os.environ, PATH=os.path.dirname(sys.executable))
        with subprocess.Popen([sys.executable, str(ROOT / "bin" / "runwatch"), "daemon", "--foreground", "--every", "1"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as p:
            try:
                for _ in range(100):
                    if (TMP / "state" / D.STATE_NAME).exists():
                        break
                    time.sleep(0.1)
                p.send_signal(signal.SIGTERM)
                self.assertEqual(p.wait(timeout=30), 0)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        self.assertIn("stopped by its service manager", (TMP / "state" / "alerts.log").read_text(encoding="utf-8"))
        self.assertFalse((TMP / "state" / D.PID_NAME).exists())

    @unittest.skipIf(os.name == "nt", "SIGTERM is POSIX")
    def test_stop_daemon_stops_running_process_and_handles_idle(self):
        import time
        res_idle = D.stop_daemon(TMP / "state")
        self.assertFalse(res_idle["stopped"])
        self.assertIsNone(res_idle["pid"])
        self.assertIn("not running", res_idle["message"])

        env = dict(os.environ, PATH=os.path.dirname(sys.executable))
        with subprocess.Popen([sys.executable, str(ROOT / "bin" / "runwatch"), "daemon", "--foreground", "--every", "1"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env) as p:
            try:
                for _ in range(100):
                    if D.daemon_status()["running"] and (TMP / "state" / D.PID_NAME).exists():
                        break
                    time.sleep(0.1)
                self.assertTrue(D.daemon_status()["running"])
                res = D.stop_daemon(TMP / "state", wait_s=10.0)
                self.assertTrue(res["stopped"], res)
                self.assertEqual(res["pid"], p.pid)
                self.assertEqual(p.wait(timeout=10), 0)
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        self.assertFalse(D.daemon_status()["running"])

    def test_push_errors_are_capped(self):
        from runwatch.alerts import PushSink
        ps = PushSink(["/nonexistent/hook"], runner=FakeRun(exc=OSError("no")))
        for i in range(200):
            ps._send("x", "warn", "k", "NEW", NOW + i * 3600)
        self.assertLessEqual(len(ps.errors), 50)


class Ensure(unittest.TestCase):
    def test_detached_spawn_flags(self):
        seen = {}

        def fake(cmd, **kw):
            seen.update(kw, cmd=cmd)
            return mock.Mock(pid=4242)
        self.assertEqual(D.spawn_detached(runner=fake, extra=["--idle-exit", "90m"]), 4242)
        self.assertEqual(seen["cmd"][-4:], ["--foreground", "--no-stdout", "--idle-exit", "90m"])
        self.assertIn("--foreground", seen["cmd"])
        self.assertIs(seen["stdin"], subprocess.DEVNULL)
        self.assertTrue(seen["close_fds"])
        self.assertEqual(seen["env"]["RUNWATCH_DAEMON"], "1")
        if os.name == "nt":
            self.assertTrue(seen["creationflags"] & subprocess.DETACHED_PROCESS)
        else:
            self.assertTrue(seen["start_new_session"])


class Service(unittest.TestCase):
    ARGS = {"python": "/opt/py/bin/python3", "script": "/opt/run-watcher/bin/runwatch", "path": "/usr/bin:/bin"}

    def setUp(self):
        fresh_state()

    def test_files_render_with_no_personal_paths(self):
        home = str(Path.home())
        for plat in ("darwin", "linux", "win32"):
            text = S.render(plat, user="HOST\\someone" if plat == "win32" else None, **self.ARGS)
            self.assertNotIn(home, text.replace(str(TMP), ""), plat)
            self.assertIn("daemon", text)
            self.assertIn("--foreground", text)
        pl = plistlib.loads(S.render("darwin", **self.ARGS).encode())
        self.assertEqual(pl["ProgramArguments"], ["/opt/py/bin/python3", "/opt/run-watcher/bin/runwatch", "daemon", "--foreground", "--no-stdout"])
        self.assertEqual(pl["KeepAlive"], {"SuccessfulExit": False})
        self.assertEqual(pl["ThrottleInterval"], 30)
        self.assertEqual(pl["EnvironmentVariables"]["RUNWATCH_DAEMON"], "1")
        plist_path_parts = re.split(r":(?!\\)", pl["EnvironmentVariables"]["PATH"])
        self.assertIn("/opt/homebrew/bin", plist_path_parts)
        self.assertIn("/usr/local/bin", plist_path_parts)
        self.assertIn("/usr/sbin", plist_path_parts)
        self.assertIn(str(TMP / ".local" / "bin"), plist_path_parts)
        unit = S.render("linux", **self.ARGS)
        self.assertIn("ExecStart=/opt/py/bin/python3 /opt/run-watcher/bin/runwatch daemon --foreground --no-stdout", unit)
        self.assertNotIn("After=default.target", unit)  # with WantedBy=default.target that is an ordering cycle
        odd = S.render("linux", python="/opt/my py/python3", script="/opt/rw/bin/runwatch", path="/a%b")
        self.assertIn('ExecStart="/opt/my py/python3"', odd)
        self.assertIn("PATH=/a%%b", odd)
        win = S.render("win32", python="C:\\Program Files\\Python\\pythonw.exe", script="C:\\rw\\bin\\runwatch",
                       path="", user="HOST\\someone")
        self.assertIn("<Command>\"C:\\Program Files\\Python\\pythonw.exe\"</Command>", win)
        self.assertIn("Restart=on-failure", unit)
        x = S.render("win32", user="HOST\\someone", **self.ARGS)
        root = ET.fromstring(x.replace('encoding="UTF-16"', ""))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(root.find("t:Settings/t:DisallowStartIfOnBatteries", ns).text, "false")
        self.assertEqual(root.find("t:Settings/t:StopIfGoingOnBatteries", ns).text, "false")
        self.assertEqual(root.find("t:Principals/t:Principal/t:RunLevel", ns).text, "LeastPrivilege")
        self.assertEqual(root.find("t:Settings/t:ExecutionTimeLimit", ns).text, "PT0S")

    def test_install_and_uninstall_each_platform_with_a_fake_manager(self):
        for plat, first in (("darwin", "launchctl"), ("linux", "systemctl"), ("win32", "schtasks")):
            run = FakeRun()
            out = []
            self.assertEqual(S.install(plat, runner=run, out=out.append), 0, (plat, out))
            path = S.unit_path(plat)
            self.assertTrue(path.exists(), plat)
            self.assertTrue(str(path).startswith(str(TMP)), plat)
            self.assertEqual({c[0][0] for c in run.calls}, {first})
            self.assertTrue(S.status(plat, dry=True)["installed"], plat)
            run2 = FakeRun()
            S.uninstall(plat, runner=run2, out=out.append)
            self.assertFalse(path.exists(), plat)
            self.assertFalse(S.status(plat, dry=True)["installed"], plat)
        self.assertEqual(S.commands("install", "win32")[0],
                         ["schtasks", "/Create", "/TN", "run-watcher", "/XML", str(S.unit_path("win32")), "/F"])

    def test_install_failure_rolls_back(self):
        out = []
        self.assertEqual(S.install("linux", runner=FakeRun(returncode=1), out=out.append), 1)
        self.assertIn("nothing left installed", out[-1])
        self.assertFalse(S.unit_path("linux").exists())
        self.assertFalse(S.status("linux", dry=True)["installed"])

    def test_uninstall_tolerates_what_is_not_there(self):
        out = []
        ok, bad = FakeRun(), FakeRun(returncode=1)
        S.uninstall("linux", runner=lambda c, **kw: (bad if "disable" in c else ok)(c, **kw), out=out.append)
        self.assertEqual(len(bad.calls), 1)
        self.assertEqual([x for x in out if "failed" in x], [])

    def test_windows_user_never_guesses_another_account(self):
        self.assertEqual(S.windows_user({"USERNAME": "someone", "USERDOMAIN": "HOST"}, getname=lambda: None), "HOST\\someone")
        self.assertEqual(S.windows_user({"USERNAME": "someone", "COMPUTERNAME": "PC"}, getname=lambda: None), "PC\\someone")
        self.assertEqual(S.windows_user({}, getname=lambda: "DOM\\me"), "DOM\\me")
        with mock.patch("getpass.getuser", return_value=""):
            with self.assertRaises(S.ServiceError):
                S.windows_user({}, getname=lambda: None)

    def test_dry_run_writes_nothing(self):
        out = []
        S.install("darwin", runner=FakeRun(), dry=True, out=out.append)
        self.assertFalse(S.unit_path("darwin").exists())
        self.assertTrue(any(x.startswith("would run: launchctl bootstrap") for x in out))

    def test_never_sudo(self):
        for plat in ("darwin", "linux", "win32"):
            for action in ("install", "uninstall"):
                for c in S.commands(action, plat):
                    self.assertNotIn("sudo", c)
                    self.assertNotIn("/RU", c)  # never another user, never SYSTEM

    def test_normalize_path_expands_tilde_dedups_and_appends_macos_dirs(self):
        norm = S.normalize_path("~:~/.dotnet/tools:/usr/bin:/usr/bin:~/.local/bin/", platform="darwin")
        parts = re.split(r":(?!\\)", norm)
        self.assertNotIn("~", parts)
        self.assertTrue(all(not p.startswith("~/") for p in parts))
        self.assertEqual(len(parts), len(set(parts)))
        self.assertEqual(parts[0], str(TMP))
        self.assertEqual(parts[1], str(TMP / ".dotnet" / "tools"))
        for expected in (str(TMP / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/sbin"):
            self.assertIn(expected, parts)

    @unittest.skipIf(os.name == "nt", "symlink test is POSIX")
    def test_entry_script_honors_dev_symlink_over_stale_data_dir(self):
        stale = TMP / ".local" / "share" / "run-watcher" / "bin" / "runwatch"
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("#!/bin/sh\n", encoding="utf-8")
        dev_bin = TMP / "dev-checkout" / "bin" / "runwatch"
        dev_bin.parent.mkdir(parents=True, exist_ok=True)
        dev_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        bdir = TMP / ".local" / "bin"
        bdir.mkdir(parents=True, exist_ok=True)
        link = bdir / "runwatch"
        if link.exists() or link.is_symlink():
            link.unlink()
        os.symlink(dev_bin, link)
        try:
            self.assertEqual(S.entry_script(), dev_bin.resolve())
        finally:
            link.unlink()
            import shutil
            shutil.rmtree(TMP / ".local" / "share", ignore_errors=True)
            shutil.rmtree(TMP / "dev-checkout", ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

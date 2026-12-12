import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import helpers  # noqa: F401
from helpers import NOW, ROOT, TMP, fresh_state

from runwatch import cli, config, pace, runs
from runwatch.config import Config, ConfigError


class ConfigTests(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_defaults_and_sources(self):
        c = Config(text="[host]\ndisk_warn_gb = 30\n")
        self.assertEqual(c.num("host", "disk_warn_gb"), 30)
        self.assertIn("line 2", c.source("host", "disk_warn_gb"))
        self.assertEqual(c.num("host", "disk_crit_gb"), 15)
        self.assertEqual(c.source("host", "disk_crit_gb"), "default")
        self.assertIsNone(c.num("host", "load_warn"))

    def test_bad_number_names_file_and_line(self):
        c = Config(text="[host]\n\ndisk_warn_gb = lots\n")
        with self.assertRaises(ConfigError) as cm:
            c.num("host", "disk_warn_gb")
        self.assertIn("line 3", str(cm.exception))
        self.assertEqual(cm.exception.code, 2)

    def test_broken_ini_is_exit_2(self):
        p = TMP / "bad.ini"
        p.write_text("[host\nx=1\n")
        self.assertEqual(cli.main(["status", "--config", str(p)]), 2)

    def test_seeded_from_example(self):
        target, created = config.ensure_config(quiet=True)
        self.assertTrue(created)
        self.assertEqual(target.read_text(), config.EXAMPLE.read_text())

    def test_secret_like(self):
        c = Config(text="[sink.push]\ncmd = /x\ntoken = abc\n")
        self.assertEqual(c.secret_like(), ["[sink.push] token"])
        # Plain paths (even long ones or ~/) must NOT false-positive
        safe = Config(text=(
            "[sink.push]\n"
            "cmd = ~/.local/bin/push-ntfy\n"
            "[probe.demo]\n"
            "cmd = /Users/example/very/long/directory/path/to/custom/probe-script.py\n"
        ))
        self.assertEqual(safe.secret_like(), [])
        # Python -u script is not a credential
        py_u = Config(text="[sink.push]\ncmd = /usr/bin/python3 -u ~/.local/bin/push-ntfy.py\n")
        self.assertEqual(py_u.secret_like(), [])
        # Slash-prefixed commands with secrets MUST be caught
        for bad_cmd in (
            'curl -H "Authorization: Bearer sk-ant-api03-FAKE1234567890abcdef" https://ntfy.sh/topic',
            '/path/to/mock-push.sh --token ghp_1234567890abcdef1234567890abcdef1234',
            '/path/to/mock-push.sh --token short123',
            '/usr/bin/curl -u alice:s3cr3t https://ntfy.sh/topic',
            'curl -u mytoken https://ntfy.sh/topic',
            '/usr/local/bin/push aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789',
        ):
            flagged = Config(text=f"[sink.push]\ncmd = {bad_cmd}\n")
            self.assertEqual(flagged.secret_like(), ["[sink.push] cmd"], bad_cmd)

    def test_validate_warnings_errors_and_custom_sections(self):
        # Example config is clean
        self.assertEqual(Config(path=config.EXAMPLE).validate(), [])
        # Custom [probe.*], [pool.*], and [pools] sections do not break validation
        custom = Config(text=(
            "[probe.my-lanes]\ntype = command\ncmd = /usr/local/bin/check --json\nevery = 60\n"
            "[pool.claude]\nprobe = claude\nreserve = 15\n"
            "[pools]\ndefault = claude\n"
            "[host]\nswap_used_warn_gb = 8\n"
        ))
        self.assertEqual(custom.validate(), [])
        # Unknown keys / typos produce non-fatal warnings with hints
        typos = Config(text="[watch]\ntik = 10\n[hosts]\nswap_warn = 50\n")
        warns = typos.validate()
        self.assertEqual(len(warns), 2)
        self.assertTrue(any("tick" in w for w in warns))
        self.assertTrue(any("[host]" in w for w in warns))
        # Invalid numeric, negative thresholds, unit suffix, bad booleans, bad [sink.push] raise ConfigError
        for bad, exp_line in (
            ("[watch]\ntick = -5\n", "line 2"),
            ("[watch]\ntick = 30s\n", "line 2"),
            ("[host]\ndisk_warn_gb = -10\n", "line 2"),
            ("[host]\nswap_warn = 150\n", "line 2"),
            ("[alerts]\nstdout = maybe\n", "line 2"),
            ("[sink.push]\ntype = webhook\ncmd = /bin/true\n", "line 2"),
            ("[sink.push]\ncmd = /bin/true\nmax_per_hour = 0\n", "line 3"),
            ("[sink.push]\ncmd = /bin/true\nmin = loud\n", "line 3"),
            ("[sink.push]\ncmd = /bin/true\nstates = NEW, BAD-crit\n", "line 3"),
            ("[sink.push]\ncmd = /bin/true\nquiet_hours = 25:00-07:00\n", "line 3"),
        ):
            with self.assertRaises(ConfigError) as cm:
                Config(text=bad).validate()
            self.assertEqual(cm.exception.code, 2, bad)
            self.assertIn(exp_line, str(cm.exception), bad)

    def test_broken_ini_does_not_duplicate_file_and_line(self):
        p = TMP / "dup.ini"
        p.write_text("[host\nx=1\n")
        with self.assertRaises(ConfigError) as cm:
            Config(path=p)
        msg = str(cm.exception)
        self.assertEqual(msg.count(str(p)), 1)
        self.assertEqual(msg.count("line 1"), 1)

    def test_pools_from_runplan_picks(self):
        rp = TMP / "runplan-config"
        rp.mkdir(parents=True, exist_ok=True)
        (rp / "picks.ini").write_text("[pool.claude]\nprobe = claude\nwindows = all models\nreserve = 20\n")
        pools, src = config.load_pools(Config(text=""))
        self.assertEqual(pools["claude"]["reserve"], 20)
        self.assertEqual(pools["claude"]["windows"], ["all models"])
        (rp / "picks.ini").unlink()
        pools, src = config.load_pools(Config(text=""))
        self.assertEqual(sorted(pools), ["claude", "codex", "gemini"])

    def test_brake_dir_default_follows_state(self):
        self.assertEqual(Config(text="").brake_dir(), TMP / "state" / "brake")
        self.assertEqual(Config(text="[watch]\nbrake_dir = /tmp/x\n").brake_dir().as_posix(), "/tmp/x")


class PaceTests(unittest.TestCase):
    B = {"start": 8.0, "target": 28.0, "start_ts": NOW, "until_ts": NOW + 9 * 3600, "no_new_work": "90%", "stop": "100%"}

    def test_line_and_checkpoints(self):
        self.assertAlmostEqual(pace.line_rate(self.B), 20 / 9)
        cps = pace.checkpoints(self.B)
        self.assertEqual(cps[-1], (NOW + 9 * 3600, 28.0))
        self.assertAlmostEqual(cps[0][1], 8 + 20 * 2 / 9)  # 9 h run: every 2 h
        self.assertEqual(len(cps), 5)

    def test_lines(self):
        self.assertEqual(pace.lines(self.B), (26.0, 28.0))
        self.assertEqual(pace.parse_line("85%abs", 8, 28), 85.0)
        with self.assertRaises(ValueError):
            pace.parse_line("lots", 8, 28)

    def test_eta(self):
        self.assertEqual(pace.eta(20, 2.0, 28, NOW), NOW + 4 * 3600)
        self.assertIsNone(pace.eta(30, 2.0, 28, NOW))
        self.assertIsNone(pace.eta(20, 0, 28, NOW))

    def test_render(self):
        out = pace.render_budget("claude", self.B, 15)
        self.assertIn("+20 points, 8% → 28%", out[0])
        self.assertIn("~2.2 points/hour", out[0])
        self.assertTrue(out[1].startswith("checkpoints: "))
        self.assertEqual(out[2], "no new work at 26% · stop at 28% · plan reserve 15% left")


class RunsTests(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_budget_args(self):
        self.assertEqual(runs.parse_budget_arg("claude:+20"), ("claude", "add", 20.0))
        self.assertEqual(runs.parse_budget_arg("claude:28%"), ("claude", "to", 28.0))
        for bad in ("claude", "claude:20", "claude:+x", ":+2"):
            with self.assertRaises(runs.RunError):
                runs.parse_budget_arg(bad)

    def test_until(self):
        self.assertEqual(runs.parse_until("reset", NOW, NOW + 50), NOW + 50)
        self.assertEqual(runs.parse_until("+6h", NOW), NOW + 6 * 3600)
        self.assertEqual(runs.parse_until("6h", NOW), NOW + 6 * 3600)
        self.assertEqual(runs.parse_until("+1h30m", NOW), NOW + 90 * 60)
        from runwatch.util import parse_iso
        self.assertEqual(runs.parse_until("2026-12-08T20:00:00Z", NOW), parse_iso("2026-12-08T20:00:00Z"))
        t = runs.parse_until("07:00", NOW)
        self.assertTrue(NOW < t <= NOW + 86400)
        with self.assertRaises(runs.RunError):
            runs.parse_until("soon", NOW)
        with self.assertRaises(runs.RunError):
            runs.parse_until("0m", NOW)
        with self.assertRaises(runs.RunError) as cm:
            runs.parse_until("reset", NOW, None)
        self.assertIn("--until HH:MM", str(cm.exception))
        with self.assertRaises(runs.RunError) as cm2:
            runs.parse_until("", NOW, None)
        self.assertIn("--until HH:MM", str(cm2.exception))

    def test_reserve_breach_warning_and_short_run_burn_rate(self):
        import io
        from unittest import mock

        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            r = runs.start_run("tight", ["claude:+15"], "+6h", {"claude": {"used": 74}}, now=NOW, reserves={"claude": 15})
        self.assertEqual(r["budgets"]["claude"]["target"], 89.0)
        self.assertEqual(len(r["warnings"]), 1)
        self.assertIn("leaves 11%", r["warnings"][0])
        self.assertIn("15% plan reserve", err.getvalue())
        desc = "\n".join(runs.describe(r, now=NOW))
        self.assertIn("leaves 11%", desc)

        # Short run (< 5 min) suppresses bogus huge burn rate
        run, summary, _ = runs.end_run("tight", {"claude": {"used": 80}}, now=NOW + 10)
        self.assertIsNone(summary[0]["pts_h"])
        lines_out = "\n".join(runs.end_lines(run, summary))
        self.assertIn("burn rate omitted (< 5 min elapsed)", lines_out)
        self.assertNotIn("points/hour against", lines_out)

    def test_lifecycle(self):
        r = runs.start_run("night", ["claude:+20"], "2026-12-08T21:00:00Z", {"claude": {"used": 8}}, now=NOW,
                           worktrees=["/home/example/wt"], lanes=["/tmp/lanes/*.out"], workflow="wf_1")
        self.assertEqual(r["budgets"]["claude"]["target"], 28.0)
        self.assertEqual(r["worktrees"], [str(Path("/home/example/wt").expanduser())])
        with self.assertRaises(runs.RunError):
            runs.start_run("night", ["claude:+20"], "reset", {"claude": {"used": 8, "reset_ts": NOW + 9}}, now=NOW)
        self.assertEqual([x["name"] for x in runs.list_runs()], ["night"])
        run, summary, dest = runs.end_run("night", {"claude": {"used": 18}}, now=NOW + 5 * 3600)
        self.assertEqual(summary[0]["spent"], 10.0)
        self.assertEqual(summary[0]["pts_h"], 2.0)
        self.assertEqual(summary[0]["of_budget"], 50)
        self.assertTrue(dest.exists())
        self.assertEqual(runs.list_runs(), [])
        self.assertIn("50% of the budget", "\n".join(runs.end_lines(run, summary)))

    def test_start_needs_reading_and_sane_target(self):
        with self.assertRaises(runs.RunError):
            runs.start_run("n", ["claude:+5"], "reset", {}, now=NOW)
        with self.assertRaises(runs.RunError):
            runs.start_run("n", ["claude:5%"], "21:00", {"claude": {"used": 8}}, now=NOW)
        with self.assertRaises(runs.RunError):
            runs.start_run("all", ["claude:+5"], "21:00", {"claude": {"used": 8}}, now=NOW)

    def test_cli_run_and_brake_exit_codes(self):
        bin_ = [sys.executable, str(ROOT / "bin" / "runwatch")]
        env = dict(os.environ)
        def run(*a, inp=None):
            return subprocess.run(bin_ + list(a), env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
        r = run("run", "start", "night", "--budget", "claude:+20", "--until", "07:00", "--reading", "claude:8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no new work at 26% · stop at 28%", r.stdout)
        self.assertEqual(run("brake", "check", "night").returncode, 0)
        self.assertEqual(run("brake", "set", "night", "--hold", "--why", "pace").returncode, 2)  # no tty, no --owner-said
        self.assertEqual(run("brake", "set", "night", "--hold", "--why", "pace", "--owner-said", "yes").returncode, 0)
        self.assertEqual(run("brake", "check", "night").returncode, 30)
        self.assertEqual(run("brake", "set", "night", "--why", "disk", "--owner-said", "stop it").returncode, 0)
        self.assertEqual(run("brake", "check", "night").returncode, 31)
        self.assertEqual(run("brake", "list").returncode, 0)
        self.assertEqual(run("brake", "check", "a/b").returncode, 2)
        self.assertEqual(run("run", "end", "night", "--reading", "claude:12").returncode, 0)

    def test_test_alert_push_through_fixture_hook(self):
        hook = TMP / "hook.py"
        out = TMP / "pushed.txt"
        hook.write_text("import os,sys\nopen(%r,'a').write(os.environ['RUNWATCH_SEVERITY']+' '+sys.stdin.read())\n" % str(out))
        cfgp = TMP / "watch-push.ini"
        cmd = f'"{sys.executable}" "{hook}"' if os.name == "nt" else f"{sys.executable} {hook}"
        cfgp.write_text(f"[sink.push]\ntype = command\ncmd = {cmd}\n")
        self.assertEqual(cli.main(["test-alert", "--push", "--config", str(cfgp)]), 0)
        self.assertEqual(out.read_text().strip(), "INFO run-watcher test alert: if this reached you, alerts work.")

    def test_split_cmd_strips_outer_quotes_on_windows(self):
        from runwatch.util import split_cmd
        argv = split_cmd(r'"C:\Program Files\Python\python.exe" "C:\tmp\hook.py" --flag', posix=False)
        self.assertEqual(argv, [r"C:\Program Files\Python\python.exe", r"C:\tmp\hook.py", "--flag"])
        argv_single = split_cmd(r"'C:\tmp\my script.cmd' arg1", posix=False)
        self.assertEqual(argv_single, [r"C:\tmp\my script.cmd", "arg1"])


if __name__ == "__main__":
    unittest.main()

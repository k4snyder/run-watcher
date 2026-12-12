import io
import json
import unittest

import helpers  # noqa: F401  (sandbox env first)
from helpers import NOW, TMP, FakeRun, fresh_state

from runwatch import alerts
from runwatch.alerts import Deduper, PushSink, Sinks, finding


def W(key="disk.low:/", sev="warn", s="Disk is low."):
    return finding(key, sev, s, suggest="")


class Format(unittest.TestCase):
    def test_line_format_and_suggest(self):
        ln = alerts.format_line(NOW, "crit", "NEW", "usage.runout:claude", "Runs out Fri 07:14.", "runwatch brake set x --hold")
        self.assertRegex(ln, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ CRIT NEW usage\.runout:claude \| Runs out Fri 07:14\. \| suggest: runwatch brake set x --hold$")
        self.assertNotIn("suggest", alerts.format_line(NOW, "warn", "NEW", "k", "s"))

    def test_sentence_cap_one_line_no_pipes(self):
        f = finding("k", "warn", "a|b\nc " + "x" * 300)
        self.assertLessEqual(len(f["sentence"]), 160)
        self.assertNotIn("|", f["sentence"])
        self.assertNotIn("\n", f["sentence"])

    def test_exit_codes(self):
        self.assertEqual(alerts.exit_code([]), 0)
        self.assertEqual(alerts.exit_code([W(sev="info")]), 0)
        self.assertEqual(alerts.exit_code([W()]), 10)
        self.assertEqual(alerts.exit_code([W(), W("x", "crit")]), 20)

    def test_bad_severity(self):
        with self.assertRaises(ValueError):
            finding("k", "loud", "s")


class Dedup(unittest.TestCase):
    def states(self, d, findings, t):
        return [e["state"] for e in d.process(findings, t)]

    def test_table(self):
        d = Deduper()
        rows = [  # (minutes, findings, expected states)
            (0, [W()], ["NEW"]),
            (1, [W()], []),
            (59, [W()], []),
            (60, [W()], ["STILL"]),           # WARN reminder every 60 min
            (61, [W(sev="crit")], ["UP"]),    # severity rose
            (70, [W(sev="crit")], []),
            (76, [W(sev="crit")], ["STILL"]),  # CRIT reminder every 15 min
            (77, [W()], []),                  # a drop writes nothing
            (78, [], []),                     # absent 1 tick
            (79, [], ["CLEAR"]),              # absent 2 ticks
            (85, [W()], ["STILL"]),           # back within 10 min: STILL, not NEW
            (86, [], []),
            (87, [], ["CLEAR"]),
            (100, [W()], ["NEW"]),            # back after 10 min: NEW
        ]
        for mins, fs, want in rows:
            self.assertEqual(self.states(d, fs, NOW + mins * 60), want, f"at {mins} min")

    def test_info_never_repeats_and_no_clear(self):
        d = Deduper()
        i = W("probe.failed:x", "info", "failed")
        self.assertEqual(self.states(d, [i], NOW), ["NEW"])
        self.assertEqual(self.states(d, [i], NOW + 5 * 3600), [])
        self.assertEqual(self.states(d, [], NOW + 5 * 3600 + 1), [])
        self.assertEqual(self.states(d, [], NOW + 5 * 3600 + 2), [])

    def test_restart_keeps_state(self):
        d = Deduper()
        d.process([W()], NOW)
        d2 = Deduper(json.loads(json.dumps(d.to_state())))
        self.assertEqual(self.states(d2, [W()], NOW + 60), [])
        self.assertEqual(self.states(d2, [W()], NOW + 3600), ["STILL"])

    def test_clear_peak_tracks_crit(self):
        d = Deduper()
        d.process([W(sev="crit")], NOW)
        d.process([W()], NOW + 60)
        d.process([], NOW + 120)
        ev = d.process([], NOW + 180)
        self.assertEqual(ev[0]["state"], "CLEAR")
        self.assertEqual(ev[0]["peak"], 2)


class SinkTests(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_log_jsonl_and_rotation(self):
        out = io.StringIO()
        s = Sinks(TMP / "state", out=out)
        s.write([{"state": "NEW", "finding": W(), "peak": 1}], NOW)
        self.assertIn("WARN NEW disk.low:/", out.getvalue())
        self.assertIn("WARN NEW", (TMP / "state" / "alerts.log").read_text())
        rec = json.loads((TMP / "state" / "alerts.jsonl").read_text().splitlines()[0])
        self.assertEqual(rec["key"], "disk.low:/")
        log = TMP / "state" / "alerts.log"
        log.write_text("x" * (alerts.ROTATE_BYTES + 1))
        s.write([{"state": "STILL", "finding": W(), "peak": 1}], NOW + 1)
        self.assertTrue((TMP / "state" / "alerts.log.1").exists())
        self.assertLess(log.stat().st_size, 1000)

    def test_push_gets_sentence_on_stdin_never_a_shell(self):
        run = FakeRun()
        p = PushSink("/opt/hooks/push --topic x", runner=run)
        self.assertTrue(p.deliver({"state": "NEW", "finding": W(s="Disk 12 GB free."), "peak": 1}, NOW))
        argv, kw = run.calls[0]
        self.assertEqual(argv, ["/opt/hooks/push", "--topic", "x"])
        self.assertFalse(kw["shell"])
        self.assertEqual(kw["input"], "Disk 12 GB free.\n")
        self.assertEqual(kw["env"]["RUNWATCH_SEVERITY"], "WARN")
        self.assertEqual(kw["env"]["RUNWATCH_STATE"], "NEW")
        self.assertEqual(kw["timeout"], 10)

    def test_push_filters_states_and_severity(self):
        run = FakeRun()
        p = PushSink(["hook"], runner=run)
        self.assertFalse(p.deliver({"state": "NEW", "finding": W(sev="info"), "peak": 0}, NOW))
        self.assertFalse(p.deliver({"state": "STILL", "finding": W(), "peak": 1}, NOW))  # STILL only for CRIT
        self.assertTrue(p.deliver({"state": "STILL", "finding": W(sev="crit"), "peak": 2}, NOW))
        self.assertFalse(p.deliver({"state": "CLEAR", "finding": W(), "peak": 1}, NOW))  # CLEAR only for keys that were CRIT
        self.assertTrue(p.deliver({"state": "CLEAR", "finding": W(), "peak": 2}, NOW))

    def test_push_rate_limit_folds(self):
        run = FakeRun()
        p = PushSink(["hook"], max_per_hour=2, runner=run)
        for i in range(5):
            p.deliver({"state": "NEW", "finding": W(f"k{i}"), "peak": 1}, NOW + i)
        self.assertEqual(len(run.calls), 2)
        self.assertEqual(p.folded, 3)
        p.flush(NOW + 100)
        self.assertEqual(len(run.calls), 2)
        p.flush(NOW + 3601)
        self.assertEqual(run.calls[-1][1]["input"], "3 more alerts; run `runwatch status`\n")

    def test_quiet_hours_crit_only(self):
        p = PushSink(["hook"], quiet_hours="00:00-23:59 crit-only", runner=FakeRun())
        self.assertFalse(p.wants({"state": "NEW", "finding": W(), "peak": 1}, NOW))
        self.assertTrue(p.wants({"state": "NEW", "finding": W(sev="crit"), "peak": 2}, NOW))

    def test_quiet_hours_modes_case_insensitive_and_validation(self):
        from runwatch.config import Config, ConfigError
        # Bare HH:MM-HH:MM defaults to crit-only
        p_bare = PushSink(["hook"], quiet_hours="00:00-23:59", runner=FakeRun())
        self.assertFalse(p_bare.wants({"state": "NEW", "finding": W(), "peak": 1}, NOW))
        self.assertTrue(p_bare.wants({"state": "NEW", "finding": W(sev="crit"), "peak": 2}, NOW))
        # Case-insensitive CRIT-ONLY
        p_upper = PushSink(["hook"], quiet_hours="00:00-23:59 CRIT-ONLY", runner=FakeRun())
        self.assertFalse(p_upper.wants({"state": "NEW", "finding": W(), "peak": 1}, NOW))
        self.assertTrue(p_upper.wants({"state": "NEW", "finding": W(sev="crit"), "peak": 2}, NOW))
        # MUTE suppresses CRIT and CLEAR as well
        p_mute = PushSink(["hook"], quiet_hours="00:00-23:59 MUTE", runner=FakeRun())
        self.assertFalse(p_mute.wants({"state": "NEW", "finding": W(sev="crit"), "peak": 2}, NOW))
        self.assertFalse(p_mute.wants({"state": "CLEAR", "finding": W(sev="crit"), "peak": 2}, NOW))
        # OFF disables quiet hours
        p_off = PushSink(["hook"], quiet_hours="OFF", runner=FakeRun())
        self.assertTrue(p_off.wants({"state": "NEW", "finding": W(), "peak": 1}, NOW))
        # Bad specs raise ConfigError
        for bad in ("25:00-07:00 crit-only", "23:60-07:00", "overnight", "23:00-07:00 noisy"):
            with self.assertRaises(ConfigError):
                PushSink(["hook"], quiet_hours=bad, runner=FakeRun())
        # Bad [sink.push] values raise ConfigError instead of ValueError/KeyError
        for bad_cfg in (
            "[sink.push]\ncmd = /bin/true\nmax_per_hour = abc\n",
            "[sink.push]\ncmd = /bin/true\nmax_per_hour = 0\n",
            "[sink.push]\ncmd = /bin/true\nmin = bogus\n",
            "[sink.push]\ncmd = /bin/true\nstates = NEW, STILL-bogus\n",
            "[sink.push]\ncmd = /bin/true\ntype = webhook\n",
            "[sink.push]\ncmd = /bin/true\nquiet_hours = 25:00-07:00\n",
        ):
            c = Config(text=bad_cfg)
            with self.assertRaises(ConfigError) as cm:
                alerts.sinks_from_config(c, TMP / "state")
            self.assertEqual(cm.exception.code, 2)

    def test_hook_failure_is_soft_and_includes_truncated_stderr(self):
        p = PushSink(["hook"], runner=FakeRun(exc=OSError("no such file")))
        p.deliver({"state": "NEW", "finding": W(), "peak": 1}, NOW)
        self.assertIn("OSError", p.errors[0])

        def fail_runner(argv, **kw):
            class R:
                returncode = 1
                stdout = ""
                stderr = "HTTP 500 upstream " + ("x" * 200) + "\nsecond line\n"
            return R()

        p2 = PushSink(["hook"], runner=fail_runner)
        p2.deliver({"state": "NEW", "finding": W(), "peak": 1}, NOW)
        self.assertIn("push hook exited 1: HTTP 500 upstream", p2.errors[0])
        self.assertNotIn("second line", p2.errors[0])
        self.assertTrue(p2.errors[0].endswith("…"))
        self.assertLessEqual(len(p2.errors[0]), 150)

    def test_notify_passes_sentence_as_argument(self):
        run = FakeRun()
        n = alerts.NotifySink(runner=run)
        import sys
        if sys.platform != "darwin":
            self.skipTest("macOS only")
        n.deliver({"state": "NEW", "finding": W(s='a "quote" & stuff'), "peak": 1}, NOW)
        argv = run.calls[0][0]
        self.assertEqual(argv[-1], 'a "quote" & stuff')
        self.assertNotIn("quote", " ".join(argv[:-1]))


if __name__ == "__main__":
    unittest.main()

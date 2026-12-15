"""Usage goals: run-planner's goals.ini and the judges that follow a declared spend goal. Synthetic numbers only."""
import contextlib
import io
import json
import shutil
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
from helpers import NOW, TMP, FakeRun, fresh_state

import test_usage as TU
from runwatch import cli, goals
from runwatch.config import Config
from runwatch.probes import ledger as L
from runwatch.probes import usage as U
from runwatch.util import iso_utc

GOALS = TMP / "runplan-config" / "goals.ini"


def write_goals(text):
    GOALS.parent.mkdir(parents=True, exist_ok=True)
    GOALS.write_text(text, encoding="utf-8")


def section(pool="claude", mode="spend", to="100", by_h=10.0):
    by = iso_utc(NOW + by_h * 3600) if isinstance(by_h, (int, float)) else by_h
    return (f"[{pool}]\nmode = {mode}\nto = {to}\nby = {by}\nset = {iso_utc(NOW - 3600)}\n"
            f"owner_said = use it before the reset\n")


def goal(to=100.0, by_h=10.0):
    return {"mode": "spend", "to": float(to), "by": iso_utc(NOW + by_h * 3600), "by_ts": NOW + by_h * 3600,
            "set": "", "owner_said": ""}


class GoalFile(unittest.TestCase):
    def setUp(self):
        if GOALS.exists():
            GOALS.unlink()

    tearDown = setUp

    def test_active(self):
        write_goals(section("claude", to="90", by_h=5))
        g = goals.load_goals(NOW)["claude"]
        self.assertEqual((g["mode"], g["to"], g["by_ts"]), ("spend", 90.0, NOW + 5 * 3600))
        self.assertEqual(g["owner_said"], "use it before the reset")
        self.assertIs(goals.goal_for({"claude": g}, "Claude"), g)

    def test_expired_is_no_goal(self):
        write_goals(section("claude", by_h=-1))
        self.assertEqual(goals.load_goals(NOW), {})
        self.assertIsNone(goals.active(goal(by_h=1), NOW + 2 * 3600))

    def test_malformed_values_are_no_goal(self):
        bad = [section("a", mode="save"), section("b", to="0"), section("c", to="150"), section("d", to="nan"),
               section("e", to="lots"), section("f", by_h="next tuesday"), "[g]\nmode = spend\nto = 50\n",
               section("h", to="inf"), section("i", to="-5")]
        write_goals("\n".join(bad) + section("ok", to="40"))
        self.assertEqual(list(goals.load_goals(NOW)), ["ok"])

    def test_missing_or_unreadable_file_never_raises(self):
        self.assertEqual(goals.load_goals(NOW), {})
        write_goals("not an ini file at all\n=\n")
        self.assertEqual(goals.load_goals(NOW), {})
        GOALS.write_bytes(b"[claude]\nmode = spend\nto = \xff\xfe\n")
        self.assertEqual(goals.load_goals(NOW), {})
        write_goals("[claude]\nmode = spend\nmode = save\n")  # duplicate key
        self.assertEqual(goals.load_goals(NOW), {})


class UsageUnderGoal(unittest.TestCase):
    """Reserve and goal.reached, judged from each pool's own reading."""

    def st(self, left, g=None, label="weekly"):
        s = {"left": left, "credits": None, "source": "codex", "warn": "", "installed": True,
             "windows": [{"label": label, "left": left, "reset_ts": NOW + 86400}], "at": NOW, "last_ok": NOW}
        if g:
            s["goal"] = g
        return s

    def keys(self, states, **kw):
        return [f["key"] for f in U.judge(states, TU.ctx_for(**kw))]

    def test_reserve_uses_goal_floor(self):
        f = {x["key"]: x for x in U.judge({"codex": self.st(35, goal(to=60))}, TU.ctx_for())}
        self.assertEqual(sorted(f), ["goal.reached:codex", "usage.reserve:codex"])  # floor 40; 65% used is past 60
        self.assertEqual(f["usage.reserve:codex"]["facts"]["thresholds"]["reserve"][0], 40.0)
        self.assertIn("under its 40% reserve", f["usage.reserve:codex"]["sentence"])
        self.assertEqual(self.keys({"codex": self.st(45, goal(to=60))}), [])
        self.assertEqual(self.keys({"codex": self.st(14, goal(to=60))}), ["goal.reached:codex", "usage.reserve:codex"])
        self.assertEqual(self.keys({"codex": self.st(10)}), ["usage.reserve:codex"])  # no goal: the 15% reserve
        f = U.judge({"codex": self.st(1, goal(to=100))}, TU.ctx_for())
        self.assertEqual([x["key"] for x in f], [])  # to = 100: the reserve never fires

    def test_reached_from_reading(self):
        f = U.judge({"codex": self.st(10, goal(to=90))}, TU.ctx_for())  # exactly at the target, at the floor
        self.assertEqual([(x["key"], x["severity"]) for x in f], [("goal.reached:codex", "info")])
        f = U.judge({"codex": self.st(5, goal(to=90))}, TU.ctx_for())
        self.assertEqual([x["key"] for x in f], ["goal.reached:codex", "usage.reserve:codex"])
        self.assertIn("95% used", f[0]["sentence"])
        self.assertIn("90% spend goal", f[0]["sentence"])

    def test_pool_without_rate_gets_only_reached(self):
        self.assertEqual(self.keys({"codex": self.st(50, goal(to=90))}), [])

    def test_no_goal_or_expired_goal_is_identical(self):
        for left in (5, 14.9, 40, 0.0):
            plain = U.judge({"claude": self.st(left)}, TU.ctx_for())
            expired = U.judge({"claude": self.st(left, goal(by_h=-1))}, TU.ctx_for())
            self.assertEqual(plain, expired)

    def test_window5h_and_credits_unchanged(self):
        s = self.st(9, goal(to=100), label="5h")
        s["windows"][0]["reset_ts"] = NOW + 2 * 3600
        self.assertEqual(self.keys({"claude": s}), ["usage.window5h:claude"])
        s = self.st(0.0, goal(to=100))
        s["credits"] = 12500.0
        self.assertIn("usage.on_credits:codex", self.keys({"codex": s}))

    def test_summary_note(self):
        txt = U.summary({"codex": self.st(50, goal(to=100, by_h=10))}, TU.ctx_for())[0][1]
        self.assertIn("goal 100% used by", txt)
        self.assertNotIn("goal", U.summary({"codex": self.st(50)}, TU.ctx_for())[0][1])


class LedgerUnderGoal(unittest.TestCase):
    """goal.behind / goal.early / goal.reached for the log pool, from the measured last-hour burn."""

    def setUp(self):
        fresh_state()
        self.root = TMP / "claude-projects"
        shutil.rmtree(self.root, ignore_errors=True)

    def judged(self, pts_h, start_pct, g=None, minutes=60, readings=None, **kw):
        shutil.rmtree(self.root, ignore_errors=True)
        TU.write_log(self.root / "proj" / "s1.jsonl", NOW - minutes * 60, minutes, pts_h)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(NOW - minutes * 60), start_pct, L.to_dt(NOW + 100 * 3600), "claude /usage")
        a = L.assess(led, L.to_dt(NOW))
        a["pool"] = "claude"
        if g:
            a["goal"] = g
        f = L.judge(a, TU.ctx_for(readings=readings, **kw))
        return {x["key"]: x for x in f}, a

    def test_fast_burn_alarms_gone_and_early(self):
        plain, _ = self.judged(9.0, 41.0)
        self.assertIn("usage.rate:claude", plain)
        self.assertIn("usage.runout:claude", plain)
        f, a = self.judged(9.0, 41.0, goal(to=100, by_h=10))
        self.assertNotIn("usage.rate:claude", f)
        self.assertNotIn("usage.runout:claude", f)
        self.assertEqual(list(f), ["goal.early:claude"])
        self.assertEqual(f["goal.early:claude"]["severity"], "info")
        s = f["goal.early:claude"]["sentence"]
        self.assertRegex(s, r"^Claude reaches its 100% goal at .+ at \d\.\d points an hour, \d+ h \d+ m before the .+ deadline\.$")

    def test_behind(self):
        f, a = self.judged(2.0, 28.0, goal(to=100, by_h=10))
        self.assertEqual(list(f), ["goal.behind:claude"])
        x = f["goal.behind:claude"]
        self.assertEqual(x["severity"], "warn")
        self.assertRegex(x["sentence"], r"^Claude is using [12]\.\d points an hour; at that rate (4\d|5\d) points of its 100% goal "
                                        r"are unused by .+\. The goal needs 7\.\d an hour\.$")
        self.assertLessEqual(len(x["sentence"]), 160)

    def test_goal_short_threshold(self):
        f, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10))  # ~50 + 40 = 90: about 10 short
        f2, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10), cfg_text="[usage]\ngoal_short = 20\n")
        self.assertNotIn("goal.behind:claude", f2)
        f3, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10), cfg_text="[usage]\ngoal_short = 5\n")
        self.assertIn("goal.behind:claude", f3)

    def test_on_pace_is_quiet(self):
        f, _ = self.judged(5.0, 45.0, goal(to=100, by_h=10))  # ~50 now + 5 x 10 h = 100 at the deadline
        self.assertEqual(f, {})

    def test_reached_by_estimate_and_by_reading(self):
        f, _ = self.judged(3.0, 88.0, goal(to=90, by_h=10))
        self.assertEqual(list(f), ["goal.reached:claude"])
        reading = {"usage": {"claude": {"left": 5.0, "windows": [{"label": "weekly", "left": 5.0, "reset_ts": NOW + 9}], "at": NOW}}}
        f, _ = self.judged(3.0, 88.0, goal(to=90, by_h=10), readings=reading)
        self.assertEqual(f, {})  # the usage probe reports it from the reading; no duplicate here

    def test_no_measured_rate_no_projection(self):
        f, a = self.judged(2.0, 10.0, goal(to=100, by_h=10), minutes=10)
        self.assertIsNone(a["rate_pts_h"])
        self.assertEqual(f, {})

    def test_no_goal_identical(self):
        for pts, pct in ((9.0, 41.0), (2.0, 28.0), (5.0, 45.0)):
            plain, _ = self.judged(pts, pct)
            expired, _ = self.judged(pts, pct, goal(by_h=-1))
            self.assertEqual(plain, expired)

    def test_read_ledger_attaches_goal(self):
        TU.write_log(self.root / "proj" / "s1.jsonl", NOW - 3600, 60, 2.0)
        write_goals(section("claude", to="80", by_h=4))
        try:
            ctx = TU.ctx_for(cfg_text=f"[usage]\nclaude_logs = {self.root}\n")
            a = L.read_ledger(ctx)
            self.assertEqual(a["goal"]["to"], 80.0)
        finally:
            GOALS.unlink()


class ConfigAndStatus(unittest.TestCase):
    def test_config_keys_accepted(self):
        self.assertEqual(Config(text="[usage]\ngoal_short = 5\ngoal_early = 45\n").validate(), [])
        self.assertEqual(Config(text="").num("usage", "goal_short"), 10.0)
        self.assertEqual(Config(text="").num("usage", "goal_early"), 30.0)

    def test_status_json_carries_goal(self):
        fresh_state()
        by = iso_utc(time.time() + 6 * 3600)  # status runs at the real time
        write_goals(section("claude", to="100", by_h=by))
        states = {"claude": {"left": 60.0, "credits": None, "source": "claude", "warn": "", "installed": True,
                             "windows": [{"label": "week", "left": 60.0, "reset": "resets in 2d 3h"}]},
                  "codex": {"left": 70.0, "credits": None, "source": "codex", "warn": "", "installed": True, "windows": []}}
        run = FakeRun({"/usr/bin/runplan usage": json.dumps(states)})
        cfg = TMP / "config" / "watch.ini"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("[usage]\ncodex_logs = /nonexistent\nclaude_logs = /nonexistent\n", encoding="utf-8")
        try:
            with mock.patch("subprocess.run", run), mock.patch("shutil.which", lambda b: f"/usr/bin/{b}"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    cli.main(["status", "--json", "--only", "usage", "--config", str(cfg)])
                rep = json.loads(out.getvalue())
                g = rep["readings"]["usage"]["claude"]["goal"]
                self.assertEqual((g["mode"], g["to"], g["by"]), ("spend", 100.0, by))
                self.assertNotIn("goal", rep["readings"]["usage"]["codex"])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    cli.main(["status", "--only", "usage", "--config", str(cfg)])
                self.assertIn("goal 100% used by", out.getvalue())
        finally:
            GOALS.unlink()


if __name__ == "__main__":
    unittest.main()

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
from runwatch.alerts import Deduper, finding
from runwatch.config import Config
from runwatch.probes import ledger as L
from runwatch.probes import usage as U
from runwatch.util import iso_utc

GOALS = TMP / "runplan-config" / "goals.ini"


def write_goals(text):
    GOALS.parent.mkdir(parents=True, exist_ok=True)
    GOALS.write_text(text, encoding="utf-8")


def section(pool="claude", mode="spend", to="100", by_h=10.0, set_h=-1.0):
    by = iso_utc(NOW + by_h * 3600) if isinstance(by_h, (int, float)) else by_h
    return (f"[{pool}]\nmode = {mode}\nto = {to}\nby = {by}\nset = {iso_utc(NOW + set_h * 3600)}\n"
            f"owner_said = use it before the reset\n")


def goal(to=100.0, by_h=10.0, set_h=None, **verdict):
    g = {"mode": "spend", "to": float(to), "by": iso_utc(NOW + by_h * 3600), "by_ts": NOW + by_h * 3600,
         "set": iso_utc(NOW + set_h * 3600) if set_h is not None else "", "owner_said": ""}
    if verdict:
        g.update({k: None for k in goals.VERDICT_KEYS}, verdict="runplan", **verdict)
    return g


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
        self.assertIs(goals.goal_for({"claude": g}, "claude"), g)
        self.assertIsNone(goals.goal_for({"claude": g}, "Claude"))  # exact names, as run-planner

    def test_missing_to_means_100_and_default_section_does_not_leak(self):
        by = iso_utc(NOW + 3600)
        write_goals(f"[DEFAULT]\nmode = spend\nto = 50\nby = {by}\n\n[claude]\nmode = spend\nby = {by}\n\n[codex]\nowner_said = x\n")
        g = goals.load_goals(NOW)
        self.assertEqual(g["claude"]["to"], 100.0)
        self.assertNotIn("codex", g)  # [DEFAULT] is an ordinary section for run-planner, so it gives codex nothing
        self.assertEqual(g["DEFAULT"]["to"], 50.0)

    def test_expired_is_no_goal(self):
        write_goals(section("claude", by_h=-1))
        self.assertEqual(goals.load_goals(NOW), {})
        self.assertIsNone(goals.active(goal(by_h=1), NOW + 2 * 3600))

    def test_malformed_values_are_no_goal(self):
        bad = [section("a", mode="save"), section("b", to="0"), section("c", to="150"), section("d", to="nan"),
               section("e", to="lots"), section("f", by_h="next tuesday"), "[g]\nmode = spend\nto = 50\n",
               section("h", to="inf"), section("i", to="-5"), section("j", to="90%")]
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

    def test_reserve_is_min_of_reserve_and_goal_floor(self):
        self.assertEqual(self.keys({"codex": self.st(45, goal(to=50))}), ["goal.reached:codex"])  # keep min(15, 50) = 15: no reserve WARN
        self.assertEqual(self.keys({"codex": self.st(35, goal(to=60))}), ["goal.reached:codex"])
        f = {x["key"]: x for x in U.judge({"codex": self.st(10, goal(to=60))}, TU.ctx_for())}
        self.assertEqual(sorted(f), ["goal.reached:codex", "usage.reserve:codex"])
        self.assertEqual(f["usage.reserve:codex"]["facts"]["thresholds"]["reserve"][0], 15.0)
        f = {x["key"]: x for x in U.judge({"codex": self.st(8, goal(to=95))}, TU.ctx_for())}
        self.assertEqual(sorted(f), [])  # keep min(15, 5) = 5; 8 left is above it, 92% used is under 95
        f = {x["key"]: x for x in U.judge({"codex": self.st(4, goal(to=95))}, TU.ctx_for())}
        self.assertIn("under its 5% reserve", f["usage.reserve:codex"]["sentence"])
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

    def test_behind_fallback_is_info(self):
        f, a = self.judged(2.0, 28.0, goal(to=100, by_h=10))
        self.assertEqual(list(f), ["goal.behind:claude"])
        x = f["goal.behind:claude"]
        self.assertEqual(x["severity"], "info")  # this machine's logs only: never a WARN
        self.assertTrue(any("this machine's logs only" in n for n in x["facts"]["notes"]))
        self.assertRegex(x["sentence"], r"^Claude is using [12]\.\d points an hour; at that rate (4\d|5\d) points of its 100% goal "
                                        r"are unused by .+\. The goal needs 7\.\d an hour\.$")
        self.assertLessEqual(len(x["sentence"]), 160)

    def test_goal_short_threshold(self):
        f, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10))  # ~50 + 40 = 90: about 10 short
        f2, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10), cfg_text="[usage]\ngoal_short = 20\n")
        self.assertNotIn("goal.behind:claude", f2)
        f3, _ = self.judged(4.0, 46.0, goal(to=100, by_h=10), cfg_text="[usage]\ngoal_short = 5\n")
        self.assertIn("goal.behind:claude", f3)

    def test_fallback_waits_an_hour_after_set(self):
        f, _ = self.judged(2.0, 28.0, goal(to=100, by_h=10, set_h=-0.25))  # declared 15 min ago: the grace
        self.assertEqual(f, {})
        f, _ = self.judged(2.0, 28.0, goal(to=100, by_h=10, set_h=-0.6))  # past the grace, but the last hour of
        self.assertEqual(f, {})                                            # logs reaches back before the goal
        f, _ = self.judged(2.0, 28.0, goal(to=100, by_h=10, set_h=-1))  # an hour old: the rate is all the sprint's
        self.assertEqual((list(f), f["goal.behind:claude"]["severity"]), (["goal.behind:claude"], "info"))
        f, _ = self.judged(2.0, 28.0, goal(to=100, by_h=10, set_h=-1.2), cfg_text="[usage]\ngoal_grace = 90\n")
        self.assertEqual(f, {})  # a grace longer than the hour still holds it
        for bad_set in ("sometime", iso_utc(NOW + 600)):  # an unreadable or future set holds nothing, as before
            g = goal(to=100, by_h=10)
            g["set"] = bad_set
            self.assertIn("goal.behind:claude", self.judged(2.0, 28.0, g)[0])

    def test_fallback_holds_the_reviewed_case(self):
        # Lanes start 5 min after the goal at 6 points an hour. 31 min in, the last hour of logs (one earlier message
        # makes it a full hour) holds 26 min of that burn: ~2.6 an hour, ~34 of 60 points unused. Not raised.
        shutil.rmtree(self.root, ignore_errors=True)
        TU.write_log(self.root / "proj" / "s0.jsonl", NOW - 65 * 60, 1, 0.1)
        TU.write_log(self.root / "proj" / "s1.jsonl", NOW - 26 * 60, 26, 6.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(NOW - 65 * 60), 37.4, L.to_dt(NOW + 100 * 3600), "claude /usage")
        a = L.assess(led, L.to_dt(NOW))
        a["pool"] = "claude"
        self.assertAlmostEqual(a["rate_pts_h"], 2.6, places=1)
        a["goal"] = goal(to=100, by_h=10, set_h=-31 / 60)
        self.assertEqual(L.judge(a, TU.ctx_for()), [])
        a["goal"] = goal(to=100, by_h=10)  # the same burn with no set time: it would have been raised
        f = L.judge(a, TU.ctx_for())
        self.assertEqual([x["key"] for x in f], ["goal.behind:claude"])
        self.assertIn("34 points", f[0]["sentence"])

    def test_planner_verdict_is_the_one_judge(self):
        g = goal(to=100, by_h=10, status="behind", rate_hr=1.0, rate_span_s=7200, unused=50.0, needed_hr=6.0, to_spend=60.0)
        reading = {"usage": {"claude": {"left": 40.0, "windows": [], "at": NOW, "goal": g}}}
        f, _ = self.judged(9.0, 41.0, g, readings=reading)
        self.assertEqual(f, {})  # no ledger goal findings, and still no usage.rate / usage.runout

    def test_unknown_verdict_lets_the_fallback_judge(self):
        g = goal(to=100, by_h=10, status="unknown", needed_hr=6.0, to_spend=60.0)  # run-planner has no burn yet
        reading = {"usage": {"claude": {"left": 40.0, "windows": [], "at": NOW, "goal": g}}}
        self.assertEqual(U.judge(reading["usage"], TU.ctx_for()), [])  # the verdict path has nothing to say ...
        f, _ = self.judged(2.0, 28.0, g, readings=reading)  # ... so the log ledger judges, as without run-planner
        self.assertEqual([(k, x["severity"]) for k, x in f.items()], [("goal.behind:claude", "info")])
        self.assertTrue(any("or an unknown one" in n for n in f["goal.behind:claude"]["facts"]["notes"]))
        f, _ = self.judged(9.0, 41.0, g, readings=reading)
        self.assertEqual(list(f), ["goal.early:claude"])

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


class PlannerVerdict(unittest.TestCase):
    """Findings from run-planner's verdict, for any pool with a goal (here not the log pool)."""

    def st(self, left, g):
        return {"left": left, "credits": None, "source": "codex", "warn": "", "installed": True, "via": "runplan",
                "windows": [{"label": "weekly", "left": left, "reset_ts": NOW + 86400}], "at": NOW, "last_ok": NOW, "goal": g}

    def judge(self, left, g, **kw):
        return {x["key"]: x for x in U.judge({"codex": self.st(left, g)}, TU.ctx_for(**kw))}

    def test_behind_warns_past_goal_short(self):
        f = self.judge(60, goal(to=100, by_h=10, status="behind", rate_hr=2.0, rate_span_s=5400, unused=40.0, needed_hr=6.0, to_spend=60.0))
        x = f["goal.behind:codex"]
        self.assertEqual((list(f), x["severity"]), (["goal.behind:codex"], "warn"))
        self.assertRegex(x["sentence"], r"^Codex is using 2\.0 points an hour; at that rate 40 points of its 100% goal are unused by .+\. "
                                        r"The goal needs 6\.0 an hour\.$")
        self.assertIn("run-planner", x["facts"]["inputs"]["burn"])
        self.assertIn("1 h 30 m", x["facts"]["inputs"]["burn"])
        self.assertEqual(x["retire_at"], NOW + 10 * 3600)
        small = goal(to=100, by_h=10, status="behind", rate_hr=5.0, rate_span_s=5400, unused=8.0, needed_hr=6.0, to_spend=60.0)
        self.assertEqual(self.judge(60, small), {})  # under goal_short: the planner says behind, the watcher stays quiet

    def test_grace_period(self):
        # a 10-minute span: measured after the goal was set, so only the grace can hold these
        mk = lambda set_h: goal(to=100, by_h=10, set_h=set_h, status="behind", rate_hr=0.0, rate_span_s=600,  # noqa: E731
                                unused=60.0, needed_hr=6.0, to_spend=60.0)
        self.assertEqual(self.judge(60, mk(-0.2)), {})
        self.assertIn("goal.behind:codex", self.judge(60, mk(-0.6)))
        self.assertEqual(self.judge(60, mk(-0.6), cfg_text="[usage]\ngoal_grace = 60\n"), {})
        g = mk(None)
        g["set"] = "sometime"
        self.assertIn("goal.behind:codex", self.judge(60, g))  # an unreadable set: no grace

    def test_behind_waits_for_a_burn_measured_after_set(self):
        # Lanes start 5 min after the goal at 6 points an hour. 31 min in, run-planner's burn spans the last hour,
        # half of it idle time from before the goal: ~2.6 an hour, ~34 of 60 points unused. Past the grace, held.
        mk = lambda set_min, span_min: goal(  # noqa: E731
            to=100, by_h=10, set_h=None if set_min is None else set_min / 60, status="behind", rate_hr=2.6,
            rate_span_s=None if span_min is None else span_min * 60, unused=34.0, needed_hr=6.0, to_spend=60.0)
        self.assertEqual(self.judge(60, mk(-31, 60)), {})  # the span starts 29 min before set
        self.assertEqual(self.judge(60, mk(-59, 60)), {})  # ... 1 min before set
        x = self.judge(60, mk(-60, 60))["goal.behind:codex"]  # starts at set: every minute of it is the sprint's
        self.assertEqual(x["severity"], "warn")
        self.assertIn("goal.behind:codex", self.judge(60, mk(-31, 25)))  # a span inside the goal, past the grace
        self.assertEqual(self.judge(60, mk(-31, None)), {})  # no span given: an hour assumed (its least look-back)
        self.assertIn("goal.behind:codex", self.judge(60, mk(-61, None)))
        for bad_set in ("sometime", iso_utc(NOW + 600)):  # an unreadable or future set holds nothing, as before
            g = mk(None, 60)
            g["set"] = bad_set
            self.assertIn("goal.behind:codex", self.judge(60, g))

    def test_unknown_verdict_is_no_verdict(self):
        unknown = dict(status="unknown", needed_hr=6.0, to_spend=60.0)  # run-planner has no burn yet
        self.assertFalse(goals.judged_by_planner(goal(to=100, by_h=10, **unknown)))
        self.assertTrue(goals.judged_by_planner(goal(to=100, by_h=10, status="on pace", rate_hr=6.0, rate_span_s=3600)))
        self.assertEqual(self.judge(60, goal(to=100, by_h=10, **unknown)), {})
        # with no verdict to go on, the pool's own reading still reports a reached target (as without run-planner)
        f = self.judge(10, goal(to=90, by_h=10, **unknown))
        self.assertEqual(list(f), ["goal.reached:codex"])
        self.assertIn("plan reading", f["goal.reached:codex"]["facts"]["inputs"]["used"])

    def test_early_and_reached_and_on_pace(self):
        f = self.judge(60, goal(to=100, by_h=10, status="early", rate_hr=12.0, rate_span_s=3600, early_s=5 * 3600, needed_hr=6.0, to_spend=60.0))
        x = f["goal.early:codex"]
        self.assertEqual(x["severity"], "info")
        self.assertRegex(x["sentence"], r"^Codex reaches its 100% goal at .+ at 12\.0 points an hour, 5 h before the .+ deadline\.$")
        f = self.judge(60, goal(to=100, by_h=10, status="early", rate_hr=6.3, rate_span_s=3600, early_s=20 * 60, needed_hr=6.0, to_spend=60.0))
        self.assertEqual(f, {})  # under goal_early
        f = self.judge(8, goal(to=95, by_h=10, status="reached", to_spend=0.0))
        self.assertEqual(list(f), ["goal.reached:codex"])
        self.assertIn("92% used", f["goal.reached:codex"]["sentence"])
        self.assertEqual(self.judge(60, goal(to=100, by_h=10, status="on pace", rate_hr=6.0, rate_span_s=3600, needed_hr=6.0)), {})
        self.assertEqual(self.judge(60, goal(to=100, by_h=10, status="unknown", needed_hr=6.0)), {})

    def test_deadline_retires_quietly(self):
        d = Deduper()
        g = goal(to=100, by_h=1, status="behind", rate_hr=1.0, rate_span_s=3600, unused=40.0, needed_hr=41.0, to_spend=41.0)
        found = list(U.judge({"codex": self.st(59, g)}, TU.ctx_for()))
        self.assertEqual([e["state"] for e in d.process(found, NOW)], ["NEW"])
        later = NOW + 3600 + 60
        self.assertEqual(d.process([], later) + d.process([], later + 60), [])  # past the deadline: no "back under the line"
        self.assertNotIn("goal.behind:codex", d.active)
        d = Deduper()
        d.process(found, NOW)
        ev = d.process([], NOW + 60) + d.process([], NOW + 120)
        self.assertEqual([e["state"] for e in ev], ["CLEAR"])  # before the deadline it clears as usual

    def test_a_finding_past_its_deadline_is_dropped(self):
        stale = {**finding("goal.behind:codex", "warn", "Codex is behind its goal."), "retire_at": 4500.0}
        d = Deduper()
        self.assertEqual([e["state"] for e in d.process([stale], 1000.0)], ["NEW"])
        self.assertEqual(d.process([stale], 4600.0), [])  # still carried after the deadline: no STILL reminder
        self.assertEqual(d.process([stale], 4660.0), [])  # and the key retires without a CLEAR
        self.assertNotIn("goal.behind:codex", d.active)
        self.assertEqual(Deduper().process([stale], 4500.0), [])  # at or past its deadline it is never presented
        later = dict(stale, retire_at=4700.0)
        d = Deduper()
        self.assertEqual([e["state"] for e in d.process([later], 1000.0) + d.process([later], 4600.0)],
                         ["NEW", "STILL"])  # before the deadline reminders are as usual
        plain = finding("host.disk", "warn", "Disk is low.")  # no retire_at: untouched
        d = Deduper()
        self.assertEqual([e["state"] for e in d.process([plain], 1000.0) + d.process([plain], 4600.0)], ["NEW", "STILL"])


class ReadUsagePlannerShape(unittest.TestCase):
    """read_usage with runplan 0.3.0's JSON: a goal object with a verdict, goal null, windows with reset_ts."""

    def setUp(self):
        fresh_state()
        if GOALS.exists():
            GOALS.unlink()

    tearDown = setUp

    def read(self, states):
        ctx = TU.ctx_for(cfg_text="[usage]\ncodex_logs = /nonexistent\n")
        ctx["runner"] = FakeRun({"/usr/bin/runplan usage": json.dumps(states)})
        return U.read_usage(ctx)

    def test_verdict_kept_when_goal_matches(self):
        # set 2 h ago: the planner's 90-minute span below starts after it, so goal.behind is not held
        write_goals(section("codex", to="100", by_h=10, set_h=-2) + section("claude", to="80", by_h=10))
        pg = {"mode": "spend", "to": 100.0, "by": iso_utc(NOW + 36000), "by_ts": NOW + 36000, "by_text": "22:00", "set": "", "owner_said": "",
              "status": "behind", "to_spend": 60.0, "needed_hr": 6.0, "rate_hr": 2.0, "rate_span_s": 5400, "unused": 40.0, "early_s": None}
        other = dict(pg, to=90.0)  # the planner judged a different goal: its verdict is not used
        states = {"codex": {"left": 60.0, "credits": None, "source": "codex", "warn": "", "installed": True, "goal": pg,
                            "windows": [{"label": "weekly", "left": 60.0, "reset": "resets 4pm", "reset_ts": NOW + 5000}]},
                  "claude": {"left": 50.0, "credits": None, "source": "claude", "warn": "", "installed": True, "goal": other,
                             "windows": [{"label": "week", "left": 50.0, "reset": "resets in 2d 3h", "reset_ts": NOW - 10}]},
                  "gemini": {"left": 70.0, "credits": None, "source": "agy", "warn": "", "installed": True, "goal": None, "windows": []}}
        st = self.read(states)
        self.assertEqual(st["codex"]["goal"]["verdict"], "runplan")
        self.assertEqual(st["codex"]["goal"]["status"], "behind")
        self.assertNotIn("verdict", st["claude"]["goal"])
        self.assertEqual(st["claude"]["goal"]["to"], 80.0)
        self.assertNotIn("goal", st["gemini"])
        self.assertEqual(st["codex"]["windows"][0]["reset_ts"], NOW + 5000)  # the planner's own reset kept
        self.assertEqual(st["claude"]["windows"][0]["reset_ts"], NOW + 2 * 86400 + 3 * 3600)  # past: re-parsed
        keys = [f["key"] for f in U.judge(st, TU.ctx_for())]
        self.assertIn("goal.behind:codex", keys)
        self.assertFalse([k for k in keys if k.startswith("goal.") and k.endswith(":claude")])

    def test_planner_goal_without_file_is_ignored(self):
        pg = {"mode": "spend", "to": 100.0, "by_ts": NOW + 36000, "status": "behind", "unused": 40.0, "rate_hr": 1.0, "needed_hr": 6.0}
        st = self.read({"codex": {"left": 60.0, "installed": True, "goal": pg, "windows": []}})
        self.assertNotIn("goal", st["codex"])


class ConfigAndStatus(unittest.TestCase):
    def test_config_keys_accepted(self):
        self.assertEqual(Config(text="[usage]\ngoal_short = 5\ngoal_early = 45\ngoal_grace = 0\n").validate(), [])
        self.assertEqual(Config(text="").num("usage", "goal_grace"), 30.0)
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

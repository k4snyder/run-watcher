import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from helpers import FIX, NOW, TMP, FakeRun, fresh_state

from runwatch import runs
from runwatch.config import Config
from runwatch.probes import ledger as L
from runwatch.probes import usage as U
from runwatch.util import parse_reset

UTC = dt.timezone.utc
UPP = 6.9e6


def ctx_for(now=NOW, runs_=(), readings=None, active=True, cfg_text="", pools=None):
    cfg = Config(text=cfg_text)
    return {"cfg": cfg, "now": now, "runs": list(runs_), "run": None, "active": active,
            "pools": pools or {"claude": {"probe": "claude", "type": "", "windows": [], "reserve": 15.0, "min_credits": None},
                               "codex": {"probe": "codex", "type": "", "windows": [], "reserve": 15.0, "min_credits": 5000.0}},
            "pools_src": "test", "brake_dir": TMP / "state" / "brake", "state": {}, "readings": readings or {},
            "runner": FakeRun(), "which": lambda b: f"/usr/bin/{b}", "fresh": True}


def write_log(path, start_ts, minutes, pts_h, step_min=2, model="claude-opus", ctx_tokens=0, prefix="m"):
    """A synthetic Claude Code transcript burning pts_h plan points an hour (at the default calibration)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    per_msg = pts_h * UPP / 60 * step_min
    with open(path, "a", encoding="utf-8") as f:
        for i in range(0, minutes, step_min):
            t = dt.datetime.fromtimestamp(start_ts + i * 60, UTC).isoformat().replace("+00:00", "Z")
            u = {"input_tokens": 0, "output_tokens": int(per_msg / 5 - ctx_tokens * 0.1 / 5), "cache_read_input_tokens": ctx_tokens}
            f.write(json.dumps({"timestamp": t, "message": {"id": f"{prefix}{path.stem}{i}", "model": model, "usage": u}}) + "\n")


class CodexWindows(unittest.TestCase):
    def test_weekly_only_in_primary_slot(self):
        raw = {"primary": {"windowDurationMins": 10080, "usedPercent": 12, "resetsAt": 100},
               "secondary": None}
        reading = U.parse_codex_limits({"rateLimits": raw})
        self.assertEqual(reading["windows"], {"weekly": 88.0})
        self.assertEqual(reading["details"]["weekly"][0]["reset"], 100)

    def test_reversed_duplicate_and_unknown_durations(self):
        raw = {"primary": {"windowDurationMins": 10080, "usedPercent": 15},
               "secondary": {"windowDurationMins": 300, "usedPercent": 45}}
        self.assertEqual(U.parse_codex_limits({"rateLimits": raw})["windows"], {"5h": 55, "weekly": 85})
        raw["secondary"]["windowDurationMins"] = 10080
        both = U.parse_codex_limits({"rateLimits": raw})
        self.assertEqual(both["windows"], {"weekly": 55})
        self.assertEqual(len(both["details"]["weekly"]), 2)
        for duration in (None, 1440):
            limit = {"usedPercent": 5, "windowDurationMins": duration}
            result = U.parse_codex_limits({"rateLimits": {"primary": limit}})
            self.assertEqual(list(result["windows"].values()), [95])
            self.assertFalse({"5h", "weekly"}.intersection(result["windows"]))

    def test_log_duration_and_missing_weekly_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "rollout-sample.jsonl"
            for minutes, expected in ((10080, 23), (300, None), (1440, None), (None, None)):
                window = {"used_percent": 23, "window_minutes": minutes}
                event = {"timestamp": dt.datetime.fromtimestamp(NOW, UTC).isoformat(),
                         "payload": {"rate_limits": {"primary": window}}}
                log.write_text(json.dumps(event) + "\n", encoding="utf-8")
                os.utime(log, (NOW, NOW))
                state = U.codex_log_reading(tmp, NOW)
                weekly = U.pool_used(state, "weekly")
                self.assertEqual(weekly and weekly["used"], expected)
                self.assertEqual(U.pool_used(state, "5h") is not None, minutes == 300)
        self.assertEqual(U.pool_used({"windows": [], "left": 42})["used"], 58)


class Parsers(unittest.TestCase):
    def test_claude(self):
        r = U.parse_claude_usage((FIX / "usage" / "claude_usage.txt").read_text(encoding="utf-8"))
        self.assertEqual(r["windows"], {"all models": 79.0, "Sonnet": 92.0})

    def test_agy_and_codex(self):
        a = U.parse_agy_usage(json.loads((FIX / "usage" / "agy_usage.json").read_text(encoding="utf-8")))
        self.assertIn("Gemini Models", a["windows"])
        c = U.parse_codex_limits(json.loads((FIX / "usage" / "codex_limits.json").read_text(encoding="utf-8")))
        self.assertEqual(c["windows"]["weekly"], 0.0)
        self.assertEqual(c["credits"], 12500.0)
        self.assertIn("credits", c["note"])

    def test_reset_text(self):
        self.assertEqual(parse_reset("resets in 5h 9m", NOW), NOW + 5 * 3600 + 9 * 60)
        utc = parse_reset("resets Dec 13 at 10pm (UTC)", NOW)
        self.assertEqual(dt.datetime.fromtimestamp(utc, UTC).strftime("%m-%d %H:%M"), "12-13 22:00")
        self.assertEqual(parse_reset(1796757534, NOW), 1796757534)
        self.assertIsNone(parse_reset("someday", NOW))


class Readings(unittest.TestCase):
    def setUp(self):
        fresh_state()
        shutil.rmtree(TMP / "cache", ignore_errors=True)

    def test_vendored_probes_through_injected_runner(self):
        claude_json = json.dumps({"result": (FIX / "usage" / "claude_usage.txt").read_text(encoding="utf-8")})
        run = FakeRun({"/usr/bin/claude -p": claude_json, "/usr/bin/agy usage": (FIX / "usage" / "agy_usage.json").read_text()})
        ctx = ctx_for(pools={"claude": {"probe": "claude", "type": "", "windows": ["all models"], "reserve": 15.0, "min_credits": None},
                             "gemini": {"probe": "agy", "type": "", "windows": [], "reserve": 15.0, "min_credits": None}},
                      cfg_text="[watch]\nrun_planner = off\n[usage]\ncodex_logs = /nonexistent\n")
        ctx["runner"] = run
        st = U.read_usage(ctx)
        self.assertEqual(st["claude"]["left"], 79.0)
        self.assertEqual(U.pool_used(st["claude"], "weekly")["used"], 21.0)
        self.assertIsNotNone(st["claude"]["windows"][0]["reset_ts"])
        self.assertIn("gemini", st)
        # cached: a second read within 5 minutes runs nothing
        ctx["fresh"] = False
        n = len(run.calls)
        U.read_usage(ctx)
        self.assertEqual(len(run.calls), n)

    def test_probe_claude_flags_cwd_and_strips_herdr_env(self):
        claude_json = json.dumps({"result": (FIX / "usage" / "claude_usage.txt").read_text(encoding="utf-8")})
        run = FakeRun({"/usr/bin/claude -p": claude_json})
        ctx = ctx_for()
        ctx["runner"] = run
        with mock.patch.dict(os.environ, {"HERDR_SESSION": "s1", "HERDR_PANE_ID": "p1", "CLAUDECODE": "1", "KEEP_ME": "ok"}):
            res = U.probe_claude(ctx)
        self.assertEqual(res["windows"]["all models"], 79.0)
        argv, kw = run.calls[0]
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(kw["cwd"], tempfile.gettempdir())
        self.assertNotIn("HERDR_SESSION", kw["env"])
        self.assertNotIn("HERDR_PANE_ID", kw["env"])
        self.assertNotIn("CLAUDECODE", kw["env"])
        self.assertEqual(kw["env"].get("KEEP_ME"), "ok")

    def test_summary_manual_unset_and_aliased_pool_dedupe(self):
        pools = {
            "claude": {"probe": "claude", "type": "", "windows": ["all models"], "reserve": 15.0, "min_credits": None},
            "claude-extra": {"probe": "claude", "type": "", "windows": ["all models", "Sonnet"], "reserve": 15.0, "min_credits": None},
            "claude-alias": {"probe": "claude", "type": "", "windows": ["all models"], "reserve": 15.0, "min_credits": None},
            "grok": {"probe": "manual", "type": "", "windows": [], "reserve": 15.0, "min_credits": None},
        }
        rst = NOW + 3 * 86400
        states = {
            "claude": {"left": 26.0, "source": "claude", "installed": True,
                       "windows": [{"label": "week", "left": 26.0, "reset_ts": rst}]},
            "claude-extra": {"left": 26.0, "source": "claude", "installed": True,
                             "windows": [{"label": "all models week", "left": 26.0, "reset_ts": rst},
                                         {"label": "Sonnet week", "left": 57.0, "reset_ts": rst}]},
            "claude-alias": {"left": 26.0, "source": "claude", "installed": True,
                             "windows": [{"label": "week", "left": 26.0, "reset_ts": rst}]},
            "grok": {"left": None, "source": "manual", "warn": "no budget set (runplan budget grok <percent>)",
                     "installed": True, "windows": []},
        }
        out = U.summary(states, ctx_for(pools=pools))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0][0], "usage")
        line = out[0][1]
        self.assertIn("grok manual (unset)", line)
        self.assertNotIn("grok unknown", line)
        self.assertEqual(line.count("26% left"), 1)
        self.assertIn("claude-extra Sonnet week 57% left", line)
        self.assertIn("claude-alias (same as claude)", line)

    def test_runplan_first(self):
        states = {"claude": {"left": 60.0, "credits": None, "source": "claude", "warn": "", "installed": True,
                             "windows": [{"label": "week", "left": 60.0, "reset": "resets in 2d 3h"}]}}
        ctx = ctx_for(cfg_text="[usage]\ncodex_logs = /nonexistent\n")
        ctx["runner"] = FakeRun({"/usr/bin/runplan usage": json.dumps(states)})
        st = U.read_usage(ctx)
        self.assertEqual(st["claude"]["via"], "runplan")
        self.assertEqual(st["claude"]["windows"][0]["reset_ts"], NOW + 2 * 86400 + 3 * 3600)

    def test_failed_probe_fails_soft(self):
        ctx = ctx_for(cfg_text="[watch]\nrun_planner = off\n[usage]\ncodex_logs = /nonexistent\n",
                      pools={"claude": {"probe": "claude", "type": "", "windows": [], "reserve": 15.0, "min_credits": None}})
        ctx["runner"] = FakeRun(exc=OSError("boom"))
        st = U.read_usage(ctx)
        self.assertIn("usage check failed", st["claude"]["warn"])
        f = U.judge(st, ctx)
        self.assertEqual([x["key"] for x in f], ["probe.failed:usage.claude"])

    def test_codex_session_log_is_a_free_reading(self):
        snap = U.codex_log_reading(str(FIX / "usage" / "codex-sessions"), NOW, within_s=10 ** 9)
        self.assertEqual(snap["left"], 30.0)
        self.assertEqual([w["label"] for w in snap["windows"]], ["5h", "weekly"])
        states = {"codex": {"left": None, "warn": "usage check failed: x", "installed": True, "windows": [], "at": None}}
        ctx = ctx_for(cfg_text=f"[usage]\ncodex_logs = {FIX / 'usage' / 'codex-sessions'}\n")
        import os
        os.utime(next((FIX / "usage" / "codex-sessions").rglob("*.jsonl")), (NOW, NOW))
        U._merge_codex_log(states, ctx)
        self.assertEqual(states["codex"]["source"], "codex session log")
        self.assertEqual(states["codex"]["left"], 30.0)


class UsageJudges(unittest.TestCase):
    def st(self, left, label="weekly", reset_ts=None, **kw):
        return {"left": left, "credits": kw.get("credits"), "source": "claude", "warn": kw.get("warn", ""), "installed": True,
                "windows": [{"label": label, "left": left, "reset_ts": reset_ts}], "at": NOW, "last_ok": kw.get("last_ok", NOW)}

    def keys(self, states, **kw):
        return [f["key"] for f in U.judge(states, ctx_for(**kw))]

    def test_odd_credits_do_not_crash(self):
        st = self.st(0, credits="lots")
        st["windows"] = [{"label": "weekly", "left": 0.0, "reset_ts": None}]
        U.judge({"codex": st}, ctx_for())
        self.assertEqual(U.fmt_credits("lots"), "unknown")
        self.assertEqual(U.fmt_credits(35126.0), "35,126")

    def test_manual_pool_without_windows_gets_reserve(self):
        st = self.st(10)
        st["windows"] = []
        self.assertIn("usage.reserve:claude", self.keys({"claude": st}))

    def test_weekly_prefers_all_models_window(self):
        st = {"windows": [{"label": "Sonnet only", "left": 10.0, "reset_ts": NOW + 9}, {"label": "all models", "left": 60.0, "reset_ts": NOW + 9}], "left": 10.0,
              "at": NOW}
        self.assertEqual(U.pool_used(st, "weekly")["used"], 40.0)

    def test_reserve_below_at_above(self):
        self.assertEqual(self.keys({"claude": self.st(14.9)}), ["usage.reserve:claude"])
        self.assertEqual(self.keys({"claude": self.st(15.0)}), [])
        self.assertEqual(self.keys({"claude": self.st(40)}), [])

    def test_window5h(self):
        self.assertEqual(self.keys({"claude": self.st(9, "5h", NOW + 2 * 3600)}), ["usage.reserve:claude", "usage.window5h:claude"])
        self.assertNotIn("usage.window5h:claude", self.keys({"claude": self.st(9, "5h", NOW + 50 * 60)}))
        self.assertNotIn("usage.window5h:claude", self.keys({"claude": self.st(10, "5h", NOW + 2 * 3600)}))

    def test_on_credits(self):
        st = self.st(0.0, credits=12500.0)
        f = U.judge({"codex": st}, ctx_for())
        self.assertEqual([(x["key"], x["severity"]) for x in f], [("usage.on_credits:codex", "info")])
        st = self.st(0.0, credits=4000.0)
        self.assertEqual(U.judge({"codex": st}, ctx_for())[0]["severity"], "warn")

    def test_stale_only_during_a_run_with_a_budget(self):
        run = {"name": "n", "budgets": {"claude": {"start": 8.0, "target": 28.0, "window": "weekly"}}, "until_ts": NOW + 3600}
        watch_only = {"name": "w", "budgets": {}, "until_ts": NOW + 3600}
        old = self.st(50, last_ok=NOW - 121 * 60)
        self.assertEqual(self.keys({"claude": old}, runs_=[run]), ["usage.stale:claude"])
        self.assertEqual(self.keys({"claude": old}, runs_=[watch_only, run]), ["usage.stale:claude"])
        # A watch-only run has no budget that needs readings: open alone, it never makes an old reading an alarm.
        self.assertEqual(self.keys({"claude": old}, runs_=[watch_only]), [])
        self.assertEqual(self.keys({"claude": old}), [])
        self.assertEqual(self.keys({"claude": self.st(50, last_ok=NOW - 119 * 60)}, runs_=[run]), [])


class LedgerTests(unittest.TestCase):
    def setUp(self):
        fresh_state()
        self.root = TMP / "claude-projects"
        shutil.rmtree(self.root, ignore_errors=True)

    def test_dedup_by_message_id(self):
        p = self.root / "proj" / "s1.jsonl"
        write_log(p, NOW - 3600, 60, 2.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        n = len(led.msgs)
        p2 = self.root / "proj" / "copy.jsonl"
        shutil.copy(p, p2)
        L.scan(led, [self.root], since_s=None)
        self.assertEqual(len(led.msgs), n)
        L.scan(led, [self.root], since_s=None)  # byte offsets: nothing re-read
        self.assertEqual(len(led.msgs), n)

    def test_rate_and_plan(self):
        write_log(self.root / "proj" / "s1.jsonl", NOW - 3600, 60, 3.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(NOW - 3600), 20.0, L.to_dt(NOW + 48 * 3600), "claude /usage")
        a = L.assess(led, L.to_dt(NOW))
        self.assertAlmostEqual(a["rate_pts_h"], 3.0, delta=0.15)
        self.assertAlmostEqual(a["plan"]["pct"], 23.0, places=0)
        self.assertEqual(a["calibration"], "default 6.9M")

    def test_calibration_bounds(self):
        write_log(self.root / "proj" / "s1.jsonl", NOW - 3 * 3600, 180, 3.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        rs = L.to_dt(NOW + 48 * 3600)
        led.readings[(L.to_dt(NOW - 3 * 3600), 10)] = (L.to_dt(NOW - 3 * 3600), 10, rs, "get_usage")
        led.readings[(L.to_dt(NOW), 19)] = (L.to_dt(NOW), 19, rs, "get_usage")  # 9 points for 9 points of units: 6.9M
        upp, cal = L.calibrate(led, L.to_dt(NOW))
        self.assertAlmostEqual(upp / UPP, 1.0, places=1)
        self.assertTrue(cal.startswith("measured"))
        led.readings[(L.to_dt(NOW), 19)] = (L.to_dt(NOW), 100, rs, "get_usage")  # absurd: 90 points -> out of bounds
        del led.readings[(L.to_dt(NOW), 19)]
        led.readings[(L.to_dt(NOW), 100)] = (L.to_dt(NOW), 100, rs, "get_usage")
        upp, cal = L.calibrate(led, L.to_dt(NOW))
        self.assertEqual(upp, UPP)

    def test_shaped_like_1118_fires_within_30_minutes(self):
        """3 hours of heavy workflow spend (5 points an hour), plan reset 5 days out: rate or runout within 30 min."""
        start = NOW - 3 * 3600
        for i in range(4):
            write_log(self.root / "proj" / "s" / "subagents" / "workflows" / "wf_x" / f"agent-{i}.jsonl", start, 180, 1.25, prefix=f"a{i}")
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        fired = None
        t = start
        while t <= NOW:
            a = L.assess(led, L.to_dt(t), start_pct=2.0, reset=L.to_dt(NOW + 5 * 86400))
            if a["alerts"]:
                fired = t
                break
            t += 120
        self.assertIsNotNone(fired)
        self.assertLessEqual(fired - start, 30 * 60)

    def test_landing_at_100_at_reset_is_not_an_alert(self):
        write_log(self.root / "proj" / "s1.jsonl", NOW - 3600, 60, 3.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(NOW), 70.0, L.to_dt(NOW + 10 * 3600), "claude /usage")  # 30 left / 3 per h = 10 h = reset
        a = L.assess(led, L.to_dt(NOW))
        self.assertEqual(a["alerts"], [])
        self.assertEqual([f["key"] for f in L.judge(a, ctx_for())], [])

    def judged(self, pts_h, minutes=60, start_pct=8.0, run=None, reading_at=None, **kw):
        shutil.rmtree(self.root, ignore_errors=True)
        write_log(self.root / "proj" / "s1.jsonl", NOW - minutes * 60, minutes, pts_h)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(reading_at or (NOW - minutes * 60)), start_pct, L.to_dt(NOW + 100 * 3600), "claude /usage")
        a = L.assess(led, L.to_dt(NOW))
        a["pool"] = "claude"
        return L.judge(a, ctx_for(runs_=[run] if run else [], **kw)), a

    def mkrun(self, start=8.0, target=28.0, hours=9, started_h_ago=1, **kw):
        return {"name": "night", "path": "runs/night.ini", "workflow": kw.get("workflow", ""), "until_ts": NOW + (hours - started_h_ago) * 3600,
                "budgets": {"claude": {"start": start, "target": target, "start_ts": NOW - started_h_ago * 3600,
                                       "until_ts": NOW + (hours - started_h_ago) * 3600, "no_new_work": "90%", "stop": "100%"}}}

    def test_rate_ceiling_below_at_above(self):
        self.assertIn("usage.rate:claude", [f["key"] for f in self.judged(4.2)[0]])
        self.assertNotIn("usage.rate:claude", [f["key"] for f in self.judged(3.9)[0]])

    def test_pace_warns_when_over_line_and_projection_crosses_stop(self):
        f, a = self.judged(5.0, run=self.mkrun(start=8.0, target=28.0, hours=9))
        keys = [x["key"] for x in f]
        self.assertIn("usage.pace:claude", keys)
        f, a = self.judged(2.0, run=self.mkrun())
        self.assertNotIn("usage.pace:claude", [x["key"] for x in f])

    def test_budget_lines(self):
        f, _ = self.judged(2.0, start_pct=26.5, run=self.mkrun(), reading_at=NOW - 1)
        self.assertIn("budget.no_new_work:night", [x["key"] for x in f])
        f, _ = self.judged(2.0, start_pct=28.0, run=self.mkrun(), reading_at=NOW - 1)
        self.assertIn("budget.stop:night", [x["key"] for x in f])
        self.assertEqual([x["severity"] for x in f if x["key"] == "budget.stop:night"], ["crit"])

    def test_behind_is_info(self):
        f, _ = self.judged(0.2, minutes=120, start_pct=8.0, run=self.mkrun(started_h_ago=4), reading_at=NOW - 1)
        b = [x for x in f if x["key"] == "usage.behind:claude"]
        self.assertEqual(b[0]["severity"], "info")

    def test_spend_context_and_idle(self):
        p = self.root / "proj" / "s" / "subagents" / "workflows" / "wf_y" / "agent-big.jsonl"
        write_log(p, NOW - 40 * 60, 30, 0.5, ctx_tokens=350_000)  # last message 10 min ago, 350k context
        write_log(self.root / "proj" / "s" / "subagents" / "workflows" / "wf_y" / "agent-live.jsonl", NOW - 40 * 60, 39, 0.5, prefix="b")
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        a = L.assess(led, L.to_dt(NOW))
        keys = [x["key"] for x in L.judge(a, ctx_for())]
        self.assertIn("spend.idle_big:agent-big", keys)
        self.assertIn("spend.context:agent-big", keys)

    def test_agent_quiet_and_brake_ignored(self):
        p = self.root / "proj" / "s" / "subagents" / "workflows" / "wf_z" / "agent-1.jsonl"
        write_log(p, NOW - 60 * 60, 40, 0.5)  # stopped writing 20 min ago
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        a = L.assess(led, L.to_dt(NOW))
        run = self.mkrun(workflow="wf_z")
        self.assertIn("runs.agent_quiet:night", [x["key"] for x in L.judge(a, ctx_for(runs_=[run]))])
        # brake ignored: brake set 25 min ago, the agent wrote until 20 min ago -> not yet (needs a write 10 min after)
        from runwatch.brake import set_brake
        import os
        bd = TMP / "state" / "brake"
        set_brake(bd, "night", why="t", yes=True, isatty=True)
        from runwatch.brake import applies
        bk = lambda: {"night": min(e["since_ts"] for lvl, e in applies(bd, "night") if lvl == "stop")}  # noqa: E731
        # Brake 35 min ago, agent stopped 20 min ago: it obeyed late, it is not still writing.
        os.utime(bd / "night", (NOW - 35 * 60, NOW - 35 * 60))
        a["brakes"] = bk()
        self.assertEqual([x for x in L.judge(a, ctx_for(runs_=[run])) if x["key"] == "runs.brake_ignored:night"], [])
        # Brake 18 min ago and the agent wrote 4 min ago: still writing, 14 min past the brake -> warn.
        write_log(p, NOW - 20 * 60, 17, 0.5, prefix="late")
        led2 = L.Ledger()
        L.scan(led2, [self.root], since_s=None)
        a2 = L.assess(led2, L.to_dt(NOW))
        os.utime(bd / "night", (NOW - 18 * 60, NOW - 18 * 60))
        a2["brakes"] = bk()
        f = [x for x in L.judge(a2, ctx_for(runs_=[run])) if x["key"] == "runs.brake_ignored:night"]
        self.assertEqual([x["severity"] for x in f], ["warn"])

    def test_agent_quiet_without_any_message_counts_from_run_start(self):
        a = L.assess(L.Ledger(), L.to_dt(NOW))
        run = self.mkrun(workflow="wf_none", started_h_ago=1)
        run["started_ts"] = NOW - 3600
        self.assertIn("runs.agent_quiet:night", [x["key"] for x in L.judge(a, ctx_for(runs_=[run]))])

    def test_5h_budget_is_not_judged_against_the_week(self):
        run = self.mkrun()
        run["budgets"]["claude"]["window"] = "5h"
        f, _ = self.judged(2.0, start_pct=28.0, run=run, reading_at=NOW - 1)
        self.assertNotIn("budget.stop:night", [x["key"] for x in f])
        st = {"left": 5.0, "credits": None, "source": "claude", "warn": "", "installed": True, "at": NOW, "last_ok": NOW,
              "windows": [{"label": "5h", "left": 5.0, "reset_ts": NOW + 3600}, {"label": "week", "left": 80.0, "reset_ts": NOW + 86400}]}
        run2 = self.mkrun(start=0.0, target=50.0)
        run2["budgets"]["claude"]["window"] = "5h"
        self.assertIn("budget.stop:night", [x["key"] for x in U.judge({"claude": st}, ctx_for(runs_=[run2]))])

    def test_runout_sentence_without_a_line(self):
        f, a = self.judged(6.0, start_pct=50.0, reading_at=NOW - 1)
        a["pace_line_pts_h"] = None
        self.assertTrue(any(x["key"] == "usage.runout:claude" for x in L.judge(a, ctx_for())))

    def test_prune_drops_old_agents_and_offsets(self):
        led = L.Ledger()
        old = L.to_dt(NOW - 30 * 86400)
        led.last_seen["agent-old"] = old
        led.done_agents["agent-old"] = old
        led.offsets[str(self.root / "gone.jsonl")] = 10
        led.prune(L.to_dt(NOW))
        self.assertEqual((led.last_seen, led.done_agents, led.offsets), ({}, {}, {}))

    def test_garbage_lines_are_skipped(self):
        p = self.root / "proj" / "junk.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('[1,2]\n{"message": "x", "usage": 1}\n{"timestamp": 5, "message": {"id": 7, "usage": {}}}\n'
                     '{"timestamp": "2026-12-08T00:00:00Z", "message": {"id": "ok", "usage": {"output_tokens": "lots"}}}\n', encoding="utf-8")
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        self.assertEqual(list(led.msgs), ["ok"])
        self.assertEqual(led.msgs["ok"][1], 0)

    def test_no_claude_logs_is_quiet(self):
        ctx = ctx_for(cfg_text=f"[usage]\nclaude_logs = {self.root / 'nope'}\n")
        a = L.read_ledger(ctx)
        self.assertEqual(L.judge(a, ctx), [])
        self.assertIn("no Claude Code logs", L.summary(a, ctx)[0][1])

    def test_replay(self):
        write_log(self.root / "wf" / "agent-1.jsonl", NOW - 3600, 60, 6.0)
        out = L.replay_dir(self.root / "wf", 10.0, "2026-12-12T00:00:00Z")
        self.assertIn("first alert:", out[1])
        self.assertNotIn("never", out[1])

    def test_replay_time_window_and_invalid_every(self):
        write_log(self.root / "wf2" / "agent-1.jsonl", NOW - 48 * 3600, 60, 2.0, prefix="old")
        write_log(self.root / "wf2" / "agent-1.jsonl", NOW - 3600, 60, 6.0, prefix="new")
        full = L.replay_dir(self.root / "wf2", 10.0, "2026-12-12T00:00:00Z")
        sliced = L.replay_dir(self.root / "wf2", 10.0, "2026-12-12T00:00:00Z", since_ts=NOW - 4000, until_ts=NOW)
        self.assertIn("60 messages", full[0])
        self.assertIn("30 messages", sliced[0])
        empty = L.replay_dir(self.root / "wf2", 10.0, "2026-12-12T00:00:00Z", since_ts=NOW + 3600)
        self.assertEqual(empty, ["no usage in that time window"])
        with self.assertRaises(ValueError):
            L.replay_dir(self.root / "wf2", 10.0, "2026-12-12T00:00:00Z", every=0)

    def test_ledger_summary_pace_label_weekly_line_and_no_double_parens(self):
        a_empty = L.assess(L.Ledger(), L.to_dt(NOW))
        a_empty["pool"] = "claude"
        rows = L.summary(a_empty, ctx_for())
        self.assertEqual(rows[0][0], "pace")
        self.assertIn("claude weekly unknown (no reading yet)", rows[0][1])
        self.assertNotIn("((", rows[0][1])
        self.assertNotIn("))", rows[0][1])

        write_log(self.root / "proj" / "s1.jsonl", NOW - 3600, 60, 2.0)
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        led.add_reading(L.to_dt(NOW - 3600), 20.0, L.to_dt(NOW + 48 * 3600), "claude /usage")
        a = L.assess(led, L.to_dt(NOW))
        a["pool"] = "claude"
        rows2 = L.summary(a, ctx_for())
        self.assertEqual(rows2[0][0], "pace")
        self.assertIn("weekly line ", rows2[0][1])

    def test_partial_line_and_oversized_line(self):
        p = self.root / "proj" / "stream.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        ts = dt.datetime.fromtimestamp(NOW - 60, UTC).isoformat().replace("+00:00", "Z")
        line1 = json.dumps({"timestamp": ts, "message": {"id": "m1", "usage": {"output_tokens": 10}}})
        line2 = json.dumps({"timestamp": ts, "message": {"id": "m2", "usage": {"output_tokens": 20}}})
        p.write_text(line1, encoding="utf-8")  # no trailing newline yet
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        self.assertEqual(led.msgs, {})
        self.assertEqual(led.offsets[str(p)], 0)

        giant = json.dumps({"timestamp": ts, "message": {"id": "big", "usage": {"output_tokens": 99}}, "pad": "x" * 200})
        with open(p, "a", encoding="utf-8") as fh:
            fh.write("\n" + giant + "\n" + line2 + "\n")
        old_max, old_chunk = L.MAX_LINE, L.CHUNK
        try:
            L.MAX_LINE, L.CHUNK = 128, 32
            L.scan(led, [self.root], since_s=None)
        finally:
            L.MAX_LINE, L.CHUNK = old_max, old_chunk
        self.assertEqual(set(led.msgs), {"m1", "m2"})
        self.assertEqual(led.offsets[str(p)], p.stat().st_size)

    def test_scan_since_s_skips_old_messages_and_preserves_reload(self):
        p = self.root / "proj" / "s1.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        old_ts = dt.datetime.fromtimestamp(NOW - 20 * 3600, UTC).isoformat().replace("+00:00", "Z")
        new_ts = dt.datetime.fromtimestamp(NOW - 600, UTC).isoformat().replace("+00:00", "Z")
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"timestamp": old_ts, "message": {"id": "old1", "model": "claude-opus", "usage": {"output_tokens": 100}}}) + "\n")
            fh.write(json.dumps({"timestamp": new_ts, "message": {"id": "new1", "model": "claude-opus",
                                                                 "usage": {"cache_creation_input_tokens": 60_000, "output_tokens": 10}}}) + "\n")
        led = L.Ledger()
        L.scan(led, [self.root], since_s=L.KEEP_S, now_ts=NOW)
        self.assertEqual(list(led.msgs), ["new1"])
        self.assertGreater(led.msgs["new1"][2], 0.0)  # reload_units detected via old message's last_seen

    def test_journal_marks_done_agents(self):
        p = self.root / "proj" / "s" / "subagents" / "workflows" / "wf_j" / "journal.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('{"type": "start"}\n{"type": "result", "agentId": "abc123"}\n', encoding="utf-8")
        led = L.Ledger()
        L.scan(led, [self.root], since_s=None)
        self.assertIn("agent-abc123", led.done_agents)


if __name__ == "__main__":
    unittest.main()

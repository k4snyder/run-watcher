import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from helpers import NOW, TMP, FakeRun

from runwatch.alerts import Deduper
from runwatch.config import Config
from runwatch.probes import command as C
from runwatch.probes import run_health as R

LANES = TMP / "lanes"


def ctx_for(runs, now=NOW, cfg_text="", runner=None):
    return {"cfg": Config(text=cfg_text), "now": now, "runs": runs, "active": True, "state": {},
            "runner": runner or subprocess.run, "platform": sys.platform}


def run_with(lanes=(), worktrees=(), pids=(), started=NOW - 3600):
    return {"name": "night", "lanes": list(lanes), "worktrees": list(worktrees), "pids": list(pids),
            "started_ts": started, "until_ts": NOW + 3600, "budgets": {}}


def touch(p, text="x", mtime=NOW):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


class ResultState(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(LANES, ignore_errors=True)

    def test_empty_shapes(self):
        cases = {"a.json": ("", "zero bytes"), "b.json": ("{}", "empty JSON"), "c.json": ("[]", "empty JSON"),
                 "d.json": ('{"result": ""}', "empty result"), "e.json": ('{"output": "  "}', "empty result"),
                 "f.json": ("{not json", "invalid JSON"), "g.json": ('{"result": "done"}', "ok"),
                 "h.log": ("plain text output", "ok"), "i.jsonl": ('{"x":1}\n{"result": ""}', "empty result")}
        for name, (text, want) in cases.items():
            self.assertEqual(R.result_state(touch(LANES / name, text)), want, name)

    def test_done_only_for_a_complete_final_result(self):
        cases = {
            # one whole JSON object with a result: finished
            "a.json": ('{"result": "done"}', ("ok", True, None)),
            "b.json": ('{"output": "text"}', ("ok", True, None)),
            "c.json": ('{"status": "ok", "response": "all checks passed", "num_turns": 3}', ("ok", True, None)),
            "d.json": ('{\n  "response": "pretty printed"\n}\n', ("ok", True, None)),
            "e.out": ('{"type": "result", "subtype": "error_max_turns"}', ("ok", True, "error_max_turns")),
            # complete documents that are not a result keep today's checks
            "f.json": ('{"step": 1}', ("ok", False, None)),
            "g.json": ('{"result": ""}', ("empty result", False, None)),
            "h.json": ('[{"result": "done"}]', ("ok", False, None)),
            "i.log": ("plain text output", ("ok", False, None)),
            "j.json": ("", ("zero bytes", False, None)),
            # JSON lines: only a last line that is the result is final
            "k.jsonl": ('{"type": "start"}\n{"type": "result", "result": "done"}\n', ("ok", True, None)),
            "l.jsonl": ('{"type": "start"}\n{"result": "done"}', ("ok", True, None)),
            "m.jsonl": ('{"type": "start"}\n{"output": "partial"}\n', ("ok", False, None)),
            "n.jsonl": ('{"response": "one line so far"}', ("ok", False, None)),
            "o.json": ('{"type": "start"}\n{"response": "partial"}', ("ok", False, None)),
            "p.jsonl": ('{"type": "start"}\n{"type": "result", "result": ""}', ("empty result", False, None)),
            "q.jsonl": ('{"type": "start"}\n{"result": "do', ("invalid JSON", False, None)),
        }
        self.check(cases)
        self.assertEqual(R.result_detail(LANES / "never-written.json"), ("missing", False, None))
        self.assertEqual(R.result_info(LANES / "never-written.json"), ("missing", False))

    def check(self, cases):
        for name, (text, want) in cases.items():
            path = touch(LANES / name, text)
            self.assertEqual(R.result_detail(path), want, name)
            self.assertEqual(R.result_info(path), want[:2], name)
            self.assertEqual(R.result_state(path), want[0], name)

    def test_a_document_that_says_it_is_still_going_is_never_final(self):
        going = ("ok", False, None)
        self.check({
            "progress.json": ('{"status":"running","step":3,"output":"partial notes so far"}', going),  # rewritten in place
            "stream.log": ('{"model":"m","response":"Hel","done":false}', going),  # the first line of a stream
            "state.json": ('{"state": "In-Progress", "result": "half"}', going),
            "flag.json": ('{"completed": false, "output": "notes"}', going),
            "typed.json": ('{"type": "result", "status": "pending"}', going),
            "tail.jsonl": ('{"type": "start"}\n{"result": "so far", "status": "streaming"}\n', going),
            # The same fields with a finished word or a true flag stay final.
            "ended.json": ('{"status": "completed", "output": "text"}', ("ok", True, None)),
            "true.log": ('{"model": "m", "response": "Hello", "done": true}', ("ok", True, None)),
        })

    def test_an_error_result_is_final_and_names_its_error(self):
        self.check({
            "a.out": ('{"type":"result","subtype":"error_during_execution","is_error":true}', ("ok", True, "error_during_execution")),
            "b.json": ('{"type":"result","subtype":"error_max_turns","is_error":false,"result":"stopped"}', ("ok", True, "error_max_turns")),
            "c.json": ('{"status": "failed", "output": "trace"}', ("ok", True, "failed")),
            "d.json": ('{"state": "Timed-Out", "response": "partial"}', ("ok", True, "timed_out")),
            "e.json": ('{"is_error": true, "result": "boom"}', ("ok", True, "is_error")),
            "n.json": ('{"type":"result","subtype":"timeout","is_error":true}', ("ok", True, "timeout")),
            "f.jsonl": ('{"type": "start"}\n{"type":"result","subtype":"error_max_turns"}\n', ("ok", True, "error_max_turns")),
            # The subtype goes into an alert line: one short token, whatever the file holds.
            "g.json": ('{"type":"result","subtype":"error: see\\nbelow <b>","result":"x"}', ("ok", True, "error_see_below_b_")),
            "h.json": ('{"type":"result","subtype":"error_' + "x" * 80 + '"}', ("ok", True, "error_" + "x" * 34)),
            # Not failures: a success, and an error mark on a document that is not a final result.
            "i.json": ('{"type":"result","subtype":"success","is_error":false,"result":"done"}', ("ok", True, None)),
            "j.json": ('{"is_error": true, "step": 2}', ("ok", False, None)),
            "k.json": ('{"status": "failed"}', ("ok", False, None)),
            "l.json": ('{"status": "running", "is_error": true, "output": "x"}', ("ok", False, None)),
            # An error result with an empty result stays an empty result, as before.
            "m.json": ('{"type":"result","subtype":"error_during_execution","is_error":true,"result":""}', ("empty result", False, None)),
        })


class Lanes(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(LANES, ignore_errors=True)

    def keys(self, alive, now=NOW, **kw):
        ctx = ctx_for([run_with(lanes=[str(LANES / "*.out"), str(LANES / "*.json")])], now=now, **kw)
        r = R.read_lanes(ctx, alive=alive)
        return sorted((f["key"], f["severity"]) for f in R.judge_lanes(r, ctx))

    def test_quiet_below_at_above(self):
        touch(LANES / "a.out", mtime=NOW - 9 * 60)
        touch(LANES / "a.out.pid", "101")
        self.assertEqual(self.keys(lambda p: True), [])
        os.utime(LANES / "a.out", (NOW - 600, NOW - 600))
        self.assertEqual(self.keys(lambda p: True), [("runs.lane_quiet:a", "warn")])
        os.utime(LANES / "a.out", (NOW - 1200, NOW - 1200))
        self.assertEqual(self.keys(lambda p: True), [("runs.lane_quiet:a", "crit")])
        self.assertEqual(self.keys(lambda p: False), [])  # exited with output: fine

    def test_empty_and_dead(self):
        touch(LANES / "b.json", "{}")
        touch(LANES / "b.json.pid", "102")
        touch(LANES / "c.pid", "103")  # a lane whose output never appeared
        self.assertEqual(self.keys(lambda p: False), [("runs.lane_dead:c", "warn"), ("runs.lane_empty:b", "warn")])
        self.assertEqual(self.keys(lambda p: True), [])

    def test_run_level_pids(self):
        touch(LANES / "d.out", mtime=NOW - 11 * 60)
        ctx = ctx_for([run_with(lanes=[str(LANES / "*.out")], pids=[7])])
        r = R.read_lanes(ctx, alive=lambda p: p == 7)
        self.assertEqual([f["key"] for f in R.judge_lanes(r, ctx)], ["runs.lane_quiet:d"])

    def test_lanes_without_pid_sidecars_judge_quiet_and_aged_empty(self):
        touch(LANES / "quiet.json", '{"step": 1}', mtime=NOW - 15 * 60)
        touch(LANES / "crit.json", '{"step": 2}', mtime=NOW - 25 * 60)
        touch(LANES / "fresh_empty.json", "", mtime=NOW - 60)
        touch(LANES / "aged_empty.json", "", mtime=NOW - 15 * 60)
        touch(LANES / "aged_obj.json", "{}", mtime=NOW - 12 * 60)
        ctx = ctx_for([run_with(lanes=[str(LANES / "*.json")])])
        r = R.read_lanes(ctx, alive=lambda p: False)
        found = sorted((f["key"], f["severity"]) for f in R.judge_lanes(r, ctx))
        self.assertEqual(found, [
            ("runs.lane_empty:aged_empty", "warn"),
            ("runs.lane_empty:aged_obj", "warn"),
            ("runs.lane_quiet:crit", "crit"),
            ("runs.lane_quiet:quiet", "warn"),
        ])

    FINAL = '{"status": "ok", "response": "all checks passed"}'

    def judged(self, alive=lambda p: False, pids=()):
        ctx = ctx_for([run_with(lanes=[str(LANES / "*")], pids=pids)])
        r = R.read_lanes(ctx, alive=alive)
        return r, sorted((f["key"], f["severity"]) for f in R.judge_lanes(r, ctx)), ctx

    def test_finished_result_is_not_quiet_without_a_pid(self):
        touch(LANES / "warn.json", self.FINAL, mtime=NOW - 15 * 60)
        touch(LANES / "crit.json", self.FINAL, mtime=NOW - 25 * 60)
        touch(LANES / "stream.jsonl", '{"type": "start"}\n{"type": "result", "result": "done"}\n', mtime=NOW - 25 * 60)
        touch(LANES / "progress.json", '{"step": 1}', mtime=NOW - 15 * 60)
        r, found, _ = self.judged()
        self.assertEqual(found, [("runs.lane_quiet:progress", "warn")])
        self.assertEqual({x["lane"]: x["done"] for x in r["lanes"]},
                         {"warn": True, "crit": True, "stream": True, "progress": False})

    def test_finished_result_is_not_quiet_while_a_run_level_pid_lives(self):
        touch(LANES / "warn.json", self.FINAL, mtime=NOW - 15 * 60)
        touch(LANES / "crit.json", self.FINAL, mtime=NOW - 25 * 60)
        touch(LANES / "progress.json", '{"step": 1}', mtime=NOW - 25 * 60)
        r, found, _ = self.judged(alive=lambda p: p == 7, pids=[7])
        self.assertEqual(found, [("runs.lane_quiet:progress", "crit")])
        self.assertEqual([x["alive"] for x in r["lanes"]], [True, True, True])

    def test_lane_with_its_own_live_pid_is_still_quiet(self):
        touch(LANES / "own.json", self.FINAL, mtime=NOW - 15 * 60)
        touch(LANES / "own.json.pid", "101")
        r, found, _ = self.judged(alive=lambda p: p == 101)
        self.assertEqual(found, [("runs.lane_quiet:own", "warn")])
        self.assertFalse(r["lanes"][0]["done"])
        r, found, _ = self.judged(alive=lambda p: False)  # its process exited: finished, nothing to report
        self.assertEqual(found, [])
        self.assertTrue(r["lanes"][0]["done"])

    def test_lane_alive_only_through_a_run_level_pid_can_be_done(self):
        touch(LANES / "answer.json", self.FINAL, mtime=NOW - 25 * 60)
        touch(LANES / "busy.out", "still going", mtime=NOW - 5)
        r, found, ctx = self.judged(alive=lambda p: p == 7, pids=[7])
        lane = {x["lane"]: x for x in r["lanes"]}["answer"]
        self.assertEqual((lane["pid"], lane["alive"], lane["result"], lane["done"], lane["error"]), (None, True, None, True, None))
        self.assertEqual(found, [])
        self.assertEqual(R.summary_lanes(r, ctx), [("runs", "1 lane writing · lane answer finished (ok)")])
        # The same lane without a final result is quiet: only the result makes the difference.
        touch(LANES / "answer.json", '{"step": 1}', mtime=NOW - 25 * 60)
        r, found, ctx = self.judged(alive=lambda p: p == 7, pids=[7])
        self.assertEqual(found, [("runs.lane_quiet:answer", "crit")])
        self.assertEqual(R.summary_lanes(r, ctx), [("runs", "1 lane writing · lane answer quiet 25 min")])

    def test_document_that_says_it_is_still_going_keeps_the_quiet_check(self):
        touch(LANES / "progress.json", '{"status":"running","step":3,"output":"partial notes so far"}', mtime=NOW - 15 * 60)
        touch(LANES / "stream.log", '{"model":"m","response":"Hel","done":false}', mtime=NOW - 25 * 60)
        r, found, ctx = self.judged()
        self.assertEqual(found, [("runs.lane_quiet:progress", "warn"), ("runs.lane_quiet:stream", "crit")])
        self.assertEqual([(x["done"], x["error"]) for x in r["lanes"]], [(False, None), (False, None)])
        self.assertNotIn("finished", R.summary_lanes(r, ctx)[0][1])
        r, found, _ = self.judged(alive=lambda p: p == 7, pids=[7])  # the same while a run-level PID lives
        self.assertEqual(found, [("runs.lane_quiet:progress", "warn"), ("runs.lane_quiet:stream", "crit")])

    def test_failed_result_is_reported_and_never_reads_as_ok(self):
        failed = '{"type":"result","subtype":"error_during_execution","is_error":true}'
        touch(LANES / "fresh.out", failed, mtime=NOW - 5)        # just written, no PID
        touch(LANES / "old.json", failed, mtime=NOW - 25 * 60)   # long quiet, no PID: failed, not stuck
        touch(LANES / "gone.json", '{"status": "failed", "output": "trace"}', mtime=NOW - 60)
        touch(LANES / "gone.json.pid", "303")                    # its own process has exited
        touch(LANES / "live.json", failed, mtime=NOW - 60)
        touch(LANES / "live.json.pid", "101")                    # its own process lives: the file is not read
        r, found, ctx = self.judged(alive=lambda p: p == 101)
        self.assertEqual(found, [("runs.lane_failed:fresh", "warn"), ("runs.lane_failed:gone", "warn"),
                                 ("runs.lane_failed:old", "warn")])
        self.assertEqual({x["lane"]: x["error"] for x in r["lanes"]},
                         {"fresh": "error_during_execution", "gone": "failed", "live": None, "old": "error_during_execution"})
        self.assertEqual(R.summary_lanes(r, ctx), [("runs", "0 lanes writing · lane fresh ended with an error (error_during_execution)"
                                                    " · lane gone ended with an error (failed)"
                                                    " · lane old ended with an error (error_during_execution)")])
        f = next(x for x in R.judge_lanes(r, ctx) if x["key"] == "runs.lane_failed:old")
        self.assertEqual(f["sentence"], "Lane old ended with an error (error_during_execution).")
        self.assertEqual(f["facts"]["inputs"]["error"], "error_during_execution")
        r, found, _ = self.judged(alive=lambda p: p in (7, 101), pids=[7])  # the same while a run-level PID lives
        self.assertEqual(found, [("runs.lane_failed:fresh", "warn"), ("runs.lane_failed:gone", "warn"),
                                 ("runs.lane_failed:old", "warn")])

    def test_summary_names_a_finished_lane_and_does_not_count_it_as_writing(self):
        touch(LANES / "fresh.json", self.FINAL, mtime=NOW - 5)
        touch(LANES / "busy.out", "still going", mtime=NOW - 5)
        r, found, ctx = self.judged(alive=lambda p: p == 7, pids=[7])
        self.assertEqual(found, [])
        self.assertEqual(R.summary_lanes(r, ctx), [("runs", "1 lane writing · lane fresh finished (ok)")])

    def test_big_result_is_judged_by_its_last_complete_line(self):
        event = '{"type": "progress", "note": "' + "x" * 40 + '"}\n'
        final = '{"type": "result", "result": "done"}\n'
        with mock.patch.object(R, "MAX_RESULT_READ", 200), mock.patch.object(R, "TAIL_READ", 120):
            touch(LANES / "finished.jsonl", event * 8 + final, mtime=NOW - 15 * 60)
            touch(LANES / "failed.jsonl", event * 8 + '{"type": "result", "subtype": "error_max_turns"}\n', mtime=NOW - 15 * 60)
            touch(LANES / "inflight.jsonl", event * 8, mtime=NOW - 15 * 60)
            touch(LANES / "cut.jsonl", event * 8 + '{"type": "result", "result": "do', mtime=NOW - 15 * 60)
            touch(LANES / "oneline.json", '{"response": "' + "y" * 400 + '"}', mtime=NOW - 15 * 60)
            touch(LANES / "text.out", "log line\n" * 40 + final, mtime=NOW - 15 * 60)
            r, found, _ = self.judged()
        self.assertTrue(all(x["size"] > 200 and x["result"] == "ok" for x in r["lanes"]))
        self.assertEqual({x["lane"]: (x["done"], x["error"]) for x in r["lanes"]},
                         {"finished": (True, None), "failed": (True, "error_max_turns"), "inflight": (False, None),
                          "cut": (False, None), "oneline": (False, None), "text": (False, None)})
        self.assertEqual(found, [("runs.lane_failed:failed", "warn"), ("runs.lane_quiet:cut", "warn"),
                                 ("runs.lane_quiet:inflight", "warn"), ("runs.lane_quiet:oneline", "warn"),
                                 ("runs.lane_quiet:text", "warn")])

    def test_run_pids_dead_caught_without_lane_files_or_with_live_peer(self):
        # Dead --pid with no --lane at all
        ctx1 = ctx_for([run_with(pids=[404])])
        r1 = R.read_lanes(ctx1, alive=lambda p: False)
        self.assertEqual([(f["key"], f["severity"]) for f in R.judge_lanes(r1, ctx1)], [("runs.lane_dead:pid-404", "warn")])
        # Dead --pid with --lane glob matching zero files (crashed before writing output)
        ctx2 = ctx_for([run_with(lanes=[str(LANES / "*.json")], pids=[405])])
        r2 = R.read_lanes(ctx2, alive=lambda p: False)
        self.assertEqual([(f["key"], f["severity"]) for f in R.judge_lanes(r2, ctx2)], [("runs.lane_dead:pid-405", "warn")])
        # One live PID must not mask another dead PID
        touch(LANES / "live.json", '{"step": 1}', mtime=NOW)
        ctx3 = ctx_for([run_with(lanes=[str(LANES / "*.json")], pids=[101, 102])])
        r3 = R.read_lanes(ctx3, alive=lambda p: p == 101)
        self.assertEqual([(f["key"], f["severity"]) for f in R.judge_lanes(r3, ctx3)], [("runs.lane_dead:pid-102", "warn")])
        # Single dead PID that left a valid non-empty result is clean
        ctx4 = ctx_for([run_with(lanes=[str(LANES / "*.json")], pids=[103])])
        r4 = R.read_lanes(ctx4, alive=lambda p: False)
        self.assertEqual(R.judge_lanes(r4, ctx4), [])

    def test_fake_ten_minute_run_writes_exactly_the_expected_lines(self):
        """Three lanes: a keeps writing, b last writes at minute 2 and resumes at 8, c ends empty at minute 6."""
        cfg = "[runs]\nlane_quiet_warn = 2\nlane_quiet_crit = 20\n"
        d = Deduper()
        lines = []
        mt = {"a": NOW, "b": NOW, "c": NOW}
        for minute in range(0, 11):
            t = NOW + minute * 60
            mt["a"] = t
            if minute < 3 or minute >= 8:
                mt["b"] = t
            if minute < 6:
                mt["c"] = t
            touch(LANES / "a.out", "a" * (minute + 1), mt["a"])
            touch(LANES / "b.out", "b" * (minute + 1), mt["b"])
            touch(LANES / "c.json", "{}" if minute >= 6 else "{\"partial\": 1}", mt["c"])
            alive = lambda pid, m=minute: not (pid == 3 and m >= 6)  # noqa: E731
            for n, pid in (("a.out", 1), ("b.out", 2), ("c.json", 3)):
                touch(LANES / f"{n}.pid", str(pid), mt["a"])
            ctx = ctx_for([run_with(lanes=[str(LANES / "*.out"), str(LANES / "*.json")])], now=t, cfg_text=cfg)
            found = R.judge_lanes(R.read_lanes(ctx, alive=alive), ctx)
            for ev in d.process(found, t):
                lines.append((minute, ev["state"], ev["finding"]["key"]))
        self.assertEqual(lines, [(4, "NEW", "runs.lane_quiet:b"), (6, "NEW", "runs.lane_empty:c"),
                                 (9, "CLEAR", "runs.lane_quiet:b")])


def _rmtree_force(path):
    def _chmod_retry(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_chmod_retry)
    else:
        shutil.rmtree(path, onerror=_chmod_retry)


class Worktrees(unittest.TestCase):
    def setUp(self):
        self._base = Path(tempfile.mkdtemp(prefix="wt-", dir=str(TMP)))
        self.addCleanup(lambda: _rmtree_force(self._base) if self._base.exists() else None)
        self.repo = self._base / "wt-repo"
        self.repo.mkdir(parents=True)
        env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", GIT_AUTHOR_DATE="@%d +0000" % (NOW - 100 * 60),
                   GIT_COMMITTER_DATE="@%d +0000" % (NOW - 100 * 60))
        g = lambda *a: subprocess.run(["git", "-C", str(self.repo)] + list(a), env=env, capture_output=True, check=True)  # noqa: E731
        g("init", "-q")
        touch(self.repo / "f.txt", "one", NOW - 100 * 60)
        g("add", "f.txt")
        g("commit", "-q", "-m", "one")

    def judged(self, started=NOW - 3 * 3600, now=NOW):
        ctx = ctx_for([run_with(worktrees=[str(self.repo)], started=started)], now=now)
        return sorted((f["key"], f["severity"]) for f in R.judge_worktrees(R.read_worktrees(ctx), ctx))

    def test_no_commit_and_stalled(self):
        self.assertEqual(self.judged(), [("runs.no_commit:wt-repo", "crit")])  # 100 min since the commit
        self.assertEqual(self.judged(started=NOW - 50 * 60), [("runs.no_commit:wt-repo", "warn")])  # run start is later
        self.assertEqual(self.judged(started=NOW - 40 * 60), [])
        touch(self.repo / "f.txt", "two", NOW - 31 * 60)
        self.assertEqual(self.judged(started=NOW - 40 * 60), [("runs.stalled:wt-repo", "warn")])
        touch(self.repo / "f.txt", "three", NOW - 5 * 60)
        self.assertEqual(self.judged(started=NOW - 40 * 60), [])

    def test_bad_worktree_fails_soft(self):
        ctx = ctx_for([run_with(worktrees=[str(TMP / "not-a-repo")])])
        f = R.judge_worktrees(R.read_worktrees(ctx), ctx)
        self.assertEqual(f[0]["key"], "probe.failed:worktree.not-a-repo")


class CommandProbe(unittest.TestCase):
    def script(self, body):
        p = TMP / "cmdprobe.py"
        p.write_text(body, encoding="utf-8")
        return [sys.executable, str(p)]

    def test_findings_and_clear(self):
        argv = self.script('import json\nprint(json.dumps({"key": "lane-1", "severity": "warn", "sentence": "Lane 1 is slow.", "suggest": "look"}))\n'
                           'print(json.dumps({"key": "lane-2", "clear": True}))\nprint("garbage")\n')
        f = C.parse_findings("my-lanes", C.run_command(argv))
        self.assertEqual([(x["key"], x["severity"]) for x in f], [("ext.my-lanes.lane-1", "warn"), ("probe.failed:my-lanes", "info")])
        self.assertEqual(f[0]["suggest"], "look")

    def test_timeout_and_oversize_and_exit(self):
        with self.assertRaises(TimeoutError):
            C.run_command(self.script("import time\ntime.sleep(5)\n"), timeout=0.5)
        with self.assertRaises(ValueError):
            C.run_command(self.script("print('x' * 70000)\n"))
        with self.assertRaises(RuntimeError):
            C.run_command(self.script("import sys\nsys.exit(3)\n"))

    def test_no_shell(self):
        marker = TMP / "pwned"
        argv = C.split_cmd(f"{sys.executable} -c pass ; touch {marker}") if os.name != "nt" else [sys.executable, "-c", "pass"]
        try:
            C.run_command(argv)
        except Exception:
            pass
        self.assertFalse(marker.exists())

    def test_probes_from_config(self):
        cfg = Config(text=f"[probe.mine]\ntype = command\ncmd = {sys.executable} -c \"print(1)\"\nevery = 30\n")
        ps = C.PROBES(cfg)
        self.assertEqual([(p["name"], p["cadence"]) for p in ps], [("mine", 30.0)])

    def test_failed_command_captures_stderr_and_preserves_sentence(self):
        argv = self.script("import sys\nsys.stderr.write('HTTP 500 upstream error\\nsecond line\\n')\nsys.exit(3)\n")
        with self.assertRaises(C.CommandError) as cm:
            C.run_command(argv)
        self.assertEqual(cm.exception.returncode, 3)
        self.assertEqual(cm.exception.stderr, "HTTP 500 upstream error")

        p = C.make_probe("demo", {"cmd": f"{sys.executable} {TMP / 'cmdprobe.py'}", "every": "60"})
        ctx = ctx_for([])
        r1 = p["read"](ctx)
        f1 = p["judge"](r1, ctx)
        self.assertEqual([(x["key"], x["severity"]) for x in f1], [("probe.failed:demo", "info")])
        self.assertEqual(f1[0]["facts"]["inputs"]["stderr"], "HTTP 500 upstream error")
        self.assertIn("demo", f1[0]["sentence"])
        self.assertIn("HTTP 500 upstream error", f1[0]["sentence"])
        self.assertTrue(f1[0]["sentence"].endswith("it will retry."))
        self.assertLessEqual(len(f1[0]["sentence"]), 160)

        # Escalates to warn on 3rd consecutive failure
        p["read"](ctx)
        r3 = p["read"](ctx)
        f3 = p["judge"](r3, ctx)
        self.assertEqual(f3[0]["severity"], "warn")
        self.assertIn("3 times in a row.", f3[0]["sentence"])

        # Long missing path preserves probe name, filename, and retry suffix within 160 chars
        long_missing = "/nonexistent/" + "/".join(["segment"] * 20) + "/missing-probe.sh"
        pm = C.make_probe("demo", {"cmd": long_missing, "every": "60"})
        fm = pm["judge"](pm["read"](ctx_for([])), ctx_for([]))
        self.assertEqual(fm[0]["key"], "probe.failed:demo")
        self.assertIn("demo", fm[0]["sentence"])
        self.assertIn("missing-probe.sh", fm[0]["sentence"])
        self.assertTrue(fm[0]["sentence"].endswith("it will retry."))
        self.assertLessEqual(len(fm[0]["sentence"]), 160)


if __name__ == "__main__":
    unittest.main()

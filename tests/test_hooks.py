import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import helpers  # noqa: F401
from helpers import NOW, ROOT, TMP, fresh_state

from runwatch import hooks, install, state_dir
from runwatch.brake import HOLD, MESSAGES, STOP, check
from runwatch.config import ConfigError

D = TMP / "state" / "brake"


def put_brake(name, hold=False, why="testing"):
    """A brake file as `runwatch brake set` writes it (JSON first line), written directly."""
    D.mkdir(parents=True, exist_ok=True)
    p = D / (f"{name}.hold" if hold else name)
    p.write_text(json.dumps({"at": "2026-12-08T11:00:00Z", "level": "hold" if hold else "stop", "why": why,
                             "owner_said": "yes", "by": "terminal"}) + "\n", encoding="utf-8")
    return p


def opts(*argv):
    return hooks._parse(["pre-tool", *argv])


def call(tool, sid="s1", env=None, o=None, **tin):
    data = {"session_id": sid, "tool_name": tool, "tool_input": tin, "cwd": str(TMP / "elsewhere")}
    return hooks.pre_tool(data, o or opts(), env=env if env is not None else {})


def bash(command, background=False, **kw):
    return call("Bash", command=command, run_in_background=background, **kw)


def reset():
    fresh_state()
    for sub in (".claude", "proj", "proj2", "worktrees", "dotfiles", "elsewhere"):
        shutil.rmtree(TMP / sub, ignore_errors=True)


def unreadable_brakes():
    """os.stat refuses every path in the brake folder, as on a folder the user cannot read."""
    real = os.stat

    def stat(p, *a, **k):
        if str(p).startswith(str(D)):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p, *a, **k)
    return mock.patch("os.stat", side_effect=stat)


class WhichCallsStartWork(unittest.TestCase):
    def work(self, command, background=False, tool="Bash"):
        return hooks.starts_work(tool, {"command": command, "run_in_background": background})

    def test_agent_and_workflow_tools_always_start_work(self):
        self.assertEqual(hooks.starts_work("Agent", {"prompt": "x"}), "spawns a subagent")
        self.assertEqual(hooks.starts_work("Task", {}), "spawns a subagent")
        self.assertEqual(hooks.starts_work("Workflow", {}), "starts a workflow")
        self.assertEqual(hooks.starts_work("Read", {"file_path": "x"}), "")
        self.assertIn("counts as new work", hooks.starts_work("mcp__x__dispatch", {}, extra_tools=("mcp__x__dispatch",)))

    def test_foreground_commands_are_not_new_work(self):
        for cmd in ("git status", "pytest -q", "echo 'claude -p'", 'git commit -m "claude -p later"',
                    "claude --version", "claude -p /usage --output-format json", "codex login",
                    "runwatch brake check night-run || exit 1", "cat <<'EOF' > plan.md\nclaude -p step one\nEOF"):
            self.assertEqual(self.work(cmd), "", cmd)

    def test_background_commands_are_new_work_except_watching(self):
        self.assertEqual(self.work("npm test", background=True), "runs a shell command in the background")
        self.assertEqual(self.work("pytest", background="true"), "runs a shell command in the background")
        for quiet in ("runwatch tail --follow --min warn", "sleep 300", "tail -f out.log",
                      "python3 -m runwatch tail --follow"):
            self.assertEqual(self.work(quiet, background=True), "", quiet)
        self.assertEqual(self.work("./long-job.sh > out.log 2>&1 &"), "starts a background process")
        self.assertEqual(self.work("runwatch tail --follow &"), "")
        self.assertEqual(self.work("Start-Process notepad", tool="PowerShell"), "starts a background process")

    def test_headless_agent_runs_are_found_through_wrappers(self):
        cases = {
            'cd wt && FOO=1 nohup timeout 60 claude -p "do it" > out.log 2>&1 &': "claude",
            "/usr/local/bin/claude --print hi": "claude",
            "codex exec --sandbox read-only 'review this'": "codex",
            "codex e 'review this'": "codex",
            "agy -p plan --model x": "agy",
            "grok -p go --trust --model x": "grok",
            "gemini --prompt=hello": "gemini",
            "env -u X caffeinate -i claude -p hi": "claude",
            "bash -lc 'claude -p hi'": "claude",
            "(cd a)&&(codex exec 'do it')": "codex",
        }
        for cmd, name in cases.items():
            self.assertEqual(self.work(cmd), f"starts a headless {name} run", cmd)
        self.assertEqual(self.work("& 'C:\\Tools\\claude.exe' -p hi", tool="PowerShell"), "starts a headless claude run")
        self.assertEqual(self.work('pwsh -Command "claude -p hi"', tool="PowerShell"), "starts a headless claude run")

    def test_odd_input_does_not_crash(self):
        self.assertEqual(self.work('echo "unbalanced'), "")
        self.assertEqual(hooks.starts_work("Bash", {"command": None}), "")
        self.assertEqual(hooks.starts_work("Bash", {}), "")

    def test_runwatch_claims(self):
        self.assertEqual(hooks.runwatch_claims("runwatch brake check night-run || exit 1"), [("join", "night-run")])
        self.assertEqual(hooks.runwatch_claims("python3 -m runwatch run start r1 --budget claude:+20 --until 07:00"),
                         [("join", "r1")])
        self.assertEqual(hooks.runwatch_claims("runwatch --config x.ini brake check r2 --quiet"), [("join", "r2")])
        self.assertEqual(hooks.runwatch_claims("runwatch run end r1"), [("leave", "r1")])
        self.assertEqual(hooks.runwatch_claims("runwatch brake check all"), [])
        self.assertEqual(hooks.runwatch_claims("runwatch brake set r3 --hold --why x"), [])
        self.assertEqual(hooks.runwatch_claims("runwatch brake check '../x'"), [])


class ReadsTheBrakeLikeBrakeCheck(unittest.TestCase):
    def setUp(self):
        reset()

    def test_same_answer_as_brake_check_for_every_combination(self):
        files = ("all", "all.hold", "night", "night.hold")
        for mask in range(16):
            shutil.rmtree(D, ignore_errors=True)
            D.mkdir(parents=True)
            for i, f in enumerate(files):
                if mask & (1 << i):
                    (D / f).write_text("x\n", encoding="utf-8")
            code, entries, notes = hooks.read_brakes(D, ["night"])
            self.assertEqual(code, check(D, "night"), mask)
            self.assertEqual(notes, [])
            self.assertEqual(code == 0, entries == [])

    def test_missing_folder_is_go_and_unreadable_is_a_note(self):
        self.assertEqual(hooks.read_brakes(TMP / "nope", ["night"]), (0, [], []))
        with unreadable_brakes():
            code, _, notes = hooks.read_brakes(D, ["night"])
        self.assertEqual(code, 0)
        self.assertTrue(notes and "could not be read" in notes[0])


class PreTool(unittest.TestCase):
    def setUp(self):
        reset()

    def test_go_is_silent(self):
        self.assertIsNone(call("Agent", prompt="x"))
        self.assertIsNone(bash("npm test", background=True))
        self.assertIsNone(bash("git status"))

    def test_hold_blocks_new_work_with_the_brakes_message(self):
        put_brake("all", hold=True, why="over pace")
        out = call("Agent", prompt="x")
        spec = out["hookSpecificOutput"]
        self.assertEqual(spec["permissionDecision"], "deny")
        self.assertIn(MESSAGES[HOLD], spec["permissionDecisionReason"])
        self.assertIn("over pace", spec["permissionDecisionReason"])
        self.assertIn("Only the owner lifts", spec["permissionDecisionReason"])
        self.assertIn("held back a call that spawns a subagent", out["systemMessage"])
        self.assertEqual(bash("npm test", background=True)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(bash("claude -p 'next lane'")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_hold_is_told_once_per_agent_and_again_after_a_lift(self):
        put_brake("all", hold=True)
        first = bash("git status")
        self.assertNotIn("permissionDecision", first["hookSpecificOutput"])
        self.assertIn(MESSAGES[HOLD], first["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(bash("git status"))
        sub = hooks.pre_tool({"session_id": "s1", "agent_id": "a7", "tool_name": "Bash",
                              "tool_input": {"command": "ls"}}, opts(), env={})
        self.assertIn("additionalContext", sub["hookSpecificOutput"])  # a subagent hears it too
        (D / "all.hold").unlink()
        self.assertIsNone(bash("git status"))
        put_brake("all", hold=True)
        self.assertIsNotNone(bash("git status"))

    def test_a_stop_is_repeated_on_every_call(self):
        put_brake("all", why="disk full")
        for _ in range(3):
            out = bash("git add -A && git commit -m wip")
            self.assertIn(MESSAGES[STOP], out["hookSpecificOutput"]["additionalContext"])
            self.assertNotIn("permissionDecision", out["hookSpecificOutput"])
        self.assertEqual(call("Workflow")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_a_run_brake_needs_the_session_to_belong_to_the_run(self):
        put_brake("night", hold=True)
        self.assertIsNone(call("Agent"))
        deny = lambda out: out["hookSpecificOutput"]["permissionDecision"] == "deny"  # noqa: E731
        self.assertTrue(deny(call("Agent", env={"RUNWATCH_RUN": "other, night"})))
        self.assertTrue(deny(call("Agent", o=opts("--run", "night"))))
        wt = TMP / "worktrees" / "lane-a"
        (wt / "src").mkdir(parents=True, exist_ok=True)
        with mock.patch("runwatch.runs.list_runs", return_value=[{"name": "night", "worktrees": [str(wt)]}]):
            data = {"session_id": "s9", "tool_name": "Agent", "tool_input": {}, "cwd": str(wt / "src")}
            self.assertTrue(deny(hooks.pre_tool(data, opts(), env={})))

    def test_a_session_joins_a_run_through_its_own_runwatch_commands(self):
        put_brake("night", hold=True)
        bash("runwatch brake check night || exit 1")
        self.assertEqual(call("Agent")["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIsNone(call("Agent", sid="other-session"))
        bash("runwatch run end night")
        self.assertIsNone(call("Agent"))

    def test_fails_open_with_a_note_when_state_cannot_be_read(self):
        put_brake("all", hold=True)
        with unreadable_brakes():
            out = call("Agent")
        self.assertNotIn("permissionDecision", out["hookSpecificOutput"])
        self.assertIn("went ahead", out["systemMessage"])
        self.assertIn("could not fully check the brake", out["hookSpecificOutput"]["additionalContext"])
        with unreadable_brakes():
            self.assertIsNone(bash("git status"))  # no noise on calls that start nothing
        (D / "all.hold").unlink()
        cfg = TMP / "config" / "watch.ini"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text("[watch\nbroken", encoding="utf-8")
        out = call("Agent")
        self.assertIn("watch.ini could not be read", out["systemMessage"])
        with mock.patch("runwatch.runs.list_runs", side_effect=RuntimeError("bad run file")):
            self.assertIn("open runs could not be read", call("Agent")["systemMessage"])

    def test_bad_run_names_are_noted_not_obeyed(self):
        out = call("Agent", env={"RUNWATCH_RUN": "../etc"})
        self.assertIn("bad run name", out["systemMessage"])

    def test_never_writes_the_brake_folder(self):
        put_brake("all", hold=True)
        put_brake("night")
        before = sorted((p.name, p.stat().st_mtime_ns, p.read_bytes()) for p in D.iterdir())
        call("Agent")
        bash("runwatch brake check night")
        bash("git status")
        hooks.prompt({"session_id": "s1"}, hooks._parse(["prompt"]), env={}, now=NOW)
        after = sorted((p.name, p.stat().st_mtime_ns, p.read_bytes()) for p in D.iterdir())
        self.assertEqual(before, after)


class EntryPoint(unittest.TestCase):
    def setUp(self):
        reset()

    def run_main(self, argv, stdin):
        buf = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin)), redirect_stdout(buf):
            rc = hooks.main(argv)
        return rc, buf.getvalue()

    def test_always_exits_zero(self):
        put_brake("all", hold=True)
        rc, out = self.run_main(["pre-tool"], json.dumps({"tool_name": "Agent", "tool_input": {}}))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")
        for argv, stdin in ((["pre-tool"], "not json"), (["pre-tool"], ""), (["pre-tool"], "[1, 2]"),
                            (["pre-tool", "--run"], "{}"), (["nonsense"], "{}"), (["pre-tool", "--bogus"], "{}"),
                            (["prompt", "--max", "x"], "{}"), ([], "")):
            rc, _ = self.run_main(argv, stdin)
            self.assertEqual(rc, 0, argv)
        rc, out = self.run_main(["pre-tool"], "not json")
        self.assertIn("not JSON", json.loads(out)["systemMessage"])

    def test_a_crash_lets_the_call_through_and_is_logged(self):
        with mock.patch("runwatch.hooks.pre_tool", side_effect=RuntimeError("boom")):
            rc, out = self.run_main(["pre-tool"], json.dumps({"tool_name": "Agent"}))
        self.assertEqual(rc, 0)
        self.assertIn("went ahead unchecked", json.loads(out)["systemMessage"])
        self.assertIn("boom", (state_dir() / "crash.log").read_text(encoding="utf-8"))

    def test_inside_the_watchers_own_probe_the_hooks_do_nothing(self):
        # `claude -p /usage` runs Claude Code with the watcher's environment, and so runs these hooks.
        put_brake("all", hold=True)
        with mock.patch.dict(os.environ, {"RUNWATCH_DAEMON": "1"}), \
                mock.patch("runwatch.daemon.spawn_detached") as spawn, \
                mock.patch("runwatch.daemon.daemon_status", return_value={"running": False, "pid": None}):
            for event, payload in (("pre-tool", {"session_id": "p", "tool_name": "Agent", "tool_input": {}}),
                                   ("session-start", {"session_id": "p", "source": "startup"}),
                                   ("prompt", {"session_id": "p", "prompt": "/usage"})):
                self.assertEqual(self.run_main([event], json.dumps(payload)), (0, ""), event)
        spawn.assert_not_called()
        self.assertFalse((state_dir() / hooks.SESSIONS_DIR / "p").exists())

    def test_cli_routes_hook_before_argparse_and_runs_no_probe(self):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("RUNWATCH_RUN", None)
        code = ("import sys, runwatch.cli as c; rc = c.main(['hook', 'pre-tool', '--no-such-flag']); "
                "print('PROBES', any(m.startswith('runwatch.probes') for m in sys.modules)); sys.exit(rc)")
        res = subprocess.run([sys.executable, "-c", code], input=json.dumps({"tool_name": "Agent"}),
                             capture_output=True, text=True, env={**env, "PYTHONPATH": str(ROOT / "src")})
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("PROBES False", res.stdout)
        res = subprocess.run([sys.executable, str(ROOT / "bin" / "runwatch"), "hook", "pre-tool"],
                             input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
                             capture_output=True, text=True, env=env)
        self.assertEqual((res.returncode, res.stdout), (0, ""))


class SessionStart(unittest.TestCase):
    def setUp(self):
        reset()

    def go(self, statuses, argv=(), load=None, spawn=None):
        seq = list(statuses)
        calls = []

        def status():
            return seq.pop(0) if len(seq) > 1 else seq[0]

        def fake_spawn(extra=()):
            calls.append(list(extra))
            return 4242

        out = hooks.session_start({}, hooks._parse(["session-start", *argv]), status=status,
                                  spawn=spawn or fake_spawn, sleep=lambda s: None, load=load or (lambda *a, **k: None))
        return out, calls

    def test_silent_when_already_running(self):
        out, calls = self.go([{"running": True, "pid": 7}])
        self.assertIsNone(out)
        self.assertEqual(calls, [])

    def test_one_line_when_it_started_the_watcher(self):
        out, calls = self.go([{"running": False}, {"running": False}, {"running": True, "pid": 4242}],
                             argv=("--idle-exit", "2h", "--config", str(TMP / "w.ini")))
        self.assertEqual(out.count("\n"), 0)
        self.assertIn("started its watcher (pid 4242)", out)
        self.assertEqual(calls, [["--config", str(TMP / "w.ini"), "--idle-exit", "2h"]])

    def test_silent_when_another_session_won_the_race(self):
        out, _ = self.go([{"running": False}, {"running": True, "pid": 99}])
        self.assertIsNone(out)

    def test_says_so_when_the_watcher_never_takes_its_lock(self):
        out, _ = self.go([{"running": False}])
        self.assertIn("has not taken its lock yet", out)

    def test_a_broken_config_or_spawn_failure_is_a_visible_note(self):
        def bad(*a, **k):
            raise ConfigError("config: watch.ini:3: bad value")
        out, calls = self.go([{"running": False}], load=bad)
        self.assertIn("did not start its watcher", out["systemMessage"])
        self.assertEqual(calls, [])

        def boom(extra=()):
            raise OSError("no python")
        out, _ = self.go([{"running": False}], spawn=boom)
        self.assertIn("could not start its watcher", out["systemMessage"])


class PromptContext(unittest.TestCase):
    def setUp(self):
        reset()
        self.o = hooks._parse(["prompt"])

    def alert(self, ts, key, severity="warn", state="NEW", sentence=None):
        p = state_dir() / "alerts.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {"at": "x", "ts": ts, "state": state, "key": key, "severity": severity,
               "sentence": sentence or f"{key} needs a look", "facts": {}, "suggest": ""}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")

    def ask(self, now, sid="s1", o=None):
        return hooks.prompt({"session_id": sid, "prompt": "go on"}, o or self.o, env={}, now=now)

    def test_new_warn_and_crit_lines_once_each(self):
        self.alert(NOW - 40 * 60, "host.disk")              # older than the first prompt looks
        self.alert(NOW - 20 * 60, "usage.pace")
        self.alert(NOW - 10 * 60, "host.memory", "crit")
        self.alert(NOW - 5 * 60, "spend.top", "info")       # INFO never
        first = self.ask(NOW).splitlines()
        self.assertIn("in the last 30 min", first[0])
        self.assertIn("CRIT", first[1])
        self.assertIn("host.memory", first[1])
        self.assertIn("usage.pace", first[2])
        self.assertEqual(len(first), 3)
        self.assertIsNone(self.ask(NOW + 60))
        self.alert(NOW + 120, "runs.stuck")
        again = self.ask(NOW + 180).splitlines()
        self.assertIn("since the last prompt", again[0])
        self.assertEqual(len(again), 2)
        self.assertIn("runs.stuck", again[1])
        self.alert(NOW + 120, "runs.idle")                  # same second as the last line already shown
        self.assertIn("runs.idle", self.ask(NOW + 240))
        self.assertIsNone(self.ask(NOW + 300))
        self.assertIn("usage.pace", self.ask(NOW, sid="another-session"))  # each session has its own place

    def test_a_few_lines_at_most_latest_per_key(self):
        self.alert(NOW - 60, "usage.pace")
        self.alert(NOW - 50, "usage.pace", state="CLEAR", sentence="back on pace")
        for i in range(6):
            self.alert(NOW - 40 + i, f"runs.lane{i}")
        self.alert(NOW - 30, "runs.done", state="END")
        lines = self.ask(NOW).splitlines()
        self.assertEqual(len(lines), 1 + hooks.DEFAULT_MAX + 1)
        self.assertIn("and 3 more", lines[-1])
        self.assertIn("runwatch tail --since", lines[-1])
        o = hooks._parse(["prompt", "--max", "10"])
        reset()
        self.alert(NOW - 60, "usage.pace")
        self.alert(NOW - 50, "usage.pace", state="CLEAR", sentence="back on pace")
        self.alert(NOW - 30, "runs.done", state="END")
        text = self.ask(NOW, o=o)
        self.assertIn("back on pace", text)
        self.assertNotIn("needs a look", text)
        self.assertNotIn("runs.done", text)

    def test_brake_changes_are_one_line(self):
        self.assertIsNone(self.ask(NOW))
        put_brake("all", hold=True, why="over pace")
        text = self.ask(NOW + 60)
        self.assertIn("hold brake on all", text)
        self.assertIn(MESSAGES[HOLD], text)
        self.assertIsNone(self.ask(NOW + 120))
        (D / "all.hold").unlink()
        self.assertIn("lifted", self.ask(NOW + 180))
        self.assertIsNone(self.ask(NOW + 240))

    def test_a_damaged_cursor_starts_over(self):
        self.alert(NOW - 60, "usage.pace")
        p = state_dir() / hooks.SESSIONS_DIR / "s1" / "prompt.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not json", encoding="utf-8")
        self.assertIn("usage.pace", self.ask(NOW))

    def test_old_sessions_are_pruned(self):
        self.ask(NOW)
        old = state_dir() / hooks.SESSIONS_DIR / "old"
        (old / "runs").mkdir(parents=True)
        stamp = NOW - hooks.PRUNE_AFTER_S - 3600
        os.utime(old / "runs", (stamp, stamp))
        os.utime(old, (stamp, stamp))
        (state_dir() / hooks.SESSIONS_DIR / ".pruned").unlink()
        self.ask(NOW + 60)
        self.assertFalse(old.exists())
        self.assertTrue((state_dir() / hooks.SESSIONS_DIR / "s1").exists())


class Settings(unittest.TestCase):
    def setUp(self):
        reset()
        self.user = TMP / ".claude" / "settings.json"

    def write(self, data):
        self.user.parent.mkdir(parents=True, exist_ok=True)
        self.user.write_text(json.dumps(data), encoding="utf-8")

    def read(self):
        return json.loads(self.user.read_text(encoding="utf-8"))

    def test_fragment_is_exec_form_with_the_three_hooks(self):
        frag = install.hooks_fragment()
        self.assertEqual(sorted(frag["hooks"]), ["PreToolUse", "SessionStart", "UserPromptSubmit"])
        self.assertEqual(frag["hooks"]["PreToolUse"][0]["matcher"], "Agent|Task|Workflow|Bash|PowerShell")
        self.assertNotIn("matcher", frag["hooks"]["SessionStart"][0])
        for event, name, timeout in install.HOOK_SPECS:
            h = frag["hooks"][event][0]["hooks"][0]
            self.assertEqual(h["args"][-2:], ["hook", name])
            self.assertEqual((h["type"], h["timeout"]), ("command", timeout))
            self.assertTrue(os.path.isabs(h["command"]), h["command"])
            self.assertEqual(install.runwatch_hook_of(h), name)
        cfg = install.hooks_fragment(config=str(TMP / "w.ini"))
        self.assertEqual(cfg["hooks"]["PreToolUse"][0]["hooks"][0]["args"][-2:], ["--config", str(TMP / "w.ini")])

    def test_recognizes_only_runwatch_handlers(self):
        self.assertEqual(install.runwatch_hook_of({"type": "command", "command": "runwatch hook prompt"}), "prompt")
        self.assertEqual(install.runwatch_hook_of({"type": "command", "command": "python",
                                                   "args": ["/x/bin/runwatch", "hook", "pre-tool"]}), "pre-tool")
        for other in ({"type": "command", "command": "echo mine"}, {"type": "command", "command": "runwatch status"},
                      {"type": "http", "url": "https://example.invalid"}, "junk", {"type": "command"}):
            self.assertIsNone(install.runwatch_hook_of(other), other)

    def test_write_merges_keeps_other_hooks_and_is_idempotent(self):
        mine = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo mine"}]}
        self.write({"model": "x", "hooks": {"PreToolUse": [mine], "Stop": [{"hooks": [{"type": "command",
                                                                                         "command": "say done"}]}]}})
        res = install.wire_hooks("user")
        self.assertTrue(res["changed"])
        self.assertTrue(Path(res["backup"]).exists())
        s = self.read()
        self.assertEqual(s["model"], "x")
        self.assertEqual(s["hooks"]["PreToolUse"][0], mine)
        self.assertEqual(len(s["hooks"]["PreToolUse"]), 2)
        self.assertIn("Stop", s["hooks"])
        self.assertEqual(install.hooks_report()["state"], "wired")
        self.assertFalse(install.wire_hooks("user")["changed"])
        self.assertEqual(self.read(), s)
        dry = install.wire_hooks("local", project=str(TMP / "proj"), dry_run=True)
        self.assertTrue(dry["changed"])
        self.assertFalse((TMP / "proj" / ".claude").exists())

    def test_refuses_files_it_cannot_merge_and_leaves_them_alone(self):
        self.user.parent.mkdir(parents=True, exist_ok=True)
        for text in ("{ broken", "[1, 2]", json.dumps({"hooks": []}), json.dumps({"hooks": {"PreToolUse": {}}})):
            self.user.write_text(text, encoding="utf-8")
            with self.assertRaises(SystemExit):
                install.wire_hooks("user")
            self.assertEqual(self.user.read_text(encoding="utf-8"), text)
        with self.assertRaises(SystemExit):
            install.settings_target("settings.yaml")

    @unittest.skipIf(os.name == "nt", "symlinks need privileges on Windows")
    def test_a_symlinked_settings_file_stays_a_symlink(self):
        real = TMP / "dotfiles" / "claude-settings.json"
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text("{}", encoding="utf-8")
        self.user.parent.mkdir(parents=True, exist_ok=True)
        self.user.symlink_to(real)
        install.wire_hooks("user")
        self.assertTrue(self.user.is_symlink())
        self.assertIn("UserPromptSubmit", json.loads(real.read_text(encoding="utf-8"))["hooks"])

    def test_uninstall_takes_out_only_runwatch_entries(self):
        shared = {"matcher": "Agent|Bash", "hooks": [{"type": "command", "command": "echo audit"}]}
        self.write({"hooks": {"PreToolUse": [shared]}})
        install.wire_hooks("user")
        s = self.read()
        s["hooks"]["PreToolUse"][0]["hooks"].append(s["hooks"]["PreToolUse"][1]["hooks"][0])  # ours in a mixed group
        self.user.write_text(json.dumps(s), encoding="utf-8")
        res = install.uninstall()
        self.assertTrue(any("hooks" in r for r in res["removed"]))
        self.assertEqual(self.read(), {"hooks": {"PreToolUse": [shared]}})
        self.assertEqual(install.hooks_report()["state"], "not wired")

    def test_a_settings_file_runwatch_created_goes_away_with_it(self):
        proj = TMP / "proj"
        res = install.wire_hooks("local", project=str(proj))
        local = proj / ".claude" / "settings.local.json"
        self.assertTrue(res["created"] and local.exists())
        install.uninstall()
        self.assertFalse(local.exists())
        self.assertFalse((state_dir() / install.HOOKS_RECORD).exists())

    def test_project_uninstall_cleans_that_projects_files(self):
        proj = TMP / "proj2"
        (proj / ".claude").mkdir(parents=True)
        (proj / ".claude" / "settings.json").write_text(json.dumps({"hooks": {"UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": "runwatch hook prompt"}]}]}, "env": {"A": "1"}}), encoding="utf-8")
        install.uninstall(project=str(proj))
        self.assertEqual(json.loads((proj / ".claude" / "settings.json").read_text(encoding="utf-8")), {"env": {"A": "1"}})

    def test_report_partly_misplaced_stale_disabled(self):
        self.assertEqual(install.hooks_report()["state"], "not wired")
        gone = str(TMP / "gone" / "runwatch")
        self.write({"disableAllHooks": True, "hooks": {
            "PreToolUse": [{"matcher": "Agent", "hooks": [{"type": "command", "command": gone, "args": ["hook", "pre-tool"]}]}],
            "Stop": [{"hooks": [{"type": "command", "command": gone, "args": ["hook", "prompt"]}]}]}})
        rep = install.hooks_report()
        self.assertEqual((rep["state"], rep["wired"]), ("partly wired", ["pre-tool"]))
        self.assertEqual(rep["missing"], ["session-start", "prompt"])
        self.assertEqual(rep["stale"], [gone])
        self.assertIn("under Stop", rep["misplaced"][0])
        self.assertEqual(rep["disabled"], [str(self.user)])
        self.user.write_text("{ broken", encoding="utf-8")
        self.assertTrue(install.hooks_report()["errors"])


class CliHooks(unittest.TestCase):
    def env(self, home):
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "RUNWATCH_USER_HOME": str(home)}
        for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR",
                  "RUNWATCH_RUN"):
            env.pop(k, None)
        return env

    def rw(self, env, *args, cwd=None, stdin=None):
        return subprocess.run([sys.executable, str(ROOT / "bin" / "runwatch"), *args], env=env, cwd=cwd, input=stdin,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")

    def test_print_write_doctor_uninstall(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            env = self.env(home)
            settings = home / ".claude" / "settings.json"
            shown = self.rw(env, "install", "--hooks", cwd=td)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertIn("nothing was written", shown.stdout)
            self.assertIn(str(settings), shown.stdout)
            self.assertIn('"UserPromptSubmit"', shown.stdout)
            self.assertFalse(settings.exists())
            as_json = json.loads(self.rw(env, "install", "--hooks", "--json", cwd=td).stdout)
            self.assertIsNone(as_json["write"])
            self.assertEqual(self.rw(env, "install", "--write", "user", cwd=td).returncode, 2)
            self.assertFalse(settings.exists())
            wrote = self.rw(env, "install", "--hooks", "--write", "user", cwd=td)
            self.assertEqual(wrote.returncode, 0, wrote.stderr)
            self.assertIn("pre-tool", settings.read_text(encoding="utf-8"))
            doc = json.loads(self.rw(env, "doctor", "--no-probes", "--json", cwd=td).stdout)
            self.assertEqual(doc["hooks"]["state"], "wired")
            self.assertNotIn("hooks: missing program", doc["issues"])
            txt = self.rw(env, "doctor", "--no-probes", cwd=td).stdout
            self.assertIn("hooks:  wired", txt)
            un = self.rw(env, "uninstall", cwd=td)
            self.assertEqual(un.returncode, 0, un.stderr)
            self.assertIn("hooks", un.stdout)
            self.assertFalse(settings.exists())  # runwatch had created it
            hook = self.rw(env, "hook", "pre-tool", cwd=td, stdin=json.dumps({"tool_name": "Agent"}))
            self.assertEqual((hook.returncode, hook.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()

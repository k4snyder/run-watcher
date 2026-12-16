#!/usr/bin/env python3
"""End-to-end check of the Claude Code hooks in a throwaway home.

Installs the CLI, wires the hooks with `runwatch install --hooks --write user`, then runs each written hook the way
Claude Code does (its command and args, no shell, the hook JSON on stdin) under a hold brake and under go. Finally
`runwatch uninstall --purge` must take the hooks out again. Nothing outside the throwaway home is touched, and the
watcher the SessionStart hook starts is stopped before the home is removed.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    home = Path(tempfile.mkdtemp(prefix="rw-hooks-smoke-"))
    env = {**os.environ, "RUNWATCH_USER_HOME": str(home), "HOME": str(home), "USERPROFILE": str(home)}
    for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR",
              "RUNWATCH_RUN", "RUNWATCH_DAEMON"):
        env.pop(k, None)
    rw = [sys.executable, str(ROOT / "bin" / "runwatch")]

    def run(argv, stdin=None, check=True):
        res = subprocess.run(argv, env=env, input=stdin, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", cwd=str(home), timeout=60)
        if check and res.returncode != 0:
            sys.exit(f"FAIL: {argv[-3:]} exited {res.returncode}\n{res.stdout}\n{res.stderr}")
        return res.stdout

    watcher_started = False
    try:
        run(rw + ["install"])
        run(rw + ["install", "--hooks", "--write", "user"])
        settings_file = home / ".claude" / "settings.json"
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        handlers = {h["args"][-1]: h for groups in settings["hooks"].values() for g in groups for h in g["hooks"]}
        assert sorted(handlers) == ["pre-tool", "prompt", "session-start"], handlers

        def hook(name, payload):
            h = handlers[name]
            return run([h["command"], *h["args"]], stdin=json.dumps(payload))

        spawn = {"session_id": "smoke", "tool_name": "Agent", "tool_input": {"prompt": "next lane"}, "cwd": str(home)}
        assert hook("pre-tool", spawn) == "", "go must be silent"
        run(rw + ["brake", "set", "all", "--hold", "--why", "smoke test", "--owner-said", "smoke test"])
        out = json.loads(hook("pre-tool", spawn))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out
        print("pre-tool under hold:", out["hookSpecificOutput"]["permissionDecisionReason"])
        line = hook("prompt", {"session_id": "smoke", "prompt": "how is it going"})
        assert "hold brake on all" in line, line
        print("prompt:", line.strip())
        run(rw + ["brake", "lift", "all", "--hold", "--owner-said", "smoke test"])
        assert hook("pre-tool", spawn) == "", "go must be silent after the lift"

        def doctor():
            return json.loads(run(rw + ["doctor", "--no-probes", "--json"], check=False) or "{}")

        started = hook("session-start", {"session_id": "smoke", "source": "startup"})
        watcher_started = True
        assert started.count("\n") == 1 and "started its watcher" in started, started
        print("session-start:", started.strip())
        for _ in range(60):  # a slow machine may report the start before the watcher holds its lock
            if doctor()["daemon"].get("running"):
                break
            time.sleep(0.5)
        else:
            sys.exit("FAIL: the watcher the SessionStart hook started never took its lock")
        assert hook("session-start", {"session_id": "smoke", "source": "resume"}) == "", "a running watcher is silent"
        for _ in range(60):  # a probe in flight can hold up shutdown: "still shutting down", then "not running"
            said = run(rw + ["daemon", "--stop"])
            if "stopped daemon" in said or "not running" in said:
                watcher_started = False
                break
            time.sleep(0.5)
        else:
            sys.exit("FAIL: the watcher the SessionStart hook started could not be stopped")

        report = doctor()
        assert report["hooks"]["state"] == "wired", report["hooks"]
        run(rw + ["uninstall", "--purge"])
        assert not settings_file.exists(), "uninstall must remove the settings file it created"
        print("hooks smoke: PASS")
    finally:
        if watcher_started:
            run(rw + ["daemon", "--stop"], check=False)
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""End-to-end check of the Claude Code hooks in a throwaway home.

Installs the CLI, wires the hooks with `runwatch install --hooks --write user`, then runs each written hook the way
Claude Code does (its command and args, no shell, the hook JSON on stdin) under a hold brake and under go. Then
`runwatch uninstall --hooks` must take the hooks out again and leave the rest, and `runwatch uninstall --purge` the
rest. Nothing outside the throwaway home is touched: CLAUDE_CONFIG_DIR is dropped, and PATH holds no agent CLI, so
the watcher the SessionStart hook starts runs no vendor probe. That watcher, and every process it started, has ended
before the home is removed.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENT_CLIS = ("claude", "codex", "agy", "gemini", "grok", "runplan")


def quiet_path(home):
    """PATH without any agent CLI, with this Python first (the hook launcher finds python3 through PATH)."""
    pybin = home / "pybin"
    pybin.mkdir()
    keep = [str(pybin)]
    if os.name != "nt":
        for name in ("python3", "python"):
            (pybin / name).symlink_to(sys.executable)
    else:
        keep.append(str(Path(sys.executable).parent))
    for part in os.environ.get("PATH", "").split(os.pathsep):
        if part and not any(shutil.which(c, path=part) for c in AGENT_CLIS):
            keep.append(part)
    return os.pathsep.join(dict.fromkeys(keep))


def gone(pid):
    """True once no process of the watcher's session is left (POSIX: its process group; Windows: the pid)."""
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) not in out
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def main():
    home = Path(tempfile.mkdtemp(prefix="rw-hooks-smoke-"))
    env = {**os.environ, "RUNWATCH_USER_HOME": str(home), "HOME": str(home), "USERPROFILE": str(home)}
    for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR",
              "RUNWATCH_RUN", "RUNWATCH_DAEMON", "CLAUDE_CONFIG_DIR", "RUNPLAN_HOME"):
        env.pop(k, None)
    env["PATH"] = quiet_path(home)
    rw = [sys.executable, str(ROOT / "bin" / "runwatch")]

    def run(argv, stdin=None, check=True):
        res = subprocess.run(argv, env=env, input=stdin, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", cwd=str(home), timeout=60)
        if check and res.returncode != 0:
            sys.exit(f"FAIL: {argv[-3:]} exited {res.returncode}\n{res.stdout}\n{res.stderr}")
        return res.stdout

    watcher_pid = None
    try:
        run(rw + ["install"])
        run(rw + ["install", "--hooks", "--write", "user"])
        settings_file = home / ".claude" / "settings.json"
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
        handlers = {h["args"][-1]: h for groups in settings["hooks"].values() for g in groups for h in g["hooks"]}
        assert sorted(handlers) == ["pre-tool", "prompt", "session-start"], handlers
        for h in handlers.values():
            assert os.path.isabs(h["command"]) and "hook" not in h["args"], h
            if os.name != "nt":
                assert Path(h["command"]).name == "runwatch-hook", h
        print("hook program:", handlers["prompt"]["command"])

        def hook(name, payload):
            h = handlers[name]
            return run([h["command"], *h["args"]], stdin=json.dumps(payload))

        spawn = {"session_id": "smoke", "tool_name": "Agent", "tool_input": {"prompt": "next lane"}, "cwd": str(home)}
        assert hook("pre-tool", spawn) == "", "go must be silent"
        run(rw + ["brake", "set", "all", "--hold", "--why", "smoke test", "--owner-said", "smoke test"])
        out = json.loads(hook("pre-tool", spawn))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out
        print("pre-tool under hold:", out["hookSpecificOutput"]["permissionDecisionReason"])
        unwire = dict(spawn, tool_name="Bash", tool_input={"command": "runwatch uninstall --hooks"})
        out = json.loads(hook("pre-tool", unwire))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny", out
        line = hook("prompt", {"session_id": "smoke", "prompt": "how is it going"})
        assert "hold brake on all" in line, line
        print("prompt:", line.strip())
        run(rw + ["brake", "lift", "all", "--hold", "--owner-said", "smoke test"])
        assert hook("pre-tool", spawn) == "", "go must be silent after the lift"

        def doctor():
            return json.loads(run(rw + ["doctor", "--no-probes", "--json"], check=False) or "{}")

        started = hook("session-start", {"session_id": "smoke", "source": "startup"})
        assert started.count("\n") == 1 and "started its watcher" in started, started
        print("session-start:", started.strip())
        for _ in range(60):  # a slow machine may report the start before the watcher holds its lock
            st = doctor()["daemon"]
            if st.get("running"):
                watcher_pid = st.get("pid")
                break
            time.sleep(0.5)
        else:
            sys.exit("FAIL: the watcher the SessionStart hook started never took its lock")
        assert hook("session-start", {"session_id": "smoke", "source": "resume"}) == "", "a running watcher is silent"
        for _ in range(60):  # a probe in flight can hold up shutdown: "still shutting down", then "not running"
            said = run(rw + ["daemon", "--stop"])
            if "stopped daemon" in said or "not running" in said:
                break
            time.sleep(0.5)
        else:
            sys.exit("FAIL: the watcher the SessionStart hook started could not be stopped")

        report = doctor()
        assert report["hooks"]["state"] == "wired", report["hooks"]
        assert not report["hooks"]["broken"], report["hooks"]
        assert "hooks: do not run" not in report["issues"], report["issues"]
        said = run(rw + ["uninstall", "--hooks"])
        assert "removed hooks" in said, said
        assert not settings_file.exists(), "uninstall --hooks must remove the settings file it created"
        assert (home / ".local" / "share" / "run-watcher").exists(), "uninstall --hooks takes only the hooks"
        assert doctor()["hooks"]["state"] == "not wired"
        run(rw + ["uninstall", "--purge"])
        print("hooks smoke: PASS")
    finally:
        if watcher_pid:
            run(rw + ["daemon", "--stop"], check=False)
            deadline = time.time() + 30
            while not gone(watcher_pid) and time.time() < deadline:
                time.sleep(0.25)
            if not gone(watcher_pid):  # the smoke test started it; nothing of it may outlive the home
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(watcher_pid), "/T", "/F"], capture_output=True)
                else:
                    os.killpg(watcher_pid, signal.SIGTERM)
                time.sleep(1)
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()

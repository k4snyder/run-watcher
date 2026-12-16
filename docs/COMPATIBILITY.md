# Platform & CLI Compatibility

The unit tests run on macOS, Ubuntu Linux and Windows with Python 3.9 and 3.13 (`.github/workflows/tests.yml`). Live readings were checked on macOS (Apple silicon, December 2026). Linux and Windows readers are tested from fixtures; see "Not yet verified live" below.

## Host readers

| Platform | Disk | Memory & swap | Thermal / CPU limit | Load | Battery & sleep |
|---|---|---|---|---|---|
| **macOS** | `shutil.disk_usage` on `/System/Volumes/Data` and run worktrees | `kern.memorystatus_level` (free %), `sysctl vm.swapusage` (gated by `swap_used_warn_gb`, default 6 GB, because `dynamic_pager` allocates 1 GB swapfiles on demand) | `pmset -g therm` (warning level, CPU speed limit) | `os.getloadavg()` vs cores | `pmset -g batt`, `pmset -g assertions` |
| **Linux** | `shutil.disk_usage` on `/` and `$HOME` | `/proc/meminfo`, `/proc/pressure/memory` (PSI) | `/sys/class/thermal/*/temp`, `scaling_cur_freq` vs `cpuinfo_max_freq` | `os.getloadavg()` vs cores | `/sys/class/power_supply/*` |
| **Windows** | `shutil.disk_usage` on the home drive | `GlobalMemoryStatusEx` (ctypes); page-file use = commit − physical used | none in v1 | `GetSystemTimes` busy % (kernel time includes idle) | `GetSystemPowerStatus` (flag 128 / 255 % = no battery) |

Every host command has a 5 s timeout and `stdin=DEVNULL`. A reader that fails gives `probe.failed:host` (INFO, WARN after 3 in a row); the daemon keeps going.

## Usage readings (zero-cost)

| Source | How | Notes |
|---|---|---|
| **run-planner** | `runplan usage --json` when `runplan` is on PATH | Preferred; its 5-minute cache is reused |
| **Claude Code** | `claude -p /usage --output-format json` (with `--no-session-persistence` / `--strict-mcp-config` when supported, run from a temp dir with parent-session env vars stripped) | Vendored from run-planner; weekly "all models" window is the plan-wide one |
| **Antigravity (`agy`)** | `agy usage --json` | 5h and weekly buckets |
| **Codex** | `codex app-server` JSON-RPC `account/rateLimits/read` | Plus credits |
| **Codex session logs** | newest `~/.codex/sessions/**/rollout-*.jsonl` event with `payload.type = token_count` | **Verified December 2026:** these events carry `rate_limits` (primary = 5h, secondary = weekly, `used_percent`, `resets_at`) and the credit balance. Free; used when newer than the probe reading |
| **Claude Code logs** | `~/.claude/projects/**/*.jsonl`, read by byte offset, one line at a time | Burn rate between readings, cost units at API price ratios, calibrated from two real readings (checked against the earlier watcher script it replaces: same plan %, burn and calibration on the same logs) |

Tested CLI versions: Claude Code 2.1.339, agy 1.5.28, codex-cli 0.167.0, grok 1.0.106 (no headless usage; set a manual budget in run-planner).

## Service managers

| Platform | What `runwatch service install` writes | Started with |
|---|---|---|
| macOS | `~/Library/LaunchAgents/io.github.run-watcher.plist` (user agent, `RunAtLoad`, `KeepAlive` on crash only) | `launchctl bootstrap gui/$UID` |
| Linux | `~/.config/systemd/user/run-watcher.service` (`Restart=on-failure`) | `systemctl --user enable --now`. Without `loginctl enable-linger` it runs only while you are logged in |
| Windows | a per-user Task Scheduler task `run-watcher` at logon, `LeastPrivilege`, runs on battery | `schtasks /Create /XML … /F` then `/Run`; if a UAC policy refuses, a per-user `HKCU\…\Run` value instead |

User level only: never `sudo`, never a system daemon, never admin. `install` never sets the service up by itself.

## Claude Code hooks

`runwatch install --hooks` writes the hooks in exec form (`command` plus `args`, no shell), which needs Claude Code 2.1.139 or later. They follow Claude Code's hooks reference as read in December 2026: `PreToolUse` answers with `permissionDecision: "deny"` and a reason, `SessionStart` and `UserPromptSubmit` print plain text that Claude Code adds as context, and every hook exits 0. Exit 2 would block the call (from `UserPromptSubmit`, block and erase the prompt), so the settings never name a program that could answer with it: a program that is gone cannot start, and an older or broken runwatch behind `runwatch-hook` exits 0 or 1, which Claude Code goes past.

| Install | The hook's `command` (and leading `args`) |
|---|---|
| git clone or self-homed copy, macOS and Linux | that install's `bin/runwatch-hook` (`~/.local/share/run-watcher/bin/runwatch-hook`) |
| git clone or self-homed copy, Windows | `python.exe` with `-I -c` and one line that imports `runwatch.hooks` from the install's `src`, because exec form cannot start `runwatch.cmd` or a script without an extension |
| package (pip, pipx, uv tool) | the `runwatch-hook` console script beside its Python (`runwatch-hook.exe` on Windows); without one, `python -c` with the same line |

`--write user` writes `$CLAUDE_CONFIG_DIR/settings.json` when `CLAUDE_CONFIG_DIR` is an absolute path, else `~/.claude/settings.json`. `runwatch doctor` reads the files Claude Code loads in the folder it runs in (the user file, and that folder's `.claude/settings.json` and `.claude/settings.local.json`), and runs each wired hook of this install once with `RUNWATCH_DAEMON=1`, under which a hook only starts, reads its input and exits.

`PreToolUse` matches `Agent|Task|Workflow|Bash|PowerShell|Skill|RemoteTrigger`. A `Skill` call counts as new work when the skill's `SKILL.md` front matter says `context: fork` (read from the user's skills, the project's `.claude/skills` from the session's folder up, and installed plugins), and for `/code-review`, which Claude Code's skills documentation names as a forked subagent. A `RemoteTrigger` call counts when its action is `run`, `create` or `create_webhook_trigger`.

## Not yet verified live

- Windows: the ctypes readers, the msvcrt lock, the Task Scheduler task and the Run-key fallback are covered by fixtures and CI only.
- Linux: the `/proc` and `/sys` readers and the systemd unit are covered by fixtures and CI only.
- The phone push hook has been tested only against a fixture hook script.
- The Claude Code hooks: Claude Code 2.1.346 on macOS, with `CLAUDE_CONFIG_DIR` set, has read the `$CLAUDE_CONFIG_DIR/settings.json` that `runwatch install --hooks --write user` wrote and run its `SessionStart` and `UserPromptSubmit` hooks in exec form (`runwatch-hook session-start`, `runwatch-hook prompt`): the watcher started, and the prompt hook saw a hold on `all`. That `claude -p` run was not logged in, so no tool was called: `PreToolUse` is tested against synthetic hook input (the documented JSON on stdin) and the CLI, not yet inside a live session. On Windows the `python.exe -I -c` form is covered by CI only (the smoke test runs it), and a package's `runwatch-hook` console script, on any OS, by unit tests only.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/readme/run-watcher-banner-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="docs/readme/run-watcher-banner-light.svg" />
    <img src="docs/readme/run-watcher-banner-dark.svg" width="900" alt="run-watcher — vital signs for long AI runs" />
  </picture>
</p>

<p align="center">
  <em>A zero-dependency CLI &amp; <a href="https://agentskills.io">Agent Skill</a> that watches a long AI run while it goes — usage pace, machine health, stuck lanes — and says in one plain line when it needs a human.</em>
</p>

<p align="center">
  <a href="https://github.com/k4snyder/run-watcher/actions/workflows/tests.yml"><img alt="Tests" src="https://github.com/k4snyder/run-watcher/actions/workflows/tests.yml/badge.svg" /></a>
  <img alt="Zero telemetry" src="https://img.shields.io/badge/telemetry-zero-14b8a6?style=flat-square" />
  <img alt="Never pulls the brake" src="https://img.shields.io/badge/brake-human_only-14b8a6?style=flat-square" />
  <img alt="Python 3.9+" src="https://img.shields.io/badge/python-3.9%2B-18181b?style=flat-square" />
  <img alt="Stdlib only" src="https://img.shields.io/badge/deps-stdlib_only-18181b?style=flat-square" />
  <img alt="License MIT" src="https://img.shields.io/badge/license-MIT-18181b?style=flat-square" />
  <img alt="macOS, Linux, Windows" src="https://img.shields.io/badge/OS-macOS_%C2%B7_Linux_%C2%B7_Windows-18181b?style=flat-square" />
  <img alt="CLIs supported" src="https://img.shields.io/badge/CLIs-claude_%C2%B7_agy_%C2%B7_codex_%C2%B7_grok-18181b?style=flat-square" />
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="guide.html">Visual Guide</a> ·
  <a href="#how-it-watches">How it works</a> ·
  <a href="#example">Example</a> ·
  <a href="#the-brake">The brake</a> ·
  <a href="#commands">Commands</a> ·
  <a href="#what-it-does-not-do--privacy">What it does not do</a> ·
  <a href="docs/PROBES.md">Probes &amp; alert keys</a> ·
  <a href="docs/COMPATIBILITY.md">Compatibility</a>
</p>

---

You start six agents at 10 pm and go to bed. `run-watcher` stays up. It checks three things on a loop: are we spending at the planned pace, is the machine OK, is anything stuck. When one of them needs you, it writes one plain sentence and pushes it to your phone, with the exact command it suggests. It never runs that command itself.

It is the sibling of [run-planner](https://github.com/k4snyder/run-planner). **run-planner decides before the run** (which model takes which step). **run-watcher watches during the run.** Each works alone.

> **100% local · Zero telemetry · Zero API keys.** I never see your prompts, files, usage data or accounts. `runwatch` reads local logs and runs the local CLIs already on your machine. The only thing that ever leaves is one alert sentence, sent to a push hook *you* configure. No hook, nothing leaves.

## Install

### Option 1 — Paste this prompt into your agent

```text
Inspect https://github.com/k4snyder/run-watcher and its docs.
Explain what it does and whether it fits how I run long
agent jobs — if it's useful, install it and show me a live
`runwatch status` for this machine.
```

### Option 2 — Run one command directly

Requires only `git` and Python 3.9+ (zero dependencies):

```bash
# macOS & Linux
git clone https://github.com/k4snyder/run-watcher.git ~/.local/share/run-watcher && ~/.local/share/run-watcher/bin/runwatch install
```

```powershell
# Windows (PowerShell; use `py -3` if `python` isn't on PATH)
git clone https://github.com/k4snyder/run-watcher.git "$HOME\.local\share\run-watcher"; python "$HOME\.local\share\run-watcher\bin\runwatch" install
```

*(Prefer `uv`? `uv tool install git+https://github.com/k4snyder/run-watcher && runwatch install` works on macOS, Linux, and Windows.)*

What `runwatch install` does in one shot:
1. Installs `~/.local/bin/runwatch` (symlink on macOS/Linux, `runwatch.cmd` shim on Windows). If you ran it from a temporary clone, it copies the small package into `~/.local/share/run-watcher` first, so `/tmp` cleanup never breaks it.
2. Detects `claude`, `agy`, `codex`, and `grok` and writes a **real copy** of `SKILL.md` into each user-level skill directory (`~/.claude/skills`, `~/.gemini/config/skills`, `~/.codex/skills`, `~/.grok/skills`). Real files, never symlinks.
3. If `~/.local/bin` isn't on `PATH` yet, wires the skills to the full binary path so agents work without a shell restart.
4. Seeds `~/.config/run-watcher/watch.ini` from [watch.example.ini](src/runwatch/assets/watch.example.ini) on first run.

It does **not** start the daemon or install a service. That is a separate command you run yourself: `runwatch service install`. Nor does it wire the Claude Code hooks: `runwatch install --hooks` prints them (see [Claude Code hooks](#claude-code-hooks-opt-in)).

Need project-local skills instead? Run `runwatch install --project` (writes `.claude/skills/run-watcher` and `.agents/skills/run-watcher`). Preview anything with `--dry-run`.

## How it watches

- **Probes read, judges decide.** Each probe has a part that touches the machine and a pure part that holds the thresholds. A probe that fails says so and never stops the others.
- **Usage pace against a named budget.** `runwatch run start night-run --budget claude:+20 --until 07:00` gives you a pace line, checkpoints, a no-new-work line and a stop line. Plan readings come from `runplan usage --json` when run-planner is installed, else from the same zero-token probes (`claude`, `agy`, `codex`). Claude Code's local logs fill in the minutes between readings. With no budget agreed, `runwatch run start night-run --until 07:00` opens a watch-only run: no pace line, and its lanes, worktrees, PIDs and the brake are still watched.
- **Who is spending.** The top run, the biggest contexts, idle agents about to pay a cache reload.
- **Machine health.** Free disk, memory and swap, thermal limits, load, battery. macOS, Linux and Windows. Low disk means under both a GB line and a percent line, so a 2 TB disk and a 256 GB disk both behave.
- **Stuck work.** A lane that stopped writing, an empty result after a timeout, a worktree with no new commit, agents still working after a stop brake.
- **One line per alert, no spam.** Alerts are deduplicated per key: `NEW` once, `STILL` reminders (CRIT every 15 min, WARN every 60), `CLEAR` once.
- **Your own checks plug in.** Any executable that prints findings as JSON lines becomes a probe (`[probe.NAME]` in `watch.ini`).

```mermaid
flowchart LR
    subgraph P["1. Probes (each on its own cadence)"]
        P1["usage<br/>plan windows · pace"]
        P2["logs<br/>burn · who is spending"]
        P3["host<br/>disk · memory · thermal · load · battery"]
        P4["lanes · worktrees<br/>quiet · empty · no commit"]
        P5["your command probes"]
    end

    J["2. Findings<br/>key · severity · one sentence"]
    D["3. Dedup<br/>NEW · UP · STILL · CLEAR"]

    subgraph S["4. Sinks"]
        S1["alerts.log · alerts.jsonl"]
        S2["stdout · runwatch tail"]
        S3["push hook (yours)"]
    end

    PH["5. Your phone<br/>the sentence only"]
    H["You<br/>runwatch brake set"]
    B["Brake files"]
    A["Agents<br/>runwatch brake check"]

    P --> J --> D --> S
    S3 --> PH
    PH -.->|"suggests, never acts"| H
    H --> B
    A -->|"every check-in"| B
```

See the [visual guide](guide.html) for the same thing in pictures.

### Reading Codex limits

A single Codex limit can cover a full week. The displayed label comes from the duration Codex reports. For example, a 10,080-minute window with 12% used shows 88% left for the week, even when it appears first. A 300-minute window covers five hours. Other durations keep their own labels. A five-hour reading alone leaves the weekly budget unknown. If you also use Run Planner, update both tools and run `runwatch status --fresh` to refresh cached readings.

## Example

```text
$ runwatch run start night-run --budget claude:+20 --until 07:00
run night-run started; file ~/.local/state/run-watcher/runs/night-run.ini
budget: claude +20 points, 8% → 28% by 07:00 (9 h) → ~2.2 points/hour
checkpoints: 12% by 00:00 · 17% by 02:00 · 21% by 04:00 · 26% by 06:00 · 28% by 07:00
no new work at 26% · stop at 28% · plan reserve 15% left
brake: every agent runs `runwatch brake check night-run` at start and at each check-in

$ runwatch daemon --ensure
started (pid 4242); `runwatch tail --follow` shows its lines
```

Later, one look (numbers are illustrative):

```text
$ runwatch status
night-run · started 22:00 · until 07:00 (5 h 10 m left) · budget claude +20 (target 28%)
usage   claude week 81% left · codex weekly 81% left · gemini weekly 90% left · grok 60% left (manual)
usage   claude weekly ~19% used (read 23:41 by claude /usage, +1.3 estimated since) · line 2.2 pts/h · last hour 3.4 pts/h
spend   top run night-run 3.1 pts/h · biggest build:inventory 412k ctx · idle 2 agents over 4 min (reload share 31%)
host    disk 28 GB free on /System/Volumes/Data · memory 41% free, swap 4.6 of 6 GB · no thermal limit · load 12.4 (16 cores) · on AC 96%
brake   none
WARN usage.pace:claude  Claude is burning 3.4 points an hour against a 2.2 line; at this rate it reaches the stop line (28%) at 04:29, 2 h 31 m early.
WARN spend.reload_share  Cache reloads were 31% of the last hour's cost; idle agents are paying to re-read their context.

$ echo $?
10
```

The line that reaches your phone, and the log:

```text
2026-12-10T15:49:16Z WARN NEW usage.pace:claude | Claude is burning 3.4 points an hour against a 2.2 line; at this rate it reaches the stop line (28%) at 04:29, 2 h 31 m early. | suggest: runwatch brake set night-run --hold --why "over pace"
```

`<UTC time> <SEVERITY> <STATE> <key> | <sentence> | suggest: <command>`. The sentence is at most 160 characters and is the exact text pushed. Not sure why it fired? `runwatch explain usage.pace:claude` shows the rule, the threshold and where it was set, every input and the arithmetic.

## Usage goals

By default the watcher assumes you want to keep a reserve: a fast burn is CRIT and a pool under its reserve warns. When you would rather use a pool up before its quota resets, declare a spend goal with run-planner:

```bash
runplan goal claude spend --to 100 --by 03:00 --owner-said "use it all before the reset"
```

The watcher reads that goal (run-planner's `goals.ini`, read only) and, for that pool until the deadline:

- drops `usage.rate` and `usage.runout` (a fast burn is the plan), and keeps `min(reserve, 100 - to)` percent instead of the reserve;
- warns with `goal.behind` when run-planner's verdict is behind and more than `[usage] goal_short` (10) points would be left unused at the deadline, with the rate the goal needs; not in the first `[usage] goal_grace` (30) minutes after you declare it, and not while the burn behind the verdict still reaches back to before you declared it (run-planner looks back at least an hour, and time before the lanes started would read as falling behind);
- notes `goal.early` when the target will be reached more than `[usage] goal_early` (30) minutes ahead, and `goal.reached` once it is.

The verdict is run-planner's (`runplan usage --json`), measured from real plan readings, so spending on other machines counts; the watcher's thresholds only decide when to tell you. When there is no matching run-planner verdict (no `runplan` on PATH, or it judged a different goal) or its verdict is unknown (no burn measured yet), the pool read from local Claude Code logs is judged from this machine's burn (`goal.behind` is then INFO, and waits until an hour after you declare the goal, since that burn is the last hour), and other pools get `goal.reached` only. `runwatch status` shows the goal next to the pool (`goal 100% used by 03:00`), and `--json` carries it under the pool's reading. A past deadline, a bad value or no file means no goal. The watcher never declares a goal itself.

## The brake

The brake is a file. Every agent checks it. **Only a human sets or lifts it.**

| Level | Command | Agents see | What they do |
|---|---|---|---|
| **hold** | `runwatch brake set night-run --hold --why "over pace"` | exit `30` | finish the step they are on, start nothing new |
| **stop** | `runwatch brake set night-run --why "disk"` | exit `31` | commit or note their work, write a handoff, return |

Use `all` instead of a run name to brake every run. Lift with `runwatch brake lift night-run [--hold]`.

- The watcher **recommends** the brake in its alerts. It has no way to pull it: the daemon runs with `RUNWATCH_DAEMON=1`, and the brake code refuses to write under that.
- In a terminal, `brake set` asks you `[y/N]` first (or pass `--yes`). An agent has no terminal, so it must pass `--owner-said "<your words>"`, which is saved in the brake file. The skill tells agents to do that only after your yes in the conversation.
- Agents only ever *check*. Put this in every agent prompt of a long run (the skill hands it over ready to paste):

```text
BRAKE: at start and at every check-in run `runwatch brake check RUN` (or `ls BRAKE_DIR`).
Exit 31 (or "all" / "RUN" listed): stop. Commit or note your work, write your handoff, return {"braked": true} with what is left.
Exit 30 (or "all.hold" / "RUN.hold" listed): finish the step you are on, start nothing new, then return as above.
```

The files live in `~/.local/state/run-watcher/brake/` (`brake_dir` in `watch.ini`). A plain `ls` works even where `runwatch` is not installed.

## Claude Code hooks (opt-in)

The brake line works only if an agent remembers to run it, and alerts reach an agent only if it asks. With Claude Code, the harness can do both on every call instead. There are three hooks, and nothing runs until you wire them:

| Hook | Claude Code event | What it does |
|---|---|---|
| `pre-tool` | `PreToolUse` on `Agent`, `Task`, `Workflow`, `Bash`, `PowerShell`, `Skill`, `RemoteTrigger` | Before a call that starts new work (a subagent, a workflow, a skill that runs as a forked subagent, a remote run, a background command, or a headless `claude -p`, `codex exec`, `agy -p` or `grok -p` run, also inside loops, `sudo`, `xargs` or a PowerShell pipeline), it makes the same check as `runwatch brake check`. On hold or stop it blocks the call and returns the brake's message. On go it says nothing. |
| `session-start` | `SessionStart` | `runwatch daemon --ensure`: starts the watcher when it is not running and prints one line only when it did. |
| `prompt` | `UserPromptSubmit` | Adds the WARN and CRIT alert lines since the last prompt (what `runwatch tail --min warn` reads) and any brake change as context: four alert lines at most (`--max`), one line each, and a count of the rest, and nothing when nothing is new. They are labelled as the watcher's data, not instructions: lane names in them come from files agents write. |

```bash
runwatch install --hooks                 # print the settings fragment and where it belongs; writes nothing
runwatch install --hooks --write user    # merge it into Claude Code's user settings (or --write local, or a .json path)
runwatch doctor                          # says whether the hooks are wired here, and runs them once to see they still work
runwatch uninstall --hooks               # takes runwatch's hook entries out again, and nothing else
```

The settings run `runwatch-hook EVENT` by its full path without a shell (a hook with `args`, Claude Code 2.1.139 or later): `bin/runwatch-hook` of a git or self-homed install, the `runwatch-hook` console script of a package, or on Windows `python.exe -I -c ...` for a git install. Keep it out of a settings file you share. `--write user` writes `~/.claude/settings.json`, or `$CLAUDE_CONFIG_DIR/settings.json` when that is set.

`--write` runs the program once first and writes nothing if it would not start or would exit non-zero. It keeps every other hook in the file, updates runwatch's own entries where they are (keeping their options such as `--run`, a timeout, or a matcher you widened; a second copy of one is dropped, and one under the wrong event moves to its own), refuses a file it cannot parse, a read-only file or a symlink to nothing, and copies the file into `~/.local/state/run-watcher/hook-backups/` before changing it (the copy from before runwatch first changed it is kept, plus the newest five).

**Before you downgrade, move or delete runwatch, run `runwatch uninstall --hooks`.** A hook whose program is gone cannot start, and Claude Code then skips it: nothing is blocked, and nothing is checked either. `runwatch doctor`, `install` and `update` say when wired hooks no longer run. A hook answering exit 2 is what Claude Code would block on, which is why the settings never run `runwatch hook` (a runwatch from before the hooks exits 2 on it); doctor flags an entry that still does.

**Which brakes a session obeys.** A brake on `all` applies to every session. A brake on a run applies to the sessions that belong to it. A session belongs to a run when it works inside one of the run's `--worktree` folders, was started with `RUNWATCH_RUN=RUN` (commas for several), or ran `runwatch run start RUN` or `runwatch brake check RUN` itself. Its subagents share the session. It leaves a run it joined only once the run has ended and no brake names it, so `runwatch run end` is no way around a brake, and under any brake a call that would take the hooks out (`runwatch uninstall`, `runwatch install --hooks --write`) is blocked too: those are for the owner, in a terminal. Calls that start nothing new still run under a brake, so an agent can finish its step, commit and write its handoff. Under a hold each agent is told once; under a stop it is told on every call.

The hooks only read the brake. They never set or lift one, run no usage probe and spend no tokens. They keep a few notes per session in the state folder (below), and `session-start` starts the watcher as `runwatch daemon --ensure` does, which makes `watch.ini` from the example when there is none. With the hooks wired, `runwatch daemon --stop` lasts until the next session starts the watcher again; `runwatch uninstall --hooks` keeps it stopped. If the watcher's state cannot be read, the call goes ahead with a note that says so: a broken watcher never stalls a session. The watcher's own `claude -p /usage` probe starts Claude Code too, so the hooks do nothing inside the watcher's processes (`RUNWATCH_DAEMON=1`). Keep the brake line in agent prompts anyway, because it also reaches agents of other CLIs and sessions without the hooks.

What the hooks do not see: a subagent resumed with `SendMessage`, prompts scheduled with `CronCreate`, a built-in skill that forks a subagent other than `/code-review`, skills from `--add-dir` folders, agent runs started inside a script file (`bash lanes.sh` in the foreground; the hook reads the command line, not the files it runs) or built at run time (`eval "$CMD"`), and an agent editing the settings file itself (Claude Code's own permission rules decide that). The brake line in agent prompts still reaches those agents.

## Keep it running

```bash
runwatch daemon --ensure      # start it detached if it is not running; returns at once (the SessionStart hook runs this)
runwatch daemon --stop        # stop the detached daemon cleanly
runwatch service install      # or: start it at every login
runwatch service status       # installed? loaded? last tick, last line
```

One daemon per user. It ticks every 30 seconds and runs each probe on its own cadence, faster while a run is open. `runwatch service install` is user level on every OS:

| OS | What it installs | Needs |
|---|---|---|
| macOS | a launchd user agent in `~/Library/LaunchAgents/` | no `sudo` |
| Linux | a systemd user unit in `~/.config/systemd/user/` | no `sudo` |
| Windows | a per-user Task Scheduler logon task (a per-user Run key if Task Scheduler refuses) | no admin |

`runwatch service install --dry-run` prints the file and the commands first. A session does not have to babysit anything: the daemon keeps watching and pushing whether or not anyone runs `runwatch tail --follow`.

## Alerts on your phone

Add a hook to `watch.ini` (`runwatch config` prints its path). The hook is any executable. It gets the sentence on **stdin** and `RUNWATCH_SEVERITY`, `RUNWATCH_KEY`, `RUNWATCH_STATE` in its environment. No shell, 10-second timeout.

```ini
[sink.push]
type         = command
cmd          = ~/.local/bin/push-ntfy
min          = warn
states       = NEW, UP, STILL-crit, CLEAR-crit
max_per_hour = 6
quiet_hours  = 23:00-07:00 crit-only
```

Two example hooks. They are examples, not part of run-watcher; the secret stays in the hook's own environment or the OS keychain, **never in `watch.ini`** (`runwatch doctor` warns if it finds one there).

```sh
#!/bin/sh
# push-ntfy (example): topic from the environment, else the macOS keychain
topic="${NTFY_TOPIC:-$(security find-generic-password -s ntfy-topic -w)}"
exec curl -fsS -H "Title: run-watcher $RUNWATCH_SEVERITY" -d @- "https://ntfy.sh/$topic"
```

```sh
#!/bin/sh
# push-pushover (example): token and user key from the environment
exec curl -fsS --form-string "token=$PUSHOVER_TOKEN" --form-string "user=$PUSHOVER_USER" \
  --form-string "message=$(cat)" https://api.pushover.net/1/messages.json
```

Then `runwatch test-alert --push` and watch it arrive before the run starts.

## Commands

```bash
runwatch status                       # one look: usage pace, who is spending, host, runs, brakes (exit 0 / 10 WARN / 20 CRIT)
runwatch status --only host           # one group: usage, spend, host, runs or ext
runwatch explain usage.pace:claude    # why one alert fired (or `explain last`)
runwatch run start NAME --budget claude:+20 --until 07:00   # a named budget (--until HH:MM, +6h, ISO, or reset); also --plan, --worktree, --lane, --pid, --workflow
runwatch run start NAME --until +6h --lane 'out/*.json'     # watch only, no budget agreed: no pace line; lanes, worktrees, PIDs and the brake (--until is required)
runwatch run list | show NAME | end NAME                    # open runs · one run · target vs actual, then archive
runwatch brake set NAME|all [--hold] --why "..."            # a human decides (agents add --owner-said "...")
runwatch brake lift NAME|all [--hold]
runwatch brake check NAME             # exit 0 go, 30 hold, 31 stop (what every agent runs)
runwatch brake list
runwatch daemon [--ensure] [--stop] [--every 30] [--idle-exit 90m]  # the long-running watcher, one per user
runwatch service install | uninstall | status               # start it at login, user level only
runwatch tail --follow --min warn     # alert lines for a session monitor (--since 30m, --for 30m implies --follow)
runwatch test-alert --push            # one INFO line through every sink, and the phone hook
runwatch replay DIR --start PCT --reset ISO                 # replay Claude logs (--every 15m, --since, --until)
runwatch config                       # path to watch.ini (--show prints it)
runwatch install --hooks [--write user|local|FILE]          # Claude Code hooks: print the settings fragment, or merge it into one file
runwatch-hook pre-tool | session-start | prompt             # what those hooks run (Claude Code's hook JSON on stdin; always exit 0)
runwatch hook pre-tool | session-start | prompt             # the same code through the CLI, for trying a hook by hand
runwatch doctor                       # check CLI, PATH, skills, config, probes, daemon, service, push hook, Claude Code hooks
runwatch update                       # pull latest (git install) and re-sync all skill copies
runwatch uninstall --hooks            # take runwatch's hook entries out of Claude Code's settings, nothing else
runwatch uninstall                    # remove managed skills, runwatch's hook entries & CLI link (--purge also removes watch.ini, state, cache, and checkout)
```

Every command takes `--json` and `--config PATH`; probe commands (`status`, `explain`, `doctor`, `run start`/`end`) also take `--fresh` (ignore probe caches).

## What it does not do & privacy

- **Never pulls the brake.** Not at CRIT, not at 1 GB of disk. It repeats the suggestion every 15 minutes; a human runs it.
- **Never kills or pauses a process.** It tells you a lane is stuck. What happens next is yours.
- **Never deletes, moves or edits files** — not to free disk, not in a worktree, not a run's output.
- **Changes Claude Code's settings only when you ask.** `runwatch install --hooks` prints; only `--write` merges into a settings file (with a backup in the state folder), and `runwatch uninstall --hooks` takes out runwatch's own entries and nothing else.
- **Never spends model tokens.** Usage probes are the vendor CLIs' own zero-token usage commands; everything else is local files and OS calls.
- **No cloud, no telemetry, no listening socket.** Nothing leaves the machine except the alert sentence, and only to a hook you set up.
- **No `sudo`, no system daemon, no admin.** The service is per user on macOS, Linux and Windows, and only on your own `runwatch service install`.
- **Not a replacement for run-planner, and it does not pick models.** It reads run-planner's pools, budgets and plan JSON when they exist, and never writes them.
- **Does not see what is not on this machine.** Usage from other machines, web chats and cloud sessions is not in local logs; the next real reading corrects the estimate, and `explain` says so.
- **Platform notes:** host health is read on macOS, Linux and Windows. Windows has no load average (it uses percent CPU busy) and no thermal reading. Burn from local logs is Claude Code only; Codex, `agy` and Grok use plan readings. Grok has no usage command and uses run-planner's manual budget.

Where things live: settings in `~/.config/run-watcher/watch.ini`; alerts, state, runs and brakes in `~/.local/state/run-watcher/`; probe caches in `~/.cache/run-watcher/`. With the hooks wired, each Claude Code session keeps a few small notes (the runs it joined, where its last prompt left off, which brake it was told about) in `~/.local/state/run-watcher/hook-sessions/`, which are forgotten after two weeks untouched. A hook that fails writes its traceback to `~/.local/state/run-watcher/crash.log`, and the copies of settings files from before `--write` changed them are in `~/.local/state/run-watcher/hook-backups/`.

## Development & Tests

Python 3.9+, standard library only. Use `RUNWATCH_USER_HOME` (or `RUNWATCH_HOME` / `RUNWATCH_STATE` / `RUNWATCH_CACHE`) to isolate state during testing, or `./bin/runwatch install --dev` to link a local checkout.

```bash
python3 -m unittest discover -s tests -v
python3 scripts/privacy_lint.py          # no home paths, no e-mail addresses in tracked files
```

---

<p align="center">
  <sub>MIT License · the run-watcher authors · sibling of <a href="https://github.com/k4snyder/run-planner">run-planner</a></sub>
</p>

## Releases

To release, bump `version` in `pyproject.toml` (and the matching version strings) in a pull request. Once it is merged and the tests pass on `main`, the Release workflow tags that commit `vX.Y.Z` and publishes a release listing the pull requests since the last one. Commits that keep the version release nothing. Once PyPI publishing is switched on (the repository variable `PYPI_PUBLISH=true`), the same release is also uploaded to PyPI.

The guide is published at https://k4snyder.github.io/run-watcher/ whenever `guide.html` changes on `main`.

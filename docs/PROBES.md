# Probes and alert keys

A probe is `read(ctx)` (touches the machine; the only part that runs commands) plus `judge(reading, ctx)` (pure; every threshold lives here and is unit-tested from fixtures) plus a one-line `summary`. A finding is `{key, severity, sentence, facts, suggest}`; `runwatch explain KEY` prints its facts.

Reads fail soft: an error becomes `probe.failed:<name>` (INFO, WARN after 3 in a row). Cadence has two speeds: **active** (a run is open, or an agent log was written in the last 15 min) and **idle**. All thresholds are in `watch.ini` (seeded from `src/runwatch/assets/watch.example.ini`).

| Probe | Groups | Cadence (active / idle) | Module |
|---|---|---|---|
| `usage` | usage | 15 min / 60 min (`probe_active`, `probe_idle`) | `probes/usage.py` |
| `logs` | usage, spend, runs | 2 min / 10 min (`logs_active`, `logs_idle`) | `probes/ledger.py` |
| `host` | host | 60 s / 5 min (`host_active`, `host_idle`) | `probes/host.py` + `host_macos.py`, `host_linux.py`, `host_windows.py` |
| `lanes` | runs | 60 s, active only | `probes/run_health.py` |
| `worktrees` | runs | 5 min, active only | `probes/run_health.py` |
| `<name>` from `[probe.<name>]` | ext | `every` | `probes/command.py` |

## Keys

| Key | Severity | Fires when | Config |
|---|---|---|---|
| `usage.reserve:<pool>` | WARN | a window is under the pool's reserve | pool `reserve` (15) |
| `usage.stale:<pool>` | WARN / INFO | newest real reading older than 2 h while a run with a budget is open (WARN), or manual budget older than 7 days (INFO) | `[usage] stale_reading` |
| `usage.window5h:<pool>` | WARN | a 5-hour window under 10% left, resetting more than 60 min away | `[usage] window5h_low` |
| `usage.on_credits:<pool>` | INFO / WARN | Codex past its plan limit on bought credits / under `min_credits` | pool `min_credits` |
| `usage.rate:<pool>` | CRIT | Claude burn over the last hour above the ceiling | `[usage] rate_max` (4 pts/h) |
| `usage.runout:<pool>` | CRIT | at this rate the plan hits 100% more than 60 min before its reset | `[usage] runout_margin` |
| `usage.pace:<pool>` | WARN | burn over 1.5x the run's pace line for 20 min and the projection crosses the stop line before the run ends | `[usage] pace_factor` |
| `usage.behind:<pool>` | INFO | more than 25% of the budget behind the hourly checkpoint (room to add lanes) | |
| `goal.behind:<pool>` | WARN (INFO from local logs) | spend goal: run-planner's verdict is behind and more than 10 points of the target would be unused at the deadline, once the goal is 30 min old and the burn was measured after it was set | `[usage] goal_short` (10), `goal_grace` (30 min) |
| `goal.early:<pool>` | INFO | spend goal: run-planner's verdict is early by more than 30 min | `[usage] goal_early` (30 min) |
| `goal.reached:<pool>` | INFO | spend goal: the pool is already at or past its target | |
| `budget.no_new_work:<run>` | WARN | plan (or the 5h window, for a 5h budget) at the run's no-new-work line | run file |
| `budget.stop:<run>` | CRIT | at the run's stop line | run file |
| `spend.reload_share` | WARN | cache reloads 20%+ of the last hour's cost | `[spend] reload_share` |
| `spend.idle_big:<agent>` | WARN | a live agent over 200k context idle 4+ min | `[spend] idle_ctx_k`, `idle_min` |
| `spend.context:<agent>` | WARN | a live agent over 300k tokens of context | `[spend] context_warn_k` |
| `runs.agent_quiet:<run>` | WARN | open run, none of its agents wrote for 15 min (counted from run start if none ever wrote) | `[runs] agent_quiet` |
| `runs.brake_ignored:<run>` | WARN / CRIT | a stop brake applied 10 / 20 min and the run's agents still write | `[runs] brake_ignored` |
| `runs.lane_quiet:<lane>` | WARN / CRIT | a lane's output has not grown for 10 / 20 min (tracked via `--lane`; works with or without `.pid` sidecars). A lane that [counts as finished](#when-a-lane-counts-as-finished) is not flagged | `[runs] lane_quiet_*` |
| `runs.lane_empty:<lane>` | WARN | lane exited (or aged empty) and its result is empty (0 bytes, `{}`, `[]`, bad JSON, empty `result`) | |
| `runs.lane_dead:<lane>` | WARN | tracked `--pid` or `<stem>.pid` sidecar process is gone without a valid result file | |
| `runs.lane_failed:<lane>` | WARN | the lane's final result says it failed (an `error…` subtype, `is_error` true, or a failed `status` or `state`); see [when a lane counts as finished](#when-a-lane-counts-as-finished) | |
| `runs.no_commit:<worktree>` | WARN / CRIT | no commit for 45 / 90 min | `[runs] no_commit_*` |
| `runs.stalled:<worktree>` | WARN | dirty tree, no file changed in 30 min | `[runs] stalled_min` |
| `host.disk:<volume>` | WARN / CRIT | free space under **both** lines of a level: WARN under 25 GB and under 10%, CRIT under 15 GB and under 5%, so big and small disks both behave. A line set to 0 is not used | `[host] disk_*` |
| `host.disk_trend:<volume>` | WARN | the last 30 min's fall reaches the CRIT level (under both its lines) within 2 h | |
| `host.memory` | WARN / CRIT | memory free under 20% / 15% | `[host] mem_*` |
| `host.memory_pressure` | WARN / CRIT | Linux PSI some avg60 > 10 / full avg60 > 5 | |
| `host.swap`, `host.swap_rise` | WARN | Linux/Windows: swap (page file) over 80% used; macOS: swap over `swap_used_warn_gb` (default 6 GB, since `dynamic_pager` allocates 1 GB chunks on demand) or high swap with low free memory; or swap up 2 GB in 15 min on any OS | `[host] swap_*` |
| `host.thermal` | WARN / CRIT | macOS thermal warning or speed limit < 100 / < 70; Linux 90 / 95 °C | `[host] temp_*` |
| `host.throttle` | WARN | Linux clock under 60% of max for 5 min under load | |
| `host.load` | WARN / CRIT | 5-min load over 2 / 4 per core, sustained (or absolute `load_warn`/`load_crit`) | `[host] load_*` |
| `host.cpu` | WARN / CRIT | Windows: CPU busy % sustained | `[host] cpu_busy_*` |
| `host.battery` | WARN / CRIT | on battery during an active run / under 20% | |
| `host.sleep` | INFO | nothing holds off idle sleep on battery during an active run | |
| `ext.<probe>.<key>` | as printed | a command probe printed it | `[probe.<name>]` |
| `probe.failed:<name>` | INFO / WARN | a read failed (WARN after 3 in a row) | |

### When a lane counts as finished

With no PID to ask, a lane's file is the only evidence. `runs.lane_quiet` skips a lane whose file is a complete final result:

- one whole JSON object with a non-empty `result`, `output` or `response` (or `"type": "result"`);
- JSON lines (any `.jsonl` file, or a file that only parses line by line) whose last line has a non-empty `result` or `"type": "result"`. A last line that only carries `output` or `response` is a stream still in flight.

A document that says it is still going is never final, whatever else it holds: `done`, `finished`, `complete` or `completed` is `false`, or `status` or `state` is one of `running`, `in_progress`, `pending`, `queued`, `started`, `starting`, `streaming`, `working`, `processing`. So a progress file rewritten in place, or the first line of a stream, keeps the quiet check.

A final result that says it failed is finished and never ok. It raises `runs.lane_failed`, and the status line says the lane ended with an error: a `subtype` that starts with `error`, `is_error` true, or a `status` or `state` of `error`, `errored`, `failed`, `failure`, `timeout`, `timed_out`, `cancelled`, `canceled` or `aborted`.

Plain text, a JSON document without a result (a progress file), an empty result, and a lane whose own `.pid` sidecar process is alive keep the quiet check. A file over 1 MB is judged by its last complete line only, so a larger one-document result still needs a `.pid` sidecar or `--pid`. A lane that rewrites a whole JSON document with a result in it while it is still working, and does not say that it is still going, looks finished: give it a `.pid` sidecar.

## Usage goals

A pool can carry a spend goal from run-planner's `goals.ini` (`runplan goal POOL spend --by ...`), read only. A goal
is active when `mode = spend`, `0 < to <= 100` and `by` is a future ISO time; anything else is no goal. With no
active goal nothing changes. With one:

- `usage.reserve:<pool>` keeps `min(reserve, 100 - to)` percent, never more than the reserve (nothing at `to = 100`).
- `usage.rate:<pool>` and `usage.runout:<pool>` are not emitted: a fast burn is the plan.
- One judge. When `runplan usage --json` carries a verdict for the same goal (same `to` and deadline), the
  watcher raises the findings from it, for every pool with a goal. Its burn comes from real plan readings, so
  it counts other machines and cloud sessions. `goal_short` and `goal_early` are notification floors on top of
  that verdict: `goal.behind` only past `goal_short` unused points, `goal.early` only past `goal_early` minutes.
  `goal_grace` holds `goal.behind` back until the goal is that old (from its `set` time), since the owner
  declares the sprint before the lanes start. `goal.behind` also waits until run-planner's burn was measured
  entirely after `set` (its span, `rate_span_s`, starts at or after `set`): run-planner looks back at least an
  hour, so a burn that reaches back before `set` counts time before the lanes started and reads low. An
  unreadable or future `set` holds nothing.
- Without a matching planner verdict (no `runplan` on PATH, or a verdict for a different goal), or when its
  verdict is unknown (no burn measured yet), the `logs` probe judges the log pool (probe `claude`) from this
  machine's last-hour burn. That rate misses other machines, so its `goal.behind` is INFO, and it waits until
  an hour after `set`, when that hour is all the sprint's. Other pools then get `goal.reached` only.
- When the deadline passes, `goal.*` keys retire without a "back under the line" notice, and a finding still
  carried from an earlier probe run is dropped, not repeated as a reminder.
- Everything else (stale readings, credits, the 5-hour window, spend, runs, named-run budgets) is unchanged.

## Command probes

```ini
[probe.my-lanes]
type  = command
cmd   = /path/to/lane-status --findings-json
every = 120
```

The command prints JSON lines `{"key": "...", "severity": "info|warn|crit", "sentence": "...", "suggest": "..."}` or `{"key": "...", "clear": true}`. No shell, 20 s timeout, output capped at 64 KB, keys prefixed `ext.<probe>.`.

## Adding a built-in probe

1. Add `read`, `judge`, `summary` to a module under `src/runwatch/probes/` and list it in that module's `PROBES`.
2. Keep `judge` pure: everything it needs goes into the reading.
3. Add the module name to `MODULES` in `probes/__init__.py` if it is new.
4. Test the judge from fixtures (`tests/fixtures/<os>/`), at, below and above each line.

"""runwatch: watches a long multi-agent run while it goes (usage pace, host health, stuck lanes, the brake)."""
import os
from pathlib import Path

__version__ = "0.3.0"

ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def user_home():
    return Path(os.environ.get("RUNWATCH_USER_HOME") or Path.home()).expanduser()


def claude_config_dir():
    """Claude Code's own folder: CLAUDE_CONFIG_DIR when it names an absolute path (Claude Code then reads the user's
    settings there), else ~/.claude. Under RUNWATCH_USER_HOME (tests, CI smoke) a CLAUDE_CONFIG_DIR outside that home
    is ignored, so a sandbox never reaches the real one."""
    home = user_home()
    raw = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.is_absolute():
            if not os.environ.get("RUNWATCH_USER_HOME"):
                return p
            h, c = (os.path.normcase(os.path.abspath(str(x))) for x in (home, p))
            try:
                if os.path.commonpath([h, c]) == h:
                    return p
            except ValueError:  # another drive on Windows
                pass
    return home / ".claude"


def _xdg(var, *default_parts):
    """XDG base dir, unless RUNWATCH_USER_HOME sandboxes everything under a fake home (tests, CI smoke)."""
    val = os.environ.get(var)
    if val and not os.environ.get("RUNWATCH_USER_HOME"):
        return Path(val).expanduser()
    return user_home().joinpath(*default_parts)


def config_dir():
    env = os.environ.get("RUNWATCH_HOME")
    return Path(env).expanduser() if env else _xdg("XDG_CONFIG_HOME", ".config") / "run-watcher"


def state_dir():
    env = os.environ.get("RUNWATCH_STATE")
    return Path(env).expanduser() if env else _xdg("XDG_STATE_HOME", ".local", "state") / "run-watcher"


def cache_dir():
    env = os.environ.get("RUNWATCH_CACHE")
    return Path(env).expanduser() if env else _xdg("XDG_CACHE_HOME", ".cache") / "run-watcher"


def data_dir():
    env = os.environ.get("RUNWATCH_DATA_DIR")
    return Path(env).expanduser() if env else user_home() / ".local" / "share" / "run-watcher"


def bin_dir():
    env = os.environ.get("RUNWATCH_BIN_DIR")
    return Path(env).expanduser() if env else user_home() / ".local" / "bin"


def runplan_home():
    """run-planner's config dir (its picks.ini and budgets.ini), read only."""
    env = os.environ.get("RUNPLAN_HOME")
    if env:
        return Path(env).expanduser()
    base = Path(os.environ.get("RUNPLAN_USER_HOME") or os.environ.get("RUNWATCH_USER_HOME") or Path.home()).expanduser()
    return base / ".config" / "run-planner"

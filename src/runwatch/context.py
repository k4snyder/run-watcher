"""The context every probe gets: config, time, open runs, pools, brake dir, injected runner/which, daemon state."""
import os
import shutil
import subprocess
import sys
import time

from . import state_dir
from .config import load_pools
from .runs import list_runs, load_run

ACTIVE_WINDOW_S = 15 * 60


def make_ctx(cfg, now=None, run=None, fresh=False, runner=None, which=None, state=None, platform=None):
    now = time.time() if now is None else now
    runs = [load_run(run)] if run else list_runs()
    pools, pools_src = load_pools(cfg)
    st = state if state is not None else {}
    last = st.get("last_activity") or 0
    return {
        "cfg": cfg, "now": now, "runs": runs, "run": runs[0] if run else None, "pools": pools, "pools_src": pools_src,
        "fresh": fresh, "brake_dir": cfg.brake_dir(), "state_dir": state_dir(), "state": st,
        "runner": runner or subprocess.run, "which": which or shutil.which,
        "platform": platform or sys.platform, "os_name": os.name,
        "active": bool(runs) or (now - last) < ACTIVE_WINDOW_S,
    }

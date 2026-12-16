"""Test sandbox: every run-watcher path points into one temp dir before the package is imported."""
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
TMP = Path(tempfile.mkdtemp(prefix="runwatch-test-"))
os.environ["RUNWATCH_USER_HOME"] = str(TMP)
os.environ["RUNWATCH_HOME"] = str(TMP / "config")
os.environ["RUNWATCH_STATE"] = str(TMP / "state")
os.environ["RUNWATCH_CACHE"] = str(TMP / "cache")
os.environ["RUNPLAN_HOME"] = str(TMP / "runplan-config")
os.environ.pop("RUNWATCH_DAEMON", None)
os.environ.pop("CLAUDE_CONFIG_DIR", None)  # the real Claude Code folder stays out of reach
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

NOW = 1796750000.0  # 2026-12-08 ~12:00 UTC


def fresh_state():
    """Empty the state dir (brakes, runs, alerts) between tests."""
    for sub in ("state", "config"):
        shutil.rmtree(TMP / sub, ignore_errors=True)


class FakeRun:
    """A stand-in for subprocess.run that records calls and returns canned output."""

    def __init__(self, outputs=None, returncode=0, exc=None):
        self.calls = []
        self.outputs = outputs or {}
        self.returncode = returncode
        self.exc = exc

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw))
        if self.exc:
            raise self.exc
        key = " ".join(argv[:3])
        out = next((v for k, v in self.outputs.items() if key.startswith(k) or " ".join(argv).startswith(k)), "")

        class R:
            pass
        r = R()
        r.returncode = self.returncode
        r.stdout = out
        r.stderr = ""
        return r

import os
import re
import unittest
from pathlib import Path

import helpers  # noqa: F401
from helpers import ROOT, TMP, fresh_state

from runwatch import brake
from runwatch.brake import BrakeRefused, check, lift_brake, list_brakes, set_brake

D = TMP / "state" / "brake"


class Brake(unittest.TestCase):
    def setUp(self):
        fresh_state()

    def test_exit_codes(self):
        self.assertEqual(check(D, "night"), 0)
        set_brake(D, "night", hold=True, why="pace", yes=True, isatty=True)
        self.assertEqual(check(D, "night"), 30)
        self.assertEqual(check(D, "other"), 0)
        set_brake(D, "all", why="disk", yes=True, isatty=True)
        self.assertEqual(check(D, "other"), 31)
        self.assertEqual(check(D, "night"), 31)  # stop wins over hold
        lift_brake(D, "all", yes=True, isatty=True)
        self.assertEqual(check(D, "night"), 30)
        set_brake(D, "all", hold=True, why="x", yes=True, isatty=True)
        self.assertEqual(check(D, "other"), 30)

    def test_old_text_brake_counts(self):
        D.mkdir(parents=True)
        (D / "night").write_text("2026-11-18T10:00:00Z usage\n")
        self.assertEqual(check(D, "night"), 31)
        self.assertEqual(list_brakes(D)[0]["why"], "2026-11-18T10:00:00Z usage")

    def test_record_is_one_json_line(self):
        p = set_brake(D, "night", why="pace", owner_said="yes hold it", isatty=False)
        import json
        rec = json.loads(p.read_text())
        self.assertEqual(rec["level"], "stop")
        self.assertEqual(rec["owner_said"], "yes hold it")
        self.assertIn("set", (TMP / "state" / "brakes.log").read_text())

    def test_non_tty_needs_owner_said(self):
        with self.assertRaises(BrakeRefused):
            set_brake(D, "night", why="pace", isatty=False)
        set_brake(D, "night", why="pace", isatty=False, owner_said="go ahead")
        with self.assertRaises(BrakeRefused):
            lift_brake(D, "night", isatty=False)

    def test_tty_asks(self):
        with self.assertRaises(BrakeRefused) as cm:
            set_brake(D, "night", why="pace", isatty=True, ask=lambda q: "n")
        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(check(D, "night"), 0)
        set_brake(D, "night", why="pace", isatty=True, ask=lambda q: "y")
        self.assertEqual(check(D, "night"), 31)

    def test_tty_with_owner_said_does_not_prompt_and_records_agent(self):
        import json

        def should_not_ask(q):
            raise AssertionError(f"unexpected prompt: {q}")

        p = set_brake(D, "night", hold=True, why="pace", owner_said="yes hold it", isatty=True, ask=should_not_ask)
        self.assertEqual(check(D, "night"), 30)
        rec = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(rec["by"], "agent")
        self.assertEqual(rec["owner_said"], "yes hold it")

        lifted = lift_brake(D, "night", hold=True, owner_said="resume now", isatty=True, ask=should_not_ask)
        self.assertIsNotNone(lifted)
        self.assertEqual(check(D, "night"), 0)
        log_lines = (TMP / "state" / "brakes.log").read_text(encoding="utf-8").splitlines()
        last = json.loads(log_lines[-1])
        self.assertEqual(last["action"], "lift")
        self.assertEqual(last["by"], "agent")

    def test_refused_under_daemon(self):
        os.environ["RUNWATCH_DAEMON"] = "1"
        try:
            with self.assertRaises(BrakeRefused):
                set_brake(D, "night", why="x", yes=True, isatty=True, owner_said="y")
            # Even when no brake file exists, lift_brake must refuse under RUNWATCH_DAEMON=1
            with self.assertRaises(BrakeRefused):
                lift_brake(D, "night", yes=True, isatty=True, owner_said="y")
        finally:
            del os.environ["RUNWATCH_DAEMON"]
        self.assertFalse(D.exists() and any(D.iterdir()))

    def test_bad_names(self):
        for bad in ("", "a/b", "../x", "x.hold", "x" * 41, "a b"):
            with self.assertRaises(BrakeRefused):
                check(D, bad)

    def test_only_brake_and_cli_import_the_writer(self):
        src = ROOT / "src" / "runwatch"
        offenders = []
        for p in src.rglob("*.py"):
            if p.name in ("brake.py", "cli.py"):
                continue
            text = p.read_text(encoding="utf-8")
            if re.search(r"\b(set_brake|lift_brake)\b", text):
                offenders.append(str(p.relative_to(src)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()

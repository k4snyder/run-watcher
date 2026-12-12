#!/usr/bin/env python3
"""Fail if tracked files carry personal data: home paths other than the example user, or e-mail addresses.

  python3 scripts/privacy_lint.py          # lint the files git tracks (or every file when not in git)
Allowed: /Users/example, /home/example, C:\\Users\\example, and e-mail addresses in LICENSE.
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_SUFFIX = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pyc"}
RULES = [
    ("home path", re.compile(r"/Users/(?!example\b|<|\$|\{|USER\b|name\b)[A-Za-z0-9._-]+")),
    ("home path", re.compile(r"/home/(?!example\b|<|\$|\{|runner\b|USER\b|name\b)[A-Za-z0-9._-]+")),
    ("home path", re.compile(r"[A-Za-z]:\\\\?Users\\\\?(?!example\b|<|%|\{|Public\b|name\b)[A-Za-z0-9._-]+", re.I)),
    ("e-mail", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
]
EMAIL_OK = {"noreply@anthropic.com"}


def files():
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True)
        return [ROOT / p for p in out.stdout.decode().split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in ROOT.rglob("*") if p.is_file() and ".git" not in p.parts]


def main():
    bad = []
    for p in files():
        if p.suffix.lower() in SKIP_SUFFIX or not p.is_file():
            continue
        rel = p.relative_to(ROOT).as_posix()
        if rel == "scripts/privacy_lint.py":
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for what, rx in RULES:
                for m in rx.finditer(line):
                    if what == "e-mail" and (rel == "LICENSE" or m.group(0) in EMAIL_OK):
                        continue
                    bad.append(f"{rel}:{n}: {what}: {m.group(0)}")
    for b in bad:
        print(b)
    print(f"privacy lint: {'FAIL' if bad else 'PASS'} ({len(bad)} finding{'s' if len(bad) != 1 else ''})")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

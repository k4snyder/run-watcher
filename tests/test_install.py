import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import helpers  # noqa: F401
from helpers import ROOT

from runwatch import install as installer


class SkillRender(unittest.TestCase):
    def test_bare_command_kept(self):
        text = installer.render_skill_md("runwatch")
        self.assertIn("runwatch status", text)
        self.assertIn("github.com/k4snyder/run-watcher", text)
        self.assertNotIn("github.com/" + "OW" + "NER/", text)
        # Install line must live in the Markdown body (not reference stripped frontmatter).
        body = text.split("---", 2)[2]
        self.assertIn("git clone https://github.com/k4snyder/run-watcher.git", body)
        self.assertNotIn("in `compatibility` above", body)

    def test_full_path_rewrites_commands_not_prose(self):
        text = installer.render_skill_md("/opt/rw/bin/runwatch")
        self.assertIn("`/opt/rw/bin/runwatch brake check", text)
        self.assertIn("/opt/rw/bin/runwatch run start", text)
        self.assertNotIn("`runwatch status", text)
        self.assertNotIn("If `runwatch` is not on `PATH`", text)
        self.assertIn("name: run-watcher", text)


class InstallLifecycle(unittest.TestCase):
    def test_self_homing_install_survives_source_deletion_and_handles_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            tmp_clone = root / "tmp-clone"
            shutil.copytree(ROOT / "bin", tmp_clone / "bin")
            shutil.copytree(ROOT / "src", tmp_clone / "src",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": os.path.dirname(sys.executable),  # ~/.local/bin intentionally NOT on PATH
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)
            env.pop("RUNWATCH_DATA_DIR", None)
            env.pop("RUNWATCH_BIN_DIR", None)

            r = subprocess.run(
                [sys.executable, str(tmp_clone / "bin" / "runwatch"), "install", "--all", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            info = json.loads(r.stdout)
            self.assertEqual(info["cli"]["mode"], "self-homed")
            self.assertFalse(info["cli"]["on_path"])
            self.assertEqual(len(info["skills"]), 4)

            # Delete the temporary clone — installed binary and skills must still work!
            shutil.rmtree(tmp_clone)
            installed_bin = Path(info["cli"]["cli_path"])
            self.assertTrue(installed_bin.exists())

            # Because ~/.local/bin wasn't on PATH, SKILL.md must wire the full binary path (real file, not symlink)
            agy_skill = fake_home / ".gemini" / "config" / "skills" / "run-watcher"
            self.assertFalse(agy_skill.is_symlink())
            skill_text = (agy_skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn(info["cli"]["skill_cmd"], skill_text)
            self.assertIn("license: MIT", skill_text)

            # Installed CLI runs doctor cleanly after tmp_clone deletion
            doc = subprocess.run(
                [str(installed_bin), "doctor", "--no-probes", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            rep = json.loads(doc.stdout)
            self.assertTrue(rep["config_ok"])
            self.assertTrue(all(c["current"] for c in rep["clis"]))

            # When ~/.local/bin IS on PATH, re-running install switches SKILL.md to bare `runwatch`
            env_with_path = {**env, "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{env['PATH']}"}
            subprocess.run([str(installed_bin), "install", "--all"], env=env_with_path, check=True,
                           stdout=subprocess.DEVNULL)
            skill_text2 = (agy_skill / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("runwatch status", skill_text2)
            self.assertNotIn(str(fake_home), skill_text2)

            # Uninstall cleans skills and CLI link, keeps watch.ini unless --purge
            subprocess.run([str(installed_bin), "uninstall"], env=env_with_path, check=True,
                           stdout=subprocess.DEVNULL)
            self.assertFalse(agy_skill.exists())
            self.assertFalse(installed_bin.exists())
            self.assertTrue((fake_home / ".config" / "run-watcher" / "watch.ini").exists())

    def test_project_install_creates_real_copies_for_claude_and_agents(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            proj = root / "my-proj"
            proj.mkdir()
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--project", str(proj), "--dev"],
                env=env, capture_output=True, text=True, check=True,
            )
            for rel in (".claude/skills/run-watcher", ".agents/skills/run-watcher"):
                d = proj / rel
                self.assertTrue(d.is_dir())
                self.assertFalse(d.is_symlink())
                self.assertTrue((d / "SKILL.md").exists())
            # Uninstall --project removes them cleanly
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "uninstall", "--project", str(proj)],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertFalse((proj / ".claude/skills/run-watcher").exists())
            self.assertFalse((proj / ".agents/skills/run-watcher").exists())

    def test_uninstall_never_deletes_unowned_data_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            precious = root / "precious"
            precious.mkdir()
            (precious / "important.txt").write_text("keep me", encoding="utf-8")
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "RUNWATCH_DATA_DIR": str(precious),
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "uninstall", "--purge"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue((precious / "important.txt").exists())

    def test_project_install_blocks_symlink_escape_and_non_symlink_bin_clobber(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            proj = root / "untrusted"
            outside = root / "outside"
            outside.mkdir()
            secret = outside / "zshrc"
            secret.write_text("original", encoding="utf-8")
            proj.mkdir()
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)
            try:
                os.symlink(outside, proj / ".claude")
                has_symlink = True
            except OSError:
                has_symlink = False
            if has_symlink:
                r = subprocess.run(
                    [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--project", str(proj), "--dev"],
                    env=env, capture_output=True, text=True,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertEqual(secret.read_text(encoding="utf-8"), "original")

            # Existing unmanaged file at ~/.local/bin/runwatch(.cmd) must not be overwritten
            fake_home2 = root / "home2"
            bdir = fake_home2 / ".local" / "bin"
            bdir.mkdir(parents=True)
            other = bdir / ("runwatch.cmd" if os.name == "nt" else "runwatch")
            other.write_text("unrelated binary", encoding="utf-8")
            env2 = {**env, "HOME": str(fake_home2), "USERPROFILE": str(fake_home2), "RUNWATCH_USER_HOME": str(fake_home2)}
            r2 = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--dev"],
                env=env2, capture_output=True, text=True,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertEqual(other.read_text(encoding="utf-8"), "unrelated binary")

    def test_update_preserves_dev_mode(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)
            ins = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--dev", "--all", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            cli_bin = json.loads(ins.stdout)["cli"]["cli_path"]
            r = subprocess.run(
                [cli_bin, "update", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            info = json.loads(r.stdout)
            self.assertEqual(info["cli"]["mode"], "dev")
            if os.name != "nt":
                self.assertEqual(Path(cli_bin).resolve(), (ROOT / "bin" / "runwatch").resolve())

    def test_install_dry_run_and_foreign_skill_guard_and_doctor_fixes(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": os.path.dirname(sys.executable),
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE"):
                env.pop(k, None)

            # --dry-run must write zero files
            dr = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--all", "--dry-run", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(dr.stdout)["dry_run"])
            self.assertFalse((fake_home / ".local").exists())
            self.assertFalse((fake_home / ".config").exists())
            self.assertFalse((fake_home / ".claude").exists())

            # Doctor before install prints DOCTOR: WARN and actionable fix: hints
            doc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "doctor", "--no-probes"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("DOCTOR: WARN", doc.stdout)
            self.assertIn("fix:", doc.stdout)

            # Pre-existing unmanaged skill directory must be protected unless --force is passed
            foreign = fake_home / ".claude" / "skills" / "run-watcher"
            foreign.mkdir(parents=True)
            (foreign / "SKILL.md").write_text("my hand-written skill", encoding="utf-8")
            blocked = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--cli", "claude", "--dev"],
                env=env, capture_output=True, text=True,
            )
            self.assertNotEqual(blocked.returncode, 0)
            self.assertEqual((foreign / "SKILL.md").read_text(encoding="utf-8"), "my hand-written skill")

            # Passing --force replaces it cleanly
            subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--cli", "claude", "--dev", "--force"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertTrue((foreign / ".runwatch-managed").exists())

    def test_detect_clis_agy_requires_config_or_antigravity(self):
        with tempfile.TemporaryDirectory() as td:
            h = Path(td)
            (h / ".gemini").mkdir()
            self.assertNotIn("agy", installer.detect_clis(home=h, installed_fn=lambda _: False))
            (h / ".gemini" / "config").mkdir()
            self.assertIn("agy", installer.detect_clis(home=h, installed_fn=lambda _: False))

            h2 = Path(td) / "h2"
            (h2 / ".gemini" / "antigravity").mkdir(parents=True)
            self.assertIn("agy", installer.detect_clis(home=h2, installed_fn=lambda _: False))

    def test_install_dev_clears_stale_self_homed_data_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            tmp_clone = root / "tmp-clone"
            shutil.copytree(ROOT / "bin", tmp_clone / "bin")
            shutil.copytree(ROOT / "src", tmp_clone / "src",
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR"):
                env.pop(k, None)
            subprocess.run([sys.executable, str(tmp_clone / "bin" / "runwatch"), "install"],
                           env=env, capture_output=True, text=True, check=True)
            ddir = fake_home / ".local" / "share" / "run-watcher"
            self.assertTrue((ddir / ".runwatch-managed").exists())
            subprocess.run([sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--dev"],
                           env=env, capture_output=True, text=True, check=True)
            self.assertFalse(ddir.exists())

    def test_project_install_receipt_off_path_and_doctor_project_skills(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            proj = root / "my-proj"
            proj.mkdir()
            env_off = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": os.path.dirname(sys.executable),
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR"):
                env_off.pop(k, None)
            ins = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "install", "--project", str(proj), "--dev"],
                env=env_off, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
            )
            self.assertNotIn("skills wired to full path", ins.stdout)
            self.assertIn("project skills keep bare `runwatch`", ins.stdout)
            expected_link = str(fake_home / ".local" / "bin" / ("runwatch.cmd" if os.name == "nt" else "runwatch"))
            self.assertIn(f"run `{expected_link} service install`", ins.stdout)
            self.assertIn(f"run `{expected_link} status`", ins.stdout)

            # Doctor run inside the project directory detects project skills and does not emit false skill:* warnings.
            env_on = {**env_off, "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{env_off['PATH']}"}
            doc = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "doctor", "--no-probes", "--json"],
                cwd=str(proj), env=env_on, capture_output=True, text=True, check=True,
            )
            rep = json.loads(doc.stdout)
            self.assertEqual(rep["status"], "PASS")
            self.assertEqual(rep["issues"], [])
            self.assertEqual({p["name"] for p in rep["project_skills"]}, {"claude", "agents"})

    def test_uninstall_purge_state_cache_and_warnings(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            env = {
                **os.environ,
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "RUNWATCH_USER_HOME": str(fake_home),
                "PATH": f"{fake_home / '.local' / 'bin'}{os.pathsep}{os.path.dirname(sys.executable)}",
            }
            for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR"):
                env.pop(k, None)
            st = fake_home / ".local" / "state" / "run-watcher"
            ca = fake_home / ".cache" / "run-watcher"
            st.mkdir(parents=True)
            ca.mkdir(parents=True)
            (st / "alerts.log").write_text("line\n", encoding="utf-8")
            (st / "service.json").write_text(json.dumps({"kind": "run-key", "path": "HKCU"}), encoding="utf-8")
            (ca / "usage.json").write_text("{}", encoding="utf-8")

            # Foreign symlink in bin_dir should be kept with a warning.
            if os.name != "nt":
                other_checkout = root / "other-checkout" / "bin"
                other_checkout.mkdir(parents=True)
                other_bin = other_checkout / "runwatch"
                other_bin.write_text("#!/bin/sh\n", encoding="utf-8")
                bdir = fake_home / ".local" / "bin"
                bdir.mkdir(parents=True)
                (bdir / "runwatch").symlink_to(other_bin)

            r = subprocess.run(
                [sys.executable, str(ROOT / "bin" / "runwatch"), "uninstall", "--purge", "--json"],
                env=env, capture_output=True, text=True, check=True,
            )
            info = json.loads(r.stdout)
            self.assertFalse(st.exists())
            self.assertFalse(ca.exists())
            self.assertTrue(any("service" in w for w in info["warnings"]))
            if os.name != "nt":
                self.assertTrue((fake_home / ".local" / "bin" / "runwatch").is_symlink())
                self.assertTrue(any("outside this checkout" in w for w in info["warnings"]))


class CliJsonDoctorAndGuards(unittest.TestCase):
    def _env(self, fake_home, on_path=True):
        path = os.path.dirname(sys.executable)
        if on_path:
            path = f"{fake_home / '.local' / 'bin'}{os.pathsep}{path}"
        env = {
            **os.environ,
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "RUNWATCH_USER_HOME": str(fake_home),
            "PATH": path,
        }
        for k in ("RUNWATCH_HOME", "RUNWATCH_STATE", "RUNWATCH_CACHE", "RUNWATCH_DATA_DIR", "RUNWATCH_BIN_DIR"):
            env.pop(k, None)
        return env

    def _run(self, env, *args, cwd=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin" / "runwatch"), *args],
            env=env, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def test_doctor_redacts_secret_checks_execs_and_dedups_service(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            env = self._env(fake_home)
            self._run(env, "install", "--dev", "--all")
            secret_tok = "sk-ant-api03-FAKE1234567890abcdef1234567890"
            nonexec = root / "noexec-hook.sh"
            nonexec.write_text("#!/bin/sh\ncat >/dev/null\n", encoding="utf-8")
            if os.name != "nt":
                os.chmod(nonexec, 0o644)
            cfgp = fake_home / ".config" / "run-watcher" / "watch.ini"
            cfgp.write_text(
                f"[sink.push]\ntype = command\ncmd = curl -H \"Authorization: Bearer {secret_tok}\" https://example.invalid\n"
                f"[probe.missing]\ntype = command\ncmd = {root / 'does-not-exist-probe'}\nevery = 60\n",
                encoding="utf-8",
            )
            txt = self._run(env, "doctor", "--no-probes")
            self.assertEqual(txt.returncode, 0)
            self.assertNotIn(secret_tok, txt.stdout)
            self.assertIn("config: warn", txt.stdout)
            self.assertIn("curl <redacted>", txt.stdout)
            self.assertIn("probe:missing", txt.stdout)
            self.assertIn("fix:", txt.stdout)
            # service: line must not repeat daemon running/not running
            svc_lines = [ln for ln in txt.stdout.splitlines() if ln.strip().startswith("service:")]
            self.assertTrue(svc_lines)
            self.assertNotIn("daemon", svc_lines[0])

            js = self._run(env, "doctor", "--no-probes", "--json")
            self.assertEqual(js.returncode, 0)
            self.assertNotIn(secret_tok, js.stdout)
            rep = json.loads(js.stdout)
            self.assertEqual(rep["status"], "WARN")
            self.assertIn("secret in config", rep["issues"])
            self.assertIn("probe:missing", rep["issues"])
            self.assertTrue(rep["push_redacted"])

            if os.name != "nt":
                cfgp.write_text(f"[sink.push]\ntype = command\ncmd = {nonexec}\n", encoding="utf-8")
                ne = self._run(env, "doctor", "--no-probes")
                self.assertIn("chmod +x", ne.stdout)
                self.assertIn("push hook", ne.stdout)

    def test_doctor_fails_exit_2_on_invalid_config_without_duplicate_prefix(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = self._env(fake_home)
            self._run(env, "install", "--dev", "--all")
            cfgp = fake_home / ".config" / "run-watcher" / "watch.ini"
            for bad_ini in (
                "[sink.push]\ntype = command\ncmd = /bin/true\nmin = bogus\n",
                "[sink.push]\ntype = command\ncmd = /bin/true\nmax_per_hour = 0\n",
                "[sink.push]\ntype = command\ncmd = /bin/true\nquiet_hours = 25:00-07:00\n",
            ):
                cfgp.write_text(bad_ini, encoding="utf-8")
                txt = self._run(env, "doctor", "--no-probes")
                self.assertEqual(txt.returncode, 2, msg=f"expected exit 2 for {bad_ini!r}, got {txt.returncode}: {txt.stdout}")
                self.assertNotIn("Traceback", txt.stdout + txt.stderr)
                self.assertIn("DOCTOR: FAIL", txt.stdout)
                cfg_lines = [ln for ln in txt.stdout.splitlines() if ln.strip().startswith("config:")]
                self.assertTrue(cfg_lines)
                self.assertNotIn("config: config:", cfg_lines[0])
                self.assertEqual(cfg_lines[0].count(str(cfgp)), 1)

                js = self._run(env, "doctor", "--no-probes", "--json")
                self.assertEqual(js.returncode, 2)
                self.assertNotIn("Traceback", js.stdout + js.stderr)
                rep = json.loads(js.stdout)
                self.assertEqual(rep["status"], "FAIL")
                self.assertIn("config", rep["issues"])
                self.assertTrue(rep["config_err"])

    def test_json_across_subcommands_and_brake_lift_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            env = self._env(fake_home)

            # config --json & --show --json
            r = self._run(env, "config", "--show", "--json")
            self.assertEqual(r.returncode, 0)
            c = json.loads(r.stdout)
            self.assertIn("path", c)
            self.assertIn("content", c)

            # explain error/empty payloads as JSON
            r = self._run(env, "explain", "last", "--json")
            self.assertEqual(r.returncode, 2)
            self.assertIn("error", json.loads(r.stdout))

            r = self._run(env, "explain", "nope.key", "--json")
            self.assertEqual(r.returncode, 2)
            self.assertIn("error", json.loads(r.stdout))

            # run show nonexistent --json
            r = self._run(env, "run", "show", "nonexistent", "--json")
            self.assertEqual(r.returncode, 2)
            self.assertIn("error", json.loads(r.stdout))

            # brake set/check/lift --json + opposite-level hint (exit 2)
            r = self._run(env, "brake", "set", "demo", "--hold", "--why", "pace", "--owner-said", "hold it", "--json")
            self.assertEqual(r.returncode, 0)
            self.assertTrue(json.loads(r.stdout)["set"])

            r = self._run(env, "brake", "check", "demo", "--json")
            self.assertEqual(r.returncode, 30)
            chk = json.loads(r.stdout)
            self.assertEqual(chk["level"], "hold")
            self.assertEqual(chk["code"], 30)

            # Lifting stop brake while hold is active -> exit 2 with hint!
            r = self._run(env, "brake", "lift", "demo", "--owner-said", "resume", "--json")
            self.assertEqual(r.returncode, 2)
            lift_err = json.loads(r.stdout)
            self.assertEqual(lift_err["active_level"], "hold")
            self.assertIn("--hold", lift_err["error"])

            r = self._run(env, "brake", "lift", "demo", "--hold", "--owner-said", "resume", "--json")
            self.assertEqual(r.returncode, 0)
            self.assertTrue(json.loads(r.stdout)["lifted"])

            # test-alert --json (ok) and --push --json (no hook -> rc=2, valid JSON)
            r = self._run(env, "test-alert", "--json")
            self.assertEqual(r.returncode, 0)
            self.assertTrue(json.loads(r.stdout)["sent"])

            r = self._run(env, "test-alert", "--push", "--json")
            self.assertEqual(r.returncode, 2)
            self.assertIn("error", json.loads(r.stdout))

            # tail --json outputs valid JSONL
            r = self._run(env, "tail", "--json")
            self.assertEqual(r.returncode, 0)
            lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
            self.assertTrue(lines)
            for ln in lines:
                self.assertIn("key", json.loads(ln))

            # service install/uninstall --dry-run --json
            for act in ("install", "uninstall"):
                r = self._run(env, "service", act, "--dry-run", "--json")
                self.assertEqual(r.returncode, 0)
                sv = json.loads(r.stdout)
                self.assertEqual(sv["action"], act)
                self.assertTrue(sv["dry_run"])

            # daemon --stop --json when not running
            r = self._run(env, "daemon", "--stop", "--json")
            self.assertEqual(r.returncode, 0)
            ds = json.loads(r.stdout)
            self.assertFalse(ds["stopped"])
            self.assertIn("message", ds)

            # replay --every 15m (duration syntax) + --json on empty dir
            empty_logs = Path(td) / "empty-logs"
            empty_logs.mkdir()
            r = self._run(env, "replay", str(empty_logs), "--start", "10", "--reset", "2026-12-14T03:00:00Z",
                          "--every", "15m", "--json")
            self.assertEqual(r.returncode, 0)
            rp = json.loads(r.stdout)
            self.assertEqual(rp["every_seconds"], 900.0)
            self.assertIn("lines", rp)

    def test_replay_guards_tail_for_and_help_scoping(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            logs_dir = root / "logs"
            logs_dir.mkdir()
            env = self._env(fake_home)

            # Bad --every and --reset must exit 2 (and emit JSON with --json)
            for bad_args in (
                ("replay", str(logs_dir), "--start", "10", "--reset", "not-a-date"),
                ("replay", str(logs_dir), "--start", "10", "--reset", "2026-12-14T03:00:00Z", "--every", "0"),
                ("replay", str(logs_dir), "--start", "10", "--reset", "2026-12-14T03:00:00Z", "--every=-5m"),
                ("replay", str(logs_dir), "--start", "10", "--reset", "2026-12-14T03:00:00Z", "--every", "bogus"),
                ("replay", str(logs_dir), "--start", "10", "--reset", "2026-12-14T03:00:00Z",
                 "--since", "2026-12-12T00:00:00Z", "--until", "2026-12-11T00:00:00Z"),
            ):
                r = self._run(env, *bad_args, "--json")
                self.assertEqual(r.returncode, 2, msg=f"expected exit 2 for {bad_args}, got {r.returncode}: {r.stdout} {r.stderr}")
                self.assertIn("error", json.loads(r.stdout))

            # tail --for implies --follow (waits for the duration instead of exiting immediately)
            import time as _time
            t0 = _time.monotonic()
            tf = self._run(env, "tail", "--for", "0.3s", "--json")
            elapsed = _time.monotonic() - t0
            self.assertEqual(tf.returncode, 0)
            self.assertGreaterEqual(elapsed, 0.25)

            # --fresh scoped to probe-running subcommands only
            for cmd in ("tail", "replay", "daemon", "service"):
                h = self._run(env, cmd, "--help")
                self.assertEqual(h.returncode, 0)
                self.assertNotIn("--fresh", h.stdout)
            for cmd in ("status", "explain", "doctor"):
                h = self._run(env, cmd, "--help")
                self.assertEqual(h.returncode, 0)
                self.assertIn("--fresh", h.stdout)

            # Help text polish
            self.assertIn("ext", self._run(env, "status", "--help").stdout)
            self.assertIn("watch.ini", self._run(env, "config", "--help").stdout)
            self.assertIn("DURATION", self._run(env, "tail", "--help").stdout)
            self.assertIn("--stop", self._run(env, "daemon", "--help").stdout)


if __name__ == "__main__":
    unittest.main()

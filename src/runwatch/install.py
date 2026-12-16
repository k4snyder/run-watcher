"""Self-homing CLI installer, multi-CLI skill wiring, update, uninstall, and doctor."""
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from . import ASSETS_DIR, __version__, bin_dir, cache_dir, claude_config_dir, config_dir, data_dir, state_dir, user_home
from .config import ConfigError, ensure_config, load_config

SKILL_NAME = "run-watcher"
STAMP_NAME = ".runwatch-managed"
ALL_CLIS = ("claude", "agy", "codex", "grok")


def _safe_resolve(path):
    try:
        return Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _is_within(child, parent):
    c, p = _safe_resolve(child), _safe_resolve(parent)
    if c is None or p is None:
        return False
    try:
        return os.path.commonpath([str(c), str(p)]) == str(p)
    except ValueError:
        return False


def _repo_root():
    """Return source checkout root if running from a git/source tree, else None (wheel install)."""
    cand = Path(__file__).resolve().parents[2]
    if (cand / "bin" / "runwatch").exists() and (cand / "src" / "runwatch").exists():
        return cand
    return None


def _user_skill_targets(home=None):
    h = Path(home) if home else user_home()
    return {
        "claude": (h / ".claude" / "skills" / SKILL_NAME, (h / ".claude",)),
        "agy":    (h / ".gemini" / "config" / "skills" / SKILL_NAME, (h / ".gemini" / "config", h / ".gemini" / "antigravity")),
        "codex":  (h / ".codex" / "skills" / SKILL_NAME, (h / ".codex",)),
        "grok":   (h / ".grok" / "skills" / SKILL_NAME, (h / ".grok",)),
    }


def _project_skill_targets(project_dir):
    p = Path(project_dir).expanduser().resolve()
    return {
        "claude": p / ".claude" / "skills" / SKILL_NAME,
        "agents": p / ".agents" / "skills" / SKILL_NAME,
    }


def detect_clis(home=None, installed_fn=None):
    installed_fn = installed_fn or (lambda b: shutil.which(b) is not None)
    found = []
    for name, (_, cfg_roots) in _user_skill_targets(home).items():
        if installed_fn(name) or any(p.exists() for p in cfg_roots):
            found.append(name)
    return found


def _path_has_dir(directory, env_path=None):
    raw = os.environ.get("PATH", "") if env_path is None else env_path
    target = _safe_resolve(directory)
    if target is None:
        return False
    for part in raw.split(os.pathsep):
        if not part:
            continue
        resolved = _safe_resolve(part)
        if resolved is not None and resolved == target:
            return True
    return False


def _copy_self_home(src_root, dest_root):
    """Copy the minimal stdlib package (~25 KB) into dest_root atomically so /tmp clones never break."""
    if (dest_root / ".git").exists():
        raise SystemExit(
            f"install: {dest_root} is an existing git checkout; run `{dest_root / 'bin' / 'runwatch'} install` "
            f"or pass `--dev` instead of overwriting it from another directory"
        )
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_bin = dest_root / "bin" / "runwatch"
    dest_bin.parent.mkdir(parents=True, exist_ok=True)

    # bin/runwatch-hook is what Claude Code's settings run (install --hooks --write); it goes along when present.
    for name in ("runwatch", HOOK_PROGRAM):
        src_file = src_root / "bin" / name
        if name != "runwatch" and not src_file.exists():
            continue
        tmp_bin = Path(tempfile.mktemp(prefix=".runwatch.", dir=str(dest_bin.parent)))
        shutil.copy2(src_file, tmp_bin)
        tmp_bin.chmod(tmp_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(tmp_bin, dest_bin.parent / name)

    src_parent = dest_root / "src"
    src_parent.mkdir(parents=True, exist_ok=True)
    tmp_pkg = Path(tempfile.mkdtemp(prefix=".runwatch-pkg.", dir=str(src_parent)))
    staged_pkg = tmp_pkg / "runwatch"
    shutil.copytree(
        src_root / "src" / "runwatch",
        staged_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    dest_pkg = src_parent / "runwatch"
    backup_pkg = src_parent / ".runwatch.old"
    if backup_pkg.exists():
        shutil.rmtree(backup_pkg)
    if dest_pkg.exists():
        os.replace(dest_pkg, backup_pkg)
    os.replace(staged_pkg, dest_pkg)
    shutil.rmtree(tmp_pkg, ignore_errors=True)
    if backup_pkg.exists():
        shutil.rmtree(backup_pkg, ignore_errors=True)

    (dest_root / STAMP_NAME).write_text(json.dumps({"version": __version__, "kind": "data"}) + "\n", encoding="utf-8")
    return dest_bin


CMD_MARKER = "REM runwatch-managed"


def _cli_entry_path(bdir):
    return bdir / ("runwatch.cmd" if os.name == "nt" else "runwatch")


def _is_managed_cmd_shim(path):
    if not path.exists() or path.is_symlink():
        return False
    try:
        return CMD_MARKER in path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def _install_cli_binary(dev=False, env_path=None):
    """Ensure a durable `runwatch` executable exists without clobbering unrelated binaries."""
    repo = _repo_root()
    bdir = bin_dir()
    ddir = data_dir()
    link = _cli_entry_path(bdir)

    if repo is None:
        exe = _safe_resolve(sys.argv[0]) or Path(sys.argv[0])
        which_exe = _safe_resolve(shutil.which("runwatch")) if shutil.which("runwatch") else None
        on_path = which_exe is not None and (which_exe == exe or _path_has_dir(exe.parent, env_path=env_path))
        return {
            "mode": "package",
            "cli_path": str(exe),
            "home_dir": None,
            "on_path": on_path,
            "skill_cmd": "runwatch" if on_path else str(exe),
        }

    repo_res = _safe_resolve(repo) or repo
    ddir_res = _safe_resolve(ddir)

    if dev:
        target_bin = repo_res / "bin" / "runwatch"
        mode = "dev"
        home_dir = str(repo_res)
        # Remove any stale self-homed copy so service install won't prefer it over --dev.
        if (
            ddir.exists()
            and (ddir / STAMP_NAME).exists()
            and not (ddir / ".git").exists()
            and (ddir_res is None or ddir_res != repo_res)
        ):
            shutil.rmtree(ddir)
    elif ddir_res is not None and repo_res == ddir_res:
        target_bin = repo_res / "bin" / "runwatch"
        mode = "git-clone" if (repo_res / ".git").exists() else "homed"
        home_dir = str(repo_res)
    else:
        target_bin = _copy_self_home(repo_res, ddir)
        mode = "self-homed"
        home_dir = str(ddir)

    if os.name != "nt":
        target_bin.chmod(target_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    bdir.mkdir(parents=True, exist_ok=True)

    if os.name == "nt":
        if link.exists() and not _is_managed_cmd_shim(link):
            raise SystemExit(
                f"install: refusing to overwrite existing file at {link}; remove or move it first"
            )
        shim = (
            "@echo off\r\n"
            f"{CMD_MARKER} mode={mode}\r\n"
            f'"{sys.executable}" "{target_bin}" %* && ((goto) 2>nul & call ) || ((goto) 2>nul & exit /b 1)\r\n'
        )
        if not link.exists() or link.read_text(encoding="utf-8", errors="replace") != shim:
            link.write_text(shim, encoding="utf-8")
        on_path = _path_has_dir(bdir, env_path=env_path)
        skill_cmd = "runwatch" if on_path else str(link)
    else:
        if link.exists() and not link.is_symlink():
            raise SystemExit(
                f"install: refusing to overwrite existing non-symlink file at {link}; "
                f"remove or move it first"
            )
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target_bin)
        on_path = _path_has_dir(bdir, env_path=env_path)
        skill_cmd = "runwatch" if on_path else str(link)

    return {
        "mode": mode,
        "cli_path": str(link),
        "target_bin": str(target_bin),
        "home_dir": home_dir,
        "on_path": on_path,
        "skill_cmd": skill_cmd,
    }


def render_skill_md(skill_cmd):
    text = (ASSETS_DIR / "SKILL.md").read_text(encoding="utf-8")
    if skill_cmd == "runwatch":
        return text
    quoted = f'"{skill_cmd}"' if os.name == "nt" and " " in skill_cmd else shlex.quote(skill_cmd)
    # Strip the "if not on PATH" note since every command in this copy is wired to the full binary path.
    text = re.sub(r"(?m)^\*\(If `runwatch` is not on `PATH`[^\n]*\)\*\n+", "", text)
    subcmds = r"(?:status|explain|daemon|service|tail|run|brake|hook|install|update|uninstall|doctor|config|test-alert|replay)"
    text = re.sub(rf"(?m)^([ \t]*)runwatch (?={subcmds}\b)", lambda m: f"{m.group(1)}{quoted} ", text)
    text = re.sub(rf"`runwatch (?={subcmds}\b)", lambda _: f"`{quoted} ", text)
    return text


def _safe_write_file(dest_file, content_bytes):
    if dest_file.is_symlink() or dest_file.exists():
        dest_file.unlink()
    dest_file.write_bytes(content_bytes)


def _write_skill_dir(dest_dir, skill_cmd, meta, confine_root=None, force=False):
    """Write real files (never symlinks) safely, confining project writes inside confine_root."""
    dest = Path(dest_dir)
    if confine_root is not None:
        # Reject if any ancestor or target escapes confine_root via symlinks.
        cur = dest
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        if not _is_within(cur, confine_root):
            raise SystemExit(f"install: refusing to write outside project root ({dest} -> {_safe_resolve(cur)})")
    if dest.exists() and not dest.is_symlink() and any(dest.iterdir()) and not (dest / STAMP_NAME).exists() and not force:
        raise SystemExit(
            f"install: {dest} exists and was not installed by runwatch; pass --force to replace it"
        )
    if dest.is_symlink():
        dest.unlink()
    dest.mkdir(parents=True, exist_ok=True)
    if confine_root is not None and not _is_within(dest, confine_root):
        raise SystemExit(f"install: refusing to write outside project root ({dest})")
    _safe_write_file(dest / "SKILL.md", render_skill_md(skill_cmd).encode("utf-8"))
    _safe_write_file(dest / STAMP_NAME, (json.dumps(meta, indent=2) + "\n").encode("utf-8"))


def _plan_cli_binary(dev=False, env_path=None):
    """Compute what _install_cli_binary would do without writing anything (for --dry-run)."""
    repo = _repo_root()
    bdir = bin_dir()
    ddir = data_dir()
    link = _cli_entry_path(bdir)
    if repo is None:
        exe = _safe_resolve(sys.argv[0]) or Path(sys.argv[0])
        which_exe = _safe_resolve(shutil.which("runwatch")) if shutil.which("runwatch") else None
        on_path = which_exe is not None and (which_exe == exe or _path_has_dir(exe.parent, env_path=env_path))
        return {"mode": "package", "cli_path": str(exe), "home_dir": None, "on_path": on_path,
                "skill_cmd": "runwatch" if on_path else str(exe)}
    repo_res = _safe_resolve(repo) or repo
    ddir_res = _safe_resolve(ddir)
    if dev:
        target_bin, mode, home_dir = repo_res / "bin" / "runwatch", "dev", str(repo_res)
    elif ddir_res is not None and repo_res == ddir_res:
        target_bin, mode, home_dir = repo_res / "bin" / "runwatch", ("git-clone" if (repo_res / ".git").exists() else "homed"), str(repo_res)
    else:
        target_bin, mode, home_dir = ddir / "bin" / "runwatch", "self-homed", str(ddir)
    on_path = _path_has_dir(bdir, env_path=env_path)
    skill_cmd = "runwatch" if on_path else str(link)
    return {"mode": mode, "cli_path": str(link), "target_bin": str(target_bin), "home_dir": home_dir,
            "on_path": on_path, "skill_cmd": skill_cmd}


def install(project=None, dev=False, clis=None, install_all=False, installed_fn=None, env_path=None,
            dry_run=False, force=False):
    """Install the CLI binary, wire real skill copies, and seed watch.ini."""
    if dry_run:
        cli_info = _plan_cli_binary(dev=dev, env_path=env_path)
        config_path = config_dir() / "watch.ini"
        config_created = not config_path.exists()
    else:
        cli_info = _install_cli_binary(dev=dev, env_path=env_path)
        config_path, config_created = ensure_config(quiet=True)

    meta = {
        "version": __version__,
        "mode": cli_info["mode"],
        "cli": cli_info["skill_cmd"],
        "scope": "project" if project else "user",
    }

    installed_skills = []
    if project:
        proj_root = Path(project).expanduser().resolve()
        proj_cmd = "runwatch"
        meta["cli"] = proj_cmd
        for label, dest in _project_skill_targets(proj_root).items():
            if not dry_run:
                _write_skill_dir(dest, proj_cmd, meta, confine_root=proj_root, force=force)
            installed_skills.append((label, str(dest)))
    else:
        targets = _user_skill_targets()
        if clis:
            chosen = [c.strip() for c in clis if c.strip()]
            unknown = [c for c in chosen if c not in targets]
            if unknown:
                raise SystemExit(f"install: unknown CLI(s): {', '.join(unknown)} (choose from {', '.join(ALL_CLIS)})")
        elif install_all:
            chosen = list(ALL_CLIS)
        else:
            detected = detect_clis(installed_fn=installed_fn)
            existing_managed = [n for n, (d, _) in targets.items() if (d / STAMP_NAME).exists()]
            chosen = list(dict.fromkeys(detected + existing_managed))
        for name in chosen:
            dest, _ = targets[name]
            if not dry_run:
                _write_skill_dir(dest, cli_info["skill_cmd"], meta, force=force)
            installed_skills.append((name, str(dest)))

    return {
        "version": __version__,
        "dry_run": dry_run,
        "cli": cli_info,
        "config_path": str(config_path),
        "config_created": config_created,
        "skills": installed_skills,
        "scope": "project" if project else "user",
        # Claude Code hooks wired earlier run a program of a runwatch install; say so when that one no longer runs.
        "hooks_warnings": [] if dry_run else hooks_health(),
    }


def _current_install_is_dev():
    link = _cli_entry_path(bin_dir())
    if os.name == "nt":
        if _is_managed_cmd_shim(link):
            return "mode=dev" in link.read_text(encoding="utf-8", errors="replace")
        return False
    if not link.is_symlink():
        return False
    target = _safe_resolve(link)
    ddir = _safe_resolve(data_dir())
    if target is None:
        return False
    if ddir is not None and _is_within(target, ddir):
        return False
    return target.name == "runwatch"


def _quiet():
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)} if os.name == "nt" else {}


def update(installed_fn=None, env_path=None, runner=None):
    """Pull latest if installed from a git clone at data_dir(), then re-run the new binary's install."""
    runner = runner or subprocess.run
    ddir = data_dir()
    pulled = False
    note = ""
    if _current_install_is_dev():
        note = "dev install detected; re-syncing skills in --dev mode"
        info = install(dev=True, installed_fn=installed_fn, env_path=env_path)
        info["pulled"] = False
        info["update_note"] = note
        return info
    if (ddir / ".git").exists():
        res = runner(["git", "-C", str(ddir), "pull", "--ff-only"],
                     capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **_quiet())
        if res.returncode != 0:
            raise SystemExit(f"update: git pull failed:\n{res.stderr.strip()}")
        pulled = True
        note = res.stdout.strip() or "already up to date"
        pulled_bin = ddir / "bin" / "runwatch"
        re_run = runner([sys.executable, str(pulled_bin), "install", "--json"],
                        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, **_quiet())
        if re_run.returncode != 0:
            raise SystemExit(f"update: post-pull install failed:\n{re_run.stderr.strip()}")
        info = json.loads(re_run.stdout)
        info["pulled"] = pulled
        info["update_note"] = note
        info["hooks_warnings"] = hooks_health()
        return info
    if _repo_root() is None:
        note = "installed as a Python package; upgrade via `uv tool upgrade run-watcher`, then re-syncing skills"
    elif (ddir / STAMP_NAME).exists():
        note = ("self-homed copy has no .git remote to pull; re-run the 1-line git install or "
                "`uv tool upgrade run-watcher` to fetch newer releases (re-syncing current skills)")
    else:
        note = "re-syncing installed CLI and skills from current checkout"
    info = install(installed_fn=installed_fn, env_path=env_path)
    info["pulled"] = pulled
    info["update_note"] = note
    return info


def uninstall(project=None, purge=False, hooks_only=False):
    """Remove managed skill copies, runwatch's Claude Code hook entries, and owned CLI link/data cleanly.
    hooks_only: take runwatch's hook entries out of Claude Code's settings and nothing else."""
    removed = []
    warnings = []
    if project:
        if not hooks_only:
            for label, dest in _project_skill_targets(project).items():
                if dest.exists() and (dest / STAMP_NAME).exists():
                    shutil.rmtree(dest)
                    removed.append(f"skill:{label} ({dest})")
        _unwire_into(_hook_candidates(project=project, user=False, recorded=False), removed, warnings)
        return {"removed": removed, "warnings": warnings}

    # Hooks first: they call the CLI removed below, and their record lives in the state purged below.
    _unwire_into(_hook_candidates(), removed, warnings)
    if hooks_only:
        return {"removed": removed, "warnings": warnings}

    # Warn if a user service is still installed before removing binaries or state.
    try:
        from .service import status as svc_status
        svc = svc_status(dry=True)
        if svc.get("installed"):
            svc_path = svc.get("path") or "user service"
            warnings.append(
                f"user service is still installed ({svc_path}); run `runwatch service uninstall` to stop and remove it"
            )
    except Exception:
        pass

    for name, (dest, _) in _user_skill_targets().items():
        if dest.exists() and (dest / STAMP_NAME).exists():
            shutil.rmtree(dest)
            removed.append(f"skill:{name} ({dest})")

    link = _cli_entry_path(bin_dir())
    ddir = data_dir()
    if os.name == "nt":
        if _is_managed_cmd_shim(link):
            link.unlink()
            removed.append(f"cli ({link})")
    elif link.is_symlink():
        target = _safe_resolve(link)
        repo = _repo_root()
        owned = (
            target is None
            or _is_within(target, ddir)
            or (repo is not None and _is_within(target, repo))
        )
        if owned:
            link.unlink()
            removed.append(f"cli ({link})")
        else:
            warnings.append(
                f"kept {link} (symlink points to {target}, outside this checkout; remove manually or uninstall from that checkout)"
            )

    # Only delete data_dir() if it carries our managed stamp (or with --purge on a runwatch git clone).
    if ddir.exists():
        is_managed_copy = (ddir / STAMP_NAME).exists()
        is_runwatch_clone = (ddir / ".git").exists() and (ddir / "bin" / "runwatch").exists() and (ddir / "src" / "runwatch").exists()
        if is_managed_copy or (purge and is_runwatch_clone):
            shutil.rmtree(ddir)
            removed.append(f"data ({ddir})")

    if purge:
        for label, p in (("config", config_dir()), ("state", state_dir()), ("cache", cache_dir())):
            if p.exists():
                shutil.rmtree(p)
                removed.append(f"{label} ({p})")

    return {"removed": removed, "warnings": warnings}


def doctor(installed_fn=None, env_path=None, config_path=None, cwd=None):
    """Inspect CLI installation, PATH, watch.ini, and skill registration across CLIs."""
    installed_fn = installed_fn or (lambda b: shutil.which(b) is not None)
    bdir = bin_dir()
    link = _cli_entry_path(bdir)
    which_exe = shutil.which("runwatch")
    cli_path = str(link) if link.exists() else (which_exe or str(link))
    on_path = _path_has_dir(bdir, env_path=env_path) or which_exe is not None
    cfg_file = Path(config_path).expanduser() if config_path else config_dir() / "watch.ini"
    config_ok = False
    config_err = ""
    config_warnings = []
    secrets = []
    if cfg_file.exists():
        try:
            cfg_obj = load_config(cfg_file, quiet=True)
            if hasattr(cfg_obj, "validate"):
                config_warnings = list(cfg_obj.validate() or [])
            secrets = cfg_obj.secret_like()
            config_ok = True
        except (ConfigError, SystemExit) as e:
            config_err = str(e)

    clis = []
    for name, (dest, _) in _user_skill_targets().items():
        cli_present = installed_fn(name)
        skill_ok = (dest / "SKILL.md").exists()
        stamp = {}
        if (dest / STAMP_NAME).exists():
            try:
                stamp = json.loads((dest / STAMP_NAME).read_text(encoding="utf-8"))
            except ValueError:
                stamp = {}
        clis.append({
            "name": name,
            "cli_installed": cli_present,
            "skill_path": str(dest),
            "skill_installed": skill_ok,
            "skill_version": stamp.get("version"),
            "current": skill_ok and stamp.get("version") == __version__,
        })

    project_skills = []
    cwd_path = _safe_resolve(cwd or Path.cwd())
    home_path = _safe_resolve(user_home())
    if cwd_path is not None and cwd_path != home_path:
        for label, dest in _project_skill_targets(cwd_path).items():
            if (dest / "SKILL.md").exists():
                stamp = {}
                if (dest / STAMP_NAME).exists():
                    try:
                        stamp = json.loads((dest / STAMP_NAME).read_text(encoding="utf-8"))
                    except ValueError:
                        stamp = {}
                project_skills.append({
                    "name": label,
                    "skill_path": str(dest),
                    "skill_installed": True,
                    "skill_version": stamp.get("version"),
                    "current": stamp.get("version") == __version__,
                })

    return {
        "version": __version__,
        "cli_link": cli_path,
        "cli_exists": link.exists() or which_exe is not None,
        "on_path": on_path,
        "config_path": str(cfg_file),
        "config_exists": cfg_file.exists(),
        "config_ok": config_ok,
        "config_err": config_err,
        "config_warnings": config_warnings,
        "config_secrets": secrets,
        "clis": clis,
        "project_skills": project_skills,
        "hooks": hooks_report(cwd=cwd_path),
    }


# ---------------------------------------------------------------- Claude Code hooks (opt-in)

# (Claude Code event, hook name, timeout in seconds). PreToolUse gets hooks.MATCHER.
HOOK_SPECS = (("PreToolUse", "pre-tool", 10), ("SessionStart", "session-start", 15), ("UserPromptSubmit", "prompt", 10))
HOOK_PROGRAM = "runwatch-hook"      # bin/runwatch-hook in a source tree; the console script of a package
HOOKS_RECORD = "hooks-wired.json"   # in state_dir(): the settings files `install --hooks --write` changed
BACKUPS_DIR = "hook-backups"        # in state_dir(): copies of a settings file from before runwatch changed it
KEEP_BACKUPS = 5                    # per file: the first copy (before runwatch) and the newest five
TRY_TIMEOUT_S = 20
_SHELL_SYNTAX_RX = re.compile(r"[;&|<>()`$\n\r]")
_PY_VALUE_FLAGS = ("-W", "-X", "--check-hash-based-pycs")
_MENTION_RX = re.compile(r"runwatch-hook|runwatch\S*\s+hook\s+(?:pre-tool|session-start|prompt)\b|runwatch\.hooks")


def _windows():
    return os.name == "nt"


def claude_settings_paths(project=None):
    """Claude Code's settings files: user (every project; under CLAUDE_CONFIG_DIR when that is set), local (one
    project, just you), project (shared)."""
    proj = Path(os.path.abspath(Path(project or ".").expanduser()))
    return {"user": claude_config_dir() / "settings.json",
            "local": proj / ".claude" / "settings.local.json",
            "project": proj / ".claude" / "settings.json"}


def _hook_root():
    """The source tree whose bin/runwatch-hook the hooks run: this one, or the copy of the same version that
    `runwatch install` made from it in the data folder (a clone in a temporary folder must not end up in settings)."""
    repo = _repo_root()
    if repo is None:
        return None
    ddir = data_dir()
    if not _is_within(repo, ddir) and (ddir / "bin" / HOOK_PROGRAM).is_file():
        try:
            stamp = json.loads((ddir / STAMP_NAME).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stamp = {}
        if isinstance(stamp, dict) and stamp.get("version") == __version__:
            return ddir
    return repo


def _python_for_hooks():
    """An absolute python (python.exe, not pythonw.exe: a hook's answer goes to stdout)."""
    py = Path(sys.executable) if sys.executable else None
    if py is not None and _windows() and py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
        py = py.with_name("python.exe")
    if py is None or not py.is_absolute():
        found = shutil.which("python3") or shutil.which("python")
        py = Path(found) if found else None
    if py is None or not py.is_absolute():
        raise SystemExit("install: no absolute path to a Python was found to run the hooks with; nothing was written")
    return str(py)


def _python_hook_code(src=None):
    """A one-line program that runs the hooks: no file to go missing, so a runwatch that is gone or too old exits 1
    (Claude Code goes on) and never 2 (Claude Code blocks). The session's folder is never on sys.path."""
    insert = f"sys.path.insert(0,{str(src)!r});" if src else ""
    return ("import sys;sys.path[:]=[p for p in sys.path if p not in('','.')];" + insert
            + "from runwatch.hooks import main;sys.exit(main(sys.argv[1:]))")


def _console_script():
    """The runwatch-hook console script of a package install: beside this Python or in its scripts folders."""
    import sysconfig
    name = HOOK_PROGRAM + (".exe" if _windows() else "")
    dirs = [Path(sys.executable).parent] if sys.executable else []
    for scheme in [None] + [s for s in ("posix_user", "nt_user", "osx_framework_user") if s in sysconfig.get_scheme_names()]:
        try:
            p = sysconfig.get_path("scripts", scheme) if scheme else sysconfig.get_path("scripts")
        except KeyError:
            continue
        if p:
            dirs.append(Path(p))
    for d in dirs:
        cand = d / name
        if cand.is_absolute() and cand.is_file():
            return cand
    return None


def hook_command():
    """(command, leading args) that run this runwatch's hooks in exec form: an absolute program, no shell and no PATH
    lookup. Never `runwatch hook`: a runwatch from before the hooks answers that with exit 2, which blocks every call."""
    root = _hook_root()
    if root is not None:
        launcher = root / "bin" / HOOK_PROGRAM
        if not _windows() and launcher.is_file():
            return str(launcher), []
        return _python_for_hooks(), ["-I", "-c", _python_hook_code(root / "src")]
    script = _console_script()
    if script is not None:
        return str(script), []
    return _python_for_hooks(), ["-c", _python_hook_code()]


def hooks_fragment(config=None, command=None):
    """The settings fragment: {"hooks": {event: [matcher group]}} for the three runwatch hooks."""
    from .hooks import MATCHER
    cmd, lead = command or hook_command()
    if not os.path.isabs(cmd):
        raise SystemExit(f"install: the hook program {cmd!r} is not an absolute path; nothing was written "
                         "(a bare name would run whatever the session's PATH or folder holds)")
    extra = ["--config", os.path.abspath(Path(config).expanduser())] if config else []
    out = {}
    for event, name, timeout in HOOK_SPECS:
        group = {"matcher": MATCHER} if event == "PreToolUse" else {}
        group["hooks"] = [{"type": "command", "command": cmd, "args": list(lead) + [name] + extra,
                           "timeout": timeout}]
        out[event] = [group]
    return {"hooks": out}


def _hook_words(handler):
    """(program, args) of a command handler: exec form as written, or a string command split as a shell would,
    but only when it is one plain command (no operators, substitutions or variables). None otherwise."""
    if not isinstance(handler, dict) or handler.get("type", "command") != "command":
        return None
    cmd = handler.get("command")
    if not isinstance(cmd, str) or not cmd.strip():
        return None
    if isinstance(handler.get("args"), list):
        return cmd, [str(a) for a in handler["args"]]
    if _SHELL_SYNTAX_RX.search(cmd):
        return None
    try:
        words = shlex.split(cmd, posix=os.name != "nt")
    except ValueError:
        return None
    if os.name == "nt":
        words = [w[1:-1] if len(w) > 1 and w[0] == w[-1] == '"' else w for w in words]
    if not words:
        return None
    return os.path.expanduser(words[0]), words[1:]  # the shell that runs a string command expands ~


def _parse_hook(handler):
    """(hook name, the options after it, program, form) for a handler that runs one of runwatch's hooks, else None.
    form is "program" (runwatch-hook, or python running it or a one-liner) or "cli" (`runwatch hook`, which a runwatch
    from before the hooks answers with exit 2).

    Only a handler whose program is runwatch-hook, `runwatch hook`, or a Python running one of them counts. A
    longer command that runs the hook among other things is the owner's own, and runwatch leaves it alone."""
    from .hooks import _PYTHON_RX, EVENTS, _base
    got = _hook_words(handler)
    if not got:
        return None
    prog, args = got
    base, rest, form = _base(prog), None, "program"
    if base == HOOK_PROGRAM:
        rest = args
    elif base == "runwatch":
        rest, form = (args[1:] if args[:1] == ["hook"] else None), "cli"
    elif _PYTHON_RX.fullmatch(base):
        j = 0
        while j < len(args) and args[j].startswith("-") and args[j] not in ("-m", "-c"):
            j += 2 if args[j] in _PY_VALUE_FLAGS else 1
        if args[j:j + 3] == ["-m", "runwatch", "hook"]:
            rest, form = args[j + 3:], "cli"
        elif args[j:j + 1] == ["-c"] and len(args) > j + 1 and "runwatch.hooks" in args[j + 1]:
            rest = args[j + 2:]
        elif j < len(args) and _base(args[j]) == HOOK_PROGRAM:
            rest = args[j + 1:]
        elif j < len(args) and _base(args[j]) == "runwatch" and args[j + 1:j + 2] == ["hook"]:
            rest, form = args[j + 2:], "cli"
    if not rest or rest[0] not in EVENTS:
        return None
    return rest[0], list(rest[1:]), prog, form


def runwatch_hook_of(handler):
    """The runwatch hook ('pre-tool', 'session-start', 'prompt') a settings handler runs; None for any other."""
    parsed = _parse_hook(handler)
    return parsed[0] if parsed else None


def _mentions_runwatch_hook(handler):
    """True for a handler that runs runwatch's hook inside a longer command, which runwatch_hook_of leaves alone."""
    if not isinstance(handler, dict) or runwatch_hook_of(handler):
        return False
    args = handler.get("args") if isinstance(handler.get("args"), list) else []
    return bool(_MENTION_RX.search(" ".join(str(x) for x in [handler.get("command") or ""] + args)))


def _handlers(settings):
    """(event, group, handler) for every command handler in a settings object."""
    hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
    for event, groups in hooks.items():
        for g in groups if isinstance(groups, list) else []:
            for h in (g.get("hooks") if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []):
                yield event, g, h


def _read_settings(path):
    """The JSON object in a settings file ({} when it is missing or empty). Raises ValueError for anything else."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    if not text.strip():
        return {}
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _write_target(path):
    """The file to replace for a settings path: itself, or the file its symlink points to.
    Raises ValueError when runwatch should not write it."""
    p = Path(path)
    target = Path(os.path.realpath(p)) if p.is_symlink() else p
    if p.is_symlink() and not target.exists():
        raise ValueError(f"{p} points to {target}, which does not exist")
    if target.exists():
        if not target.is_file():
            raise ValueError(f"{target} is not a file")
        if not os.access(target, os.W_OK):
            raise ValueError(f"{target} is read-only")
    folder = target.parent
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    if not os.access(folder, os.W_OK | os.X_OK):
        raise ValueError(f"{folder} cannot be written")
    return target


def _backup_dir(target):
    import hashlib
    key = hashlib.sha256(os.path.normcase(os.path.abspath(str(target))).encode("utf-8")).hexdigest()[:16]
    return state_dir() / BACKUPS_DIR / key


def _backup(target):
    """Copy a settings file into the state folder before runwatch changes it. -> the copy, or None (no file).
    Keeps the first copy (the file as it was before runwatch) and the newest few."""
    import datetime
    from .util import atomic_write
    if not target.exists():
        return None
    d = _backup_dir(target)
    d.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(d, 0o700)
    atomic_write(d / "source.txt", f"{target}\n")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = d / f"{stamp}-{target.name}"
    fd, tmp = tempfile.mkstemp(prefix=".backup.", dir=str(d))  # mode 0600: settings can hold tokens
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(target.read_bytes())
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    copies = sorted(p for p in d.iterdir() if p.name.endswith(f"-{target.name}") and not p.name.startswith("."))
    for old in copies[1:-KEEP_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def _write_settings(path, data):
    """Replace a settings file (through a symlink, the file it points to), copying it to the state folder first and
    keeping its mode. -> the copy, or None. Raises ValueError (refused) or OSError (failed); then nothing changed."""
    target = _write_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = _backup(target)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        if target.exists():
            shutil.copymode(target, tmp)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return backup


def _strip_runwatch(settings):
    """Take runwatch's hook handlers out of a settings object in place. -> how many. Leaves every other handler,
    and drops only the matcher groups, event lists and "hooks" object that taking them out left empty."""
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups, emptied = [], 0
        for g in groups:
            inner = g.get("hooks") if isinstance(g, dict) else None
            if not isinstance(inner, list):
                kept_groups.append(g)
                continue
            kept = [h for h in inner if runwatch_hook_of(h) is None]
            n = len(inner) - len(kept)
            removed += n
            if n and not kept:
                emptied += 1
                continue
            if n:
                g["hooks"] = kept
            kept_groups.append(g)
        if emptied and not kept_groups:
            del hooks[event]
        else:
            hooks[event] = kept_groups
    if removed and not hooks:
        del settings["hooks"]
    return removed


def _without_option(opts, flag):
    out, skip = [], False
    for o in opts:
        if skip:
            skip = False
        elif o == flag:
            skip = True
        elif not o.startswith(flag + "="):
            out.append(o)
    return out


def _update_handler(h, cmd, lead, name, opts, config):
    """Point one of runwatch's handlers at this runwatch, keeping its options (--run, --tool, ...) and other keys."""
    if config:
        opts = _without_option(opts, "--config") + ["--config", os.path.abspath(Path(config).expanduser())]
    if not isinstance(h.get("args"), list):
        h.pop("shell", None)  # a string command becomes exec form
    h["type"] = "command"
    h["command"] = cmd
    h["args"] = list(lead) + [name] + list(opts)
    if "timeout" not in h:
        h["timeout"] = {n: t for _, n, t in HOOK_SPECS}[name]


def _widen_matcher(group, matcher, earlier):
    """A PreToolUse group of runwatch's own gets the tools added since it was written. -> a note when a matcher the
    owner changed was kept as it is."""
    cur = group.get("matcher")
    if cur == matcher or not isinstance(cur, str) or cur in ("", "*"):
        return None  # the default, or every tool
    if not re.fullmatch(r"[A-Za-z0-9_]+(?:\|[A-Za-z0-9_]+)*", cur):
        return None  # a pattern of the owner's own
    names = cur.split("|")
    missing = [t for t in matcher.split("|") if t not in names]
    if not missing:
        return None
    ours = all(runwatch_hook_of(h) for h in group.get("hooks") or [])
    if ours and any(set(e.split("|")) <= set(names) for e in earlier + (matcher,)):
        group["matcher"] = "|".join(names + missing)
        return None
    return f"kept the PreToolUse matcher {cur!r} of runwatch's hook; the default also covers {'|'.join(missing)}"


def _groups_of(hooks):
    """(event, group, its handler list) for every matcher group in a "hooks" object."""
    for event in list(hooks):
        groups = hooks[event]
        for g in list(groups) if isinstance(groups, list) else []:
            inner = g.get("hooks") if isinstance(g, dict) else None
            if isinstance(inner, list):
                yield event, g, inner


def _merge_hooks(hooks, cmd, lead, config, fragment):
    """Bring runwatch's entries in a "hooks" object up to date, in place: the first entry of each hook under its own
    event keeps its place, options, timeout and group; one under the wrong event moves to its own event unless that
    has one; a second copy goes; a hook with no entry gets the default. -> notes for the receipt."""
    from .hooks import EARLIER_MATCHERS, MATCHER
    want = {name: event for event, name, _ in HOOK_SPECS}
    notes, seen, kept, moved = [], set(), set(), []
    for event, g, inner in _groups_of(hooks):
        for h in inner:
            parsed = _parse_hook(h)
            if parsed is None:
                if _mentions_runwatch_hook(h):
                    notes.append(f"left in place under {event}: a command that runs runwatch's hook among "
                                 "other things (edit it by hand)")
                continue
            name, opts = parsed[0], parsed[1]
            if want[name] != event or name in seen:
                continue
            seen.add(name)
            kept.add(id(h))
            _update_handler(h, cmd, lead, name, opts, config)
            if event == "PreToolUse":
                note = _widen_matcher(g, MATCHER, EARLIER_MATCHERS)
                if note:
                    notes.append(note)
    for event, g, inner in _groups_of(hooks):
        took = False
        for h in list(inner):
            parsed = _parse_hook(h)
            if parsed is None or id(h) in kept:
                continue
            name, opts = parsed[0], parsed[1]
            inner.remove(h)
            took = True
            if name in seen:
                notes.append(f"dropped a second {name} hook under {event}")
            else:
                seen.add(name)
                moved.append((name, opts, h))
                notes.append(f"moved the {name} hook from {event} to {want[name]}")
        if took and not inner:
            hooks[event].remove(g)
            if not hooks[event]:
                del hooks[event]
    for name, opts, h in moved:
        event = want[name]
        _update_handler(h, cmd, lead, name, opts, config)
        group = {"matcher": MATCHER} if event == "PreToolUse" else {}
        group["hooks"] = [h]
        current = hooks.setdefault(event, [])
        if not isinstance(current, list):
            raise ValueError(f"\"hooks\".\"{event}\" is not a list")
        current.append(group)
    for event, groups in fragment["hooks"].items():
        if next(n for e, n, _ in HOOK_SPECS if e == event) in seen:
            continue
        current = hooks.setdefault(event, [])
        if not isinstance(current, list):
            raise ValueError(f"\"hooks\".\"{event}\" is not a list")
        current.extend(json.loads(json.dumps(groups)))
    return list(dict.fromkeys(notes))


def _try_hook(argv, timeout=TRY_TIMEOUT_S):
    """Run a hook command as Claude Code would, with `{}` on stdin and RUNWATCH_DAEMON=1 (so it only starts, reads
    and exits). -> None when it exits 0, else what Claude Code would make of it."""
    env = dict(os.environ, RUNWATCH_DAEMON="1")
    home = user_home()
    try:
        res = subprocess.run(argv, input=b"{}", stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env,
                             timeout=timeout, cwd=str(home) if home.is_dir() else None, **_quiet())
    except subprocess.TimeoutExpired:
        return f"did not finish within {timeout}s"
    except OSError as e:
        return f"cannot start ({e.strerror or e.__class__.__name__}); Claude Code skips it, so nothing is checked"
    if res.returncode == 0:
        return None
    lines = [ln.strip() for ln in res.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
    said = f": {lines[-1][:160]}" if lines else ""
    if res.returncode == 2:
        return f"exits 2{said}, which Claude Code reads as \"block\""
    return f"exits {res.returncode}{said}; Claude Code goes on without it, so nothing is checked"


# What exit 2 from each hook does in Claude Code.
_BLOCKS = {"pre-tool": "every call it matches would be blocked",
           "prompt": "every prompt would be blocked and erased",
           "session-start": "Claude Code shows its error at every session start"}


def _consequence(name, why):
    return f"{why}: {_BLOCKS[name]}" if why.startswith("exits 2") else why


def _own_program(prog):
    """True when a hook's program belongs to this runwatch: doctor runs only those."""
    if not os.path.isabs(prog):
        return False
    p = Path(prog)
    cands = [_cli_entry_path(bin_dir())]
    try:
        cands.append(Path(hook_command()[0]))
    except SystemExit:
        pass
    if sys.executable:
        cands.append(Path(sys.executable))
    script = _console_script()
    if script is not None:
        cands.append(script)
    if any(_same_file(p, c) for c in cands):
        return True
    return any(_is_within(p, r) for r in (_repo_root(), data_dir()) if r is not None)


def _record_path():
    return state_dir() / HOOKS_RECORD


def _record():
    """{"files": settings files holding runwatch's hooks, "created": the ones runwatch created}."""
    from .util import read_json
    rec = read_json(_record_path(), {})
    rec = rec if isinstance(rec, dict) else {}
    out = {}
    for key in ("files", "created"):
        v = rec.get(key)
        out[key] = [str(f) for f in v if isinstance(f, str)] if isinstance(v, list) else []
    return out


def _recorded_files():
    return _record()["files"]


def _was_created(path):
    return any(_same_file(f, path) for f in _record()["created"])


def _set_recorded(path, present, created=False):
    from .util import atomic_write
    rec = _record()
    files = [f for f in rec["files"] if not _same_file(f, path)]
    made = [f for f in rec["created"] if not _same_file(f, path)]
    if present:
        files.append(str(path))
        if created or len(made) != len(rec["created"]):
            made.append(str(path))
    try:
        if files:
            atomic_write(_record_path(), json.dumps({"files": files, "created": made}, indent=2) + "\n")
        elif _record_path().exists():
            _record_path().unlink()
    except OSError:
        pass


def _same_file(a, b):
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _dedupe(paths):
    out = []
    for p in paths:
        if not any(_same_file(p, q) for q in out):
            out.append(Path(p))
    return out


def _hook_candidates(project=None, user=True, recorded=True):
    """Settings files that may hold runwatch's hooks, without duplicates: the user's (and ~/.claude/settings.json
    when CLAUDE_CONFIG_DIR moved it), a project's, and every file `install --hooks --write` recorded."""
    paths = claude_settings_paths(project)
    cands = [paths["user"], user_home() / ".claude" / "settings.json"] if user else []
    cands += [paths["local"], paths["project"]] if project else []
    cands += [Path(f) for f in _recorded_files()] if recorded else []
    return _dedupe(cands)


def settings_target(target, project=None):
    """The settings file `--write TARGET` means: user, local, or a path to a .json file."""
    paths = claude_settings_paths(project)
    if target in ("user", "local"):
        return paths[target]
    p = Path(target).expanduser()
    if p.suffix.lower() != ".json":
        raise SystemExit("install: --write takes user, local, or the path of a Claude Code settings .json file")
    return Path(os.path.abspath(p))


def wire_hooks(target, project=None, config=None, dry_run=False, command=None, check=None):
    """Merge runwatch's hooks into one settings file. Every other hook stays; runwatch's own entries keep their
    place and the owner's changes to them (--run, a timeout, a wider matcher) and only get this runwatch's program.

    The program is run once first (it exits at once under RUNWATCH_DAEMON=1): one that would not start or would
    exit non-zero is not written, since Claude Code reads exit 2 from these hooks as "block"."""
    import copy
    path = settings_target(target, project)
    cmd, lead = command or hook_command()
    fragment = hooks_fragment(config, command=(cmd, lead))
    check = _try_hook if check is None else check
    for _, name, _ in HOOK_SPECS:
        why = check([cmd, *lead, name])
        if why:
            raise SystemExit(f"install: the hook program {cmd} ({name}) {_consequence(name, why)}; nothing was written")
    try:
        settings = _read_settings(path)
    except (OSError, ValueError) as e:
        raise SystemExit(f"install: {path} could not be read as JSON ({e}); nothing was written. "
                         "Fix it or add the fragment from `runwatch install --hooks` by hand.")
    new = copy.deepcopy(settings)
    hooks = new.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f"install: \"hooks\" in {path} is not an object; nothing was written")
    try:
        notes = _merge_hooks(hooks, cmd, lead, config, fragment)
    except ValueError as e:
        raise SystemExit(f"install: {e} in {path}; nothing was written")
    changed = new != settings
    existed = Path(path).exists() or Path(path).is_symlink()
    backup = None
    try:
        if changed:
            _write_target(path)
        if changed and not dry_run:
            backup = _write_settings(path, new)
    except ValueError as e:
        raise SystemExit(f"install: {e}; nothing was written")
    except OSError as e:
        raise SystemExit(f"install: could not write {path} ({e.strerror or e.__class__.__name__}); nothing was written")
    if not dry_run:
        _set_recorded(path, True, created=changed and not existed)
    return {"path": str(path), "changed": changed, "dry_run": dry_run, "created": changed and not existed,
            "backup": str(backup) if backup else None, "notes": notes, "fragment": fragment}


def unwire_hooks(path, dry_run=False):
    """Take runwatch's hook entries out of one settings file; a file runwatch created and left empty goes too.
    -> {"path", "removed", "backup", "deleted", "error", "notes"}."""
    out = {"path": str(path), "removed": 0, "backup": None, "deleted": False, "error": None, "notes": []}
    try:
        settings = _read_settings(path)
    except (OSError, ValueError) as e:
        out["error"] = f"{path} could not be read as JSON ({e}); runwatch's hook entries, if any, were left in it"
        return out
    if any(_mentions_runwatch_hook(h) for _, _, h in _handlers(settings)):
        out["notes"].append(f"{path} runs runwatch's hook inside a longer command, which runwatch leaves for you "
                            "to edit")
    out["removed"] = _strip_runwatch(settings)
    if out["removed"] and not dry_run:
        p = Path(path)
        try:
            if not settings and _was_created(path) and not p.is_symlink():
                p.unlink()
                out["deleted"] = True
                if p.parent.name == ".claude":
                    try:
                        p.parent.rmdir()  # only when nothing else is in it
                    except OSError:
                        pass
            else:
                backup = _write_settings(path, settings)
                out["backup"] = str(backup) if backup else None
        except ValueError as e:
            out["removed"] = 0
            out["error"] = f"{e}; runwatch's hook entries were left in {path}"
            return out
        except OSError as e:
            out["removed"] = 0
            out["error"] = (f"{path} could not be written ({e.strerror or e.__class__.__name__}); runwatch's hook "
                            "entries were left in it")
            return out
    if not dry_run:
        _set_recorded(path, False)
    return out


def _unwire_into(paths, removed, warnings):
    for p in paths:
        if not Path(p).exists():
            if any(_same_file(p, f) for f in _recorded_files()):
                _set_recorded(p, False)
            continue
        res = unwire_hooks(p)
        warnings.extend(res["notes"])
        if res["error"]:
            warnings.append(res["error"])
        elif res["deleted"]:
            removed.append(f"hooks ({p}, which runwatch had created)")
        elif res["removed"]:
            removed.append(f"hooks ({res['removed']} entries from {p}; the file as it was is in {res['backup']})")


def hooks_report(cwd=None, check=None):
    """Whether runwatch's hooks are wired for a session started in cwd, read from the files Claude Code loads there:
    the user's settings, and cwd's .claude/settings.json and .claude/settings.local.json.

    Each wired hook of this runwatch is run once (under RUNWATCH_DAEMON=1 it only starts and exits) to see that it
    still starts and exits 0; files runwatch wrote for other projects are listed and run too."""
    from .hooks import EVENTS
    check = _try_hook if check is None else check
    want = {name: event for event, name, _ in HOOK_SPECS}
    paths = claude_settings_paths(cwd)
    loaded = _dedupe([paths["user"]] + ([paths["local"], paths["project"]] if cwd else []))
    home_user = user_home() / ".claude" / "settings.json"
    others = [p for p in _dedupe([home_user] + [Path(f) for f in _recorded_files()])
              if not any(_same_file(p, q) for q in loaded)]
    rep = {"files": [], "elsewhere": [], "unread": [], "misplaced": [], "broken": [], "untried": [],
           "outdated": [], "foreign": [], "errors": [], "disabled": []}
    wired, tried = {}, {}

    def scan(p, is_loaded):
        try:
            settings = _read_settings(p)
        except (OSError, ValueError) as e:
            rep["errors"].append(f"{p} could not be read as JSON ({e})")
            return
        if is_loaded and settings.get("disableAllHooks") is True:
            rep["disabled"].append(str(p))
        found = {}
        for event, _, h in _handlers(settings):
            if _mentions_runwatch_hook(h):
                rep["foreign"].append(f"{p}: a {event} command runs runwatch's hook among other things; "
                                      "runwatch leaves it as it is")
            parsed = _parse_hook(h)
            if parsed is None:
                continue
            name, _, prog, form = parsed
            if want[name] != event:
                rep["misplaced"].append(f"the {name} hook is under {event} in {p} (it belongs under {want[name]})")
                continue
            found[name] = event
            if is_loaded:
                wired.setdefault(name, str(p))
            hprog, hargs = _hook_words(h)
            argv = [hprog, *hargs]
            if form == "cli":
                rep["outdated"].append(f"the {name} hook in {p} runs `runwatch hook`, which a runwatch from before "
                                       "the hooks answers with exit 2 (block)")
            if not os.path.isabs(prog) or not os.path.exists(prog):
                why = f"runs {prog}, which is not there; Claude Code skips it, so nothing is checked"
            elif _own_program(prog):
                key = tuple(argv)
                if key not in tried:
                    tried[key] = check(argv)
                why = tried[key]
            else:
                rep["untried"].append(f"the {name} hook in {p} runs {prog}, which is not this runwatch's, so doctor "
                                      "did not run it")
                why = None
            if why:
                rep["broken"].append(f"the {name} hook in {p} {_consequence(name, why)}")
        if found:
            entry = {"path": str(p), "hooks": sorted(found, key=EVENTS.index)}
            if is_loaded:
                rep["files"].append(entry)
            elif _same_file(p, home_user):
                rep["unread"].append(entry)
            else:
                rep["elsewhere"].append(entry)

    for p in loaded:
        if p.exists():
            scan(p, True)
    for p in others:
        if p.exists():
            scan(p, False)
    names = [n for n in EVENTS if n in wired]
    rep["state"] = "wired" if len(names) == len(EVENTS) else ("partly wired" if names else "not wired")
    rep["wired"] = names
    rep["missing"] = [n for n in EVENTS if n not in wired]
    for k in ("broken", "untried", "outdated", "foreign", "misplaced"):
        rep[k] = list(dict.fromkeys(rep[k]))
    return rep


def hooks_health():
    """Warnings about wired hooks that no longer run, for install and update to print. -> [str]."""
    try:
        rep = hooks_report()
    except (Exception, SystemExit):
        return []
    out = list(rep["broken"]) + list(rep["outdated"])
    if out:
        out.append("fix: `runwatch install --hooks --write user` (or --write local) points them at this runwatch; "
                   "`runwatch uninstall --hooks` takes them out")
    return out

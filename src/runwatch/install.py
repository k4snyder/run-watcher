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

from . import ASSETS_DIR, __version__, bin_dir, cache_dir, config_dir, data_dir, state_dir, user_home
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

    tmp_bin = Path(tempfile.mktemp(prefix=".runwatch.", dir=str(dest_bin.parent)))
    shutil.copy2(src_root / "bin" / "runwatch", tmp_bin)
    tmp_bin.chmod(tmp_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    os.replace(tmp_bin, dest_bin)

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


def uninstall(project=None, purge=False):
    """Remove managed skill copies, runwatch's Claude Code hook entries, and owned CLI link/data cleanly."""
    removed = []
    warnings = []
    if project:
        for label, dest in _project_skill_targets(project).items():
            if dest.exists() and (dest / STAMP_NAME).exists():
                shutil.rmtree(dest)
                removed.append(f"skill:{label} ({dest})")
        _unwire_into(_hook_candidates(project=project, user=False, recorded=False), removed, warnings)
        return {"removed": removed, "warnings": warnings}

    # Hooks first: they call the CLI removed below, and their record lives in the state purged below.
    _unwire_into(_hook_candidates(), removed, warnings)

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
        "hooks": hooks_report(cwd=cwd_path if cwd_path is not None and cwd_path != home_path else None),
    }


# ---------------------------------------------------------------- Claude Code hooks (opt-in)

# (Claude Code event, `runwatch hook` name, timeout in seconds). PreToolUse gets hooks.MATCHER.
HOOK_SPECS = (("PreToolUse", "pre-tool", 10), ("SessionStart", "session-start", 15), ("UserPromptSubmit", "prompt", 10))
HOOKS_RECORD = "hooks-wired.json"   # in state_dir(): the settings files `install --hooks --write` changed
BACKUP_SUFFIX = ".runwatch-backup"


def claude_settings_paths(project=None):
    """Claude Code's settings files: user (every project), local (one project, just you), project (shared)."""
    proj = Path(os.path.abspath(Path(project or ".").expanduser()))
    return {"user": user_home() / ".claude" / "settings.json",
            "local": proj / ".claude" / "settings.local.json",
            "project": proj / ".claude" / "settings.json"}


def hook_command():
    """(command, leading args) that run this runwatch from a hook in exec form: no shell, no PATH lookup."""
    if os.name == "nt":
        found = shutil.which("runwatch")
        if found and found.lower().endswith(".exe"):
            return found, []  # a package's console script is a real .exe
        # runwatch.cmd cannot be spawned without a shell, so run the script with python.exe (pythonw has no stdout).
        py = Path(sys.executable)
        if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists():
            py = py.with_name("python.exe")
        from .service import entry_script
        return str(py), [str(entry_script())]
    link = _cli_entry_path(bin_dir())
    if link.exists():
        return str(link), []
    repo = _repo_root()
    if repo is not None:
        return str(repo / "bin" / "runwatch"), []
    found = shutil.which("runwatch")
    return str(found or Path(sys.argv[0]).resolve()), []


def hooks_fragment(config=None):
    """The settings fragment: {"hooks": {event: [matcher group]}} for the three runwatch hooks."""
    from .hooks import MATCHER
    cmd, lead = hook_command()
    extra = ["--config", os.path.abspath(Path(config).expanduser())] if config else []
    out = {}
    for event, name, timeout in HOOK_SPECS:
        group = {"matcher": MATCHER} if event == "PreToolUse" else {}
        group["hooks"] = [{"type": "command", "command": cmd, "args": lead + ["hook", name] + extra,
                           "timeout": timeout}]
        out[event] = [group]
    return {"hooks": out}


def runwatch_hook_of(handler):
    """The runwatch hook ('pre-tool', 'session-start', 'prompt') a settings handler runs; None for any other."""
    from .hooks import EVENTS, _base
    if not isinstance(handler, dict) or handler.get("type", "command") != "command":
        return None
    cmd = handler.get("command")
    if not isinstance(cmd, str):
        return None
    if isinstance(handler.get("args"), list):
        words = [cmd] + [str(x) for x in handler["args"]]
    else:
        try:
            words = shlex.split(cmd, posix=os.name != "nt")
        except ValueError:
            words = cmd.split()
    words = [w.strip("'\"") for w in words]
    for i in range(len(words) - 2):
        if _base(words[i]) == "runwatch" and words[i + 1] == "hook" and words[i + 2] in EVENTS:
            return words[i + 2]
    return None


def _handler_program(handler):
    """The runwatch program a handler runs: its command, or the script after python on Windows."""
    cmd = handler.get("command") or ""
    args = handler.get("args") if isinstance(handler.get("args"), list) else None
    if args is None:
        try:
            words = shlex.split(cmd, posix=os.name != "nt")
        except ValueError:
            words = cmd.split()
        cmd, args = (words[0], words[1:]) if words else ("", [])
    from .hooks import _base
    if _base(cmd) != "runwatch" and args and _base(str(args[0])) == "runwatch":
        return str(args[0]).strip("'\"")
    return cmd.strip("'\"")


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


def _write_settings(path, data):
    """Replace a settings file (through a symlink, to its target), keeping a backup and the file's mode."""
    p = Path(path)
    target = p.resolve() if p.is_symlink() else p
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        backup = target.with_name(target.name + BACKUP_SUFFIX)
        shutil.copy2(target, backup)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        if backup is not None:
            shutil.copymode(backup, tmp)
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


def _hook_candidates(project=None, user=True, recorded=True):
    """Settings files that may hold runwatch's hooks, without duplicates."""
    paths = claude_settings_paths(project)
    out = []
    cands = ([paths["user"]] if user else []) + ([paths["local"], paths["project"]] if project else [])
    cands += [Path(f) for f in _recorded_files()] if recorded else []
    for p in cands:
        if not any(_same_file(p, q) for q in out):
            out.append(p)
    return out


def settings_target(target, project=None):
    """The settings file `--write TARGET` means: user, local, or a path to a .json file."""
    paths = claude_settings_paths(project)
    if target in ("user", "local"):
        return paths[target]
    p = Path(target).expanduser()
    if p.suffix.lower() != ".json":
        raise SystemExit("install: --write takes user, local, or the path of a Claude Code settings .json file")
    return Path(os.path.abspath(p))


def wire_hooks(target, project=None, config=None, dry_run=False):
    """Merge the fragment into one settings file: replaces runwatch's own entries, keeps every other hook."""
    import copy
    path = settings_target(target, project)
    fragment = hooks_fragment(config)
    try:
        settings = _read_settings(path)
    except (OSError, ValueError) as e:
        raise SystemExit(f"install: {path} could not be read as JSON ({e}); nothing was written. "
                         "Fix it or add the fragment from `runwatch install --hooks` by hand.")
    new = copy.deepcopy(settings)
    _strip_runwatch(new)
    hooks = new.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise SystemExit(f"install: \"hooks\" in {path} is not an object; nothing was written")
    for event, groups in fragment["hooks"].items():
        current = hooks.setdefault(event, [])
        if not isinstance(current, list):
            raise SystemExit(f"install: \"hooks\".\"{event}\" in {path} is not a list; nothing was written")
        current.extend(groups)
    changed = json.dumps(new) != json.dumps(settings)
    existed = Path(path).exists()
    backup = None
    if changed and not dry_run:
        backup = _write_settings(path, new)
    if not dry_run:
        _set_recorded(path, True, created=changed and not existed)
    return {"path": str(path), "changed": changed, "dry_run": dry_run, "created": changed and not existed,
            "backup": str(backup) if backup else None, "fragment": fragment}


def unwire_hooks(path, dry_run=False):
    """Take runwatch's hook entries out of one settings file; a file runwatch created and left empty goes too.
    -> {"path", "removed", "backup", "deleted", "error"}."""
    out = {"path": str(path), "removed": 0, "backup": None, "deleted": False, "error": None}
    try:
        settings = _read_settings(path)
    except (OSError, ValueError) as e:
        out["error"] = f"{path} could not be read as JSON ({e}); runwatch's hook entries, if any, were left in it"
        return out
    out["removed"] = _strip_runwatch(settings)
    if out["removed"] and not dry_run:
        if not settings and _was_created(path):
            Path(path).unlink()
            out["deleted"] = True
            if Path(path).parent.name == ".claude":
                try:
                    Path(path).parent.rmdir()  # only when nothing else is in it
                except OSError:
                    pass
        else:
            backup = _write_settings(path, settings)
            out["backup"] = str(backup) if backup else None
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
        if res["error"]:
            warnings.append(res["error"])
        elif res["deleted"]:
            removed.append(f"hooks ({p}, which runwatch had created)")
        elif res["removed"]:
            removed.append(f"hooks ({res['removed']} entries from {p}; backup {res['backup']})")


def hooks_report(cwd=None):
    """Whether runwatch's Claude Code hooks are wired, read from the settings files Claude Code reads."""
    from .hooks import EVENTS
    want = {name: event for event, name, _ in HOOK_SPECS}
    files, wired, misplaced, stale, errors, disabled = [], {}, [], [], [], []
    for p in _hook_candidates(project=cwd):
        if not p.exists():
            continue
        try:
            settings = _read_settings(p)
        except (OSError, ValueError) as e:
            errors.append(f"{p} could not be read as JSON ({e})")
            continue
        if settings.get("disableAllHooks") is True:
            disabled.append(str(p))
        found = {}
        hooks = settings.get("hooks") if isinstance(settings.get("hooks"), dict) else {}
        for event, groups in hooks.items():
            for g in groups if isinstance(groups, list) else []:
                for h in (g.get("hooks") if isinstance(g, dict) and isinstance(g.get("hooks"), list) else []):
                    name = runwatch_hook_of(h)
                    if name is None:
                        continue
                    if want.get(name) != event:
                        misplaced.append(f"`runwatch hook {name}` is under {event} in {p} (it belongs under {want[name]})")
                        continue
                    found[name] = event
                    wired.setdefault(name, str(p))
                    prog = _handler_program(h)
                    gone = (not shutil.which(prog)) if not os.path.isabs(prog) else not Path(prog).exists()
                    if gone and prog not in stale:
                        stale.append(prog)
        if found:
            files.append({"path": str(p), "hooks": sorted(found, key=EVENTS.index)})
    names = [n for n in EVENTS if n in wired]
    state = "wired" if len(names) == len(EVENTS) else ("partly wired" if names else "not wired")
    return {"state": state, "wired": names, "missing": [n for n in EVENTS if n not in wired], "files": files,
            "misplaced": misplaced, "stale": stale, "errors": errors, "disabled": disabled}

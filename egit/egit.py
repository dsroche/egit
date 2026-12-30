#!/usr/bin/env python3
import os
import sys
import copy
import json
import argparse
import getpass
import shlex
import shutil
import signal
import socket
from pathlib import Path
from typing import Any, NotRequired, TypedDict, cast
import subprocess

from .locksync import LocalFolderManager, LocalState, LockSync, LockSyncError, LockType

DEFAULT_TIMEOUT_MINS: int = 20

# ==========================================
# 0. Type Definitions (mypy --strict)
# ==========================================
class ProjectConfig(TypedDict):
    ciphertext_dir: str
    timeout: NotRequired[int | float | None]

class GlobalConfig(TypedDict):
    default: str | None
    timeout: NotRequired[int | float | None]
    projects: dict[str, ProjectConfig]

class LocalConfig(TypedDict):
    remote_host: str
    remote_path: str

class ProjectPaths(TypedDict):
    working_cipher: Path
    staging_locksync: Path
    staging_cipher: Path
    working_plain: Path
    working_repo: Path
    staging_plain: Path
    local_config: Path

class EgitArgs(argparse.Namespace):
    project: str | None = None
    force: bool = False
    dangerous_force: bool = False
    timeout: float | None = None
    command: str = ""
    remote: bool = False
    local: bool = False
    remote_host: str | None = None
    remote_path: str | None = None

class EgitError(Exception):
    """Custom exception for predictable egit errors."""
    pass

# ==========================================
# 1. XDG Path Resolution
# ==========================================
def get_xdg_paths() -> tuple[Path, Path, Path]:
    config_home: str = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    config_dir: Path = Path(config_home) / "egit"

    data_home: str = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    vaults_dir: Path = Path(data_home) / "egit" / "vaults"

    uid: int = os.getuid()
    runtime_dir: str = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    run_dir: Path = Path(runtime_dir) / "egit"

    return config_dir, vaults_dir, run_dir

CONFIG_DIR: Path
VAULTS_DIR: Path
RUN_DIR: Path
CONFIG_DIR, VAULTS_DIR, RUN_DIR = get_xdg_paths()

GLOBAL_CONFIG_FILE: Path = CONFIG_DIR / "config.json"

# ==========================================
# 2. Configuration Management
# ==========================================
def load_global_config() -> GlobalConfig:
    if not GLOBAL_CONFIG_FILE.exists():
        return {"default": None, "projects": {}}
    try:
        with open(GLOBAL_CONFIG_FILE, "r") as f:
            return cast(GlobalConfig, json.load(f))
    except json.JSONDecodeError as e:
        raise EgitError(f"{GLOBAL_CONFIG_FILE} is corrupted or not valid JSON.") from e

def save_global_config(config_data: GlobalConfig) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(GLOBAL_CONFIG_FILE, "w") as f:
        json.dump(config_data, f, indent=2)

def get_project_paths(project_name: str, config_data: GlobalConfig) -> ProjectPaths:
    projects: dict[str, ProjectConfig] = config_data.get("projects", {})
    if project_name not in projects:
        raise EgitError(f"Project '{project_name}' not found in config.")

    base_cipher: Path = Path(projects[project_name]["ciphertext_dir"])
    base_plain: Path = RUN_DIR / project_name

    return {
        "working_cipher": base_cipher / "working",
        "staging_locksync": base_cipher / "staging",
        "staging_cipher": base_cipher / "staging" / "data",
        "working_plain": base_plain / "working",
        "working_repo": base_plain / "working" / "repo",
        "staging_plain": base_plain / "staging",
        "local_config": base_plain / "working" / "egit.json",
    }

def load_local_config(config_path: Path) -> LocalConfig:
    if not config_path.exists():
        raise EgitError(f"Local config '{config_path}' not found.")
    try:
        with open(config_path, "r") as f:
            return cast(LocalConfig, json.load(f))
    except json.JSONDecodeError as e:
        raise EgitError(f"{config_path} is corrupted or not valid JSON.") from e

def save_local_config(config_path: Path, config_data: LocalConfig) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w") as f:
        json.dump(config_data, f, indent=2)

def register_project_in_config(
    project_name: str, config: GlobalConfig, *, force: bool = False
) -> ProjectPaths:
    """Registers a project in the global config and returns its resolved ProjectPaths."""
    if "projects" not in config:
        config["projects"] = {}

    if project_name in config["projects"] and not force:
        raise EgitError(
            f"Project '{project_name}' already exists in {GLOBAL_CONFIG_FILE}. "
            "Use -f / --force to overwrite."
        )

    if project_name not in config["projects"]:
        config["projects"][project_name] = {
            "ciphertext_dir": str(VAULTS_DIR / project_name),
        }

    if not config.get("default"):
        config["default"] = project_name

    save_global_config(config)
    return get_project_paths(project_name, config)

def guess_project_from_cwd(config: GlobalConfig) -> str | None:
    """Tries to determine the target project from the current working directory."""
    try:
        cwd: Path = Path.cwd()
        cwd_resolved: Path = cwd.resolve()
    except OSError:
        return None

    for project_name in config.get("projects", {}):
        paths: ProjectPaths = get_project_paths(project_name, config)
        candidate_dirs: tuple[Path, ...] = (
            paths["working_plain"],
            paths["staging_plain"],
            RUN_DIR / project_name,
            paths["working_cipher"],
            paths["staging_locksync"],
            paths["working_cipher"].parent,
        )
        for candidate in candidate_dirs:
            try:
                if cwd.is_relative_to(candidate) or cwd_resolved.is_relative_to(candidate.resolve()):
                    return project_name
            except OSError:
                continue

    return None

def resolve_single_project(
    args: EgitArgs, config: GlobalConfig, *, guess_from_cwd: bool = False
) -> tuple[str, ProjectPaths]:
    """Helper to resolve the target project for commands that require exactly one."""
    project_name: str | None = args.project
    if not project_name and guess_from_cwd:
        project_name = guess_project_from_cwd(config)
    if not project_name:
        project_name = config.get("default")
    if not project_name:
        raise EgitError("No default project set and no --project specified.")

    paths: ProjectPaths = get_project_paths(project_name, config)
    return project_name, paths

def resolve_timeout_seconds(
    args: EgitArgs, config: GlobalConfig, project_name: str
) -> int | None:
    """Resolves the interactive bash idle timeout in seconds (or None if disabled)."""
    timeout_mins: int | float | None = args.timeout
    if timeout_mins is None:
        proj_cfg: ProjectConfig | None = config.get("projects", {}).get(project_name)
        if proj_cfg is not None and "timeout" in proj_cfg:
            timeout_mins = proj_cfg["timeout"]
    if timeout_mins is None and "timeout" in config:
        timeout_mins = config["timeout"]
    if timeout_mins is None:
        timeout_mins = DEFAULT_TIMEOUT_MINS

    if isinstance(timeout_mins, bool) or not isinstance(timeout_mins, (int, float)):
        raise EgitError("Invalid timeout configuration: timeout must be a number of minutes.")
    if timeout_mins < 0:
        raise EgitError("Timeout must be a non-negative number of minutes (use 0 for no timeout).")
    if timeout_mins == 0:
        return None
    return max(1, round(timeout_mins * 60))

# ==========================================
# 3. Command Handlers
# ==========================================
def handle_status(args: EgitArgs, config: GlobalConfig) -> None:
    target_projects: list[str] = []

    if not args.project:
        target_projects = list(config.get("projects", {}).keys())
        if not target_projects:
            print("No projects configured yet.")
            return
    else:
        target_projects = [args.project]

    print(f"{'PROJECT':<18} {'WORKING':<15} {'STAGING':<15} {'LOCK':<10} {'GIT'}")
    print("-" * 78)

    for p in target_projects:
        paths: ProjectPaths = get_project_paths(p, config)

        working_status: str = get_mount_state(paths["working_plain"])
        staging_status: str = get_mount_state(paths["staging_plain"])
        lock_state: str = get_lock_state(paths)

        git_state: str = "-"
        if working_status != "Unmounted":
            git_state = get_git_state(paths["working_repo"])

        print(f"{p:<18} {working_status:<15} {staging_status:<15} {lock_state:<10} {git_state}")

        if args.remote:
            check_remote_status(paths)

def handle_create(args: EgitArgs, config: GlobalConfig) -> None:
    timeout_seconds: int | None = resolve_timeout_seconds(
        args, config, (args.project or "").strip()
    )
    # 1. Prompt for inputs, cache passphrase in kernel keyring, and register project in config.json
    project_name, remote_host, remote_path, passphrase = resolve_init_inputs(
        args, config, confirm_passphrase=True
    )

    evict_passphrase(project_name)
    key_id: str = cache_passphrase(project_name, passphrase)
    prev_config: GlobalConfig = copy.deepcopy(config)
    paths: ProjectPaths = register_project_in_config(project_name, config, force=args.force)
    vault_dir: Path = paths["working_cipher"].parent
    vault_existed: bool = vault_dir.exists()
    working_existed: bool = paths["working_cipher"].exists()
    staging_existed: bool = paths["staging_locksync"].exists()
    local_config: LocalConfig = {"remote_host": remote_host, "remote_path": remote_path}
    locksync: LockSync = get_locksync(paths, local_config, force=args.force)

    try:
        verify_no_active_transaction(paths, dangerous_force=args.dangerous_force)
        unmount_fuse(paths["staging_plain"])
        unmount_fuse(paths["working_plain"])

        # 2. Initialize working/ ciphertext with gocryptfs -init and mount it R/W
        init_gocryptfs(paths["working_cipher"], key_id, force=args.force)
        mount_gocryptfs(paths["working_cipher"], paths["working_plain"], key_id, readonly=False)

        # 3. Write egit.json inside working/, initialize working/repo/ with git init, and create initial commit
        save_local_config(paths["local_config"], local_config)
        git_init_working_repo(paths["working_repo"], force=args.force)

        # 4. Initialize remote & local staging via LockSync.create() and acquire RW lock via LockSync.edit()
        locksync.create()
        locksync.edit()

        # 5. Initialize staging/data/ with gocryptfs -init, mount R/W, git init --bare, and push main
        init_gocryptfs(paths["staging_cipher"], key_id, force=args.force)
        mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=False)
        git_init_bare_repo(paths["staging_plain"])
        git_configure_origin_and_push_main(paths["working_repo"], paths["staging_plain"])

        # 6. Finish via the write workflow: unmount staging R/W, LockSync.save(), and remount staging RO
        handle_write(args, project_name, paths)
    except Exception:
        try:
            unmount_fuse(paths["staging_plain"])
        except Exception:
            pass
        if get_lock_state(paths) == LocalState.EDITING:
            try:
                locksync.lock_mgr.release(LockType.RW)
            except Exception:
                pass
        try:
            unmount_fuse(paths["working_plain"])
        except Exception:
            pass
        cleanup_failed_vault_init(
            paths,
            vault_existed=vault_existed,
            working_existed=working_existed,
            staging_existed=staging_existed,
        )
        save_global_config(prev_config)
        evict_passphrase(project_name)
        raise

    print(f"Project '{project_name}' created and open.")
    launch_interactive_shell(project_name, paths, timeout_seconds=timeout_seconds)

def handle_bootstrap(args: EgitArgs, config: GlobalConfig) -> None:
    timeout_seconds: int | None = resolve_timeout_seconds(
        args, config, (args.project or "").strip()
    )
    # 1. Prompt for inputs and cache passphrase in kernel keyring
    project_name, remote_host, remote_path, passphrase = resolve_init_inputs(args, config)

    evict_passphrase(project_name)
    key_id: str = cache_passphrase(project_name, passphrase)

    # 2. Register the project in ~/.config/egit/config.json
    prev_config: GlobalConfig = copy.deepcopy(config)
    paths: ProjectPaths = register_project_in_config(project_name, config, force=args.force)
    vault_dir: Path = paths["working_cipher"].parent
    vault_existed: bool = vault_dir.exists()
    working_existed: bool = paths["working_cipher"].exists()
    staging_existed: bool = paths["staging_locksync"].exists()
    local_config: LocalConfig = {"remote_host": remote_host, "remote_path": remote_path}
    locksync: LockSync = get_locksync(paths, local_config, force=args.force)

    try:
        verify_no_active_transaction(paths, dangerous_force=args.dangerous_force)
        unmount_fuse(paths["staging_plain"])
        unmount_fuse(paths["working_plain"])

        # 3. Run LockSync.add() on staging/ to pull remote ciphertext under RO lock and set a-w
        locksync.add()

        # 4. Mount staging/data/ Read-Only (-ro) first so a wrong passphrase fails immediately
        mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=True)

        # 5. Initialize machine-local working/ gocryptfs vault, mount R/W, write egit.json, and clone staging
        init_gocryptfs(paths["working_cipher"], key_id, force=args.force)
        mount_gocryptfs(paths["working_cipher"], paths["working_plain"], key_id, readonly=False)
        save_local_config(paths["local_config"], local_config)
        git_clone_staging_to_working(paths["staging_plain"], paths["working_repo"], force=args.force)
    except Exception:
        try:
            unmount_fuse(paths["staging_plain"])
        except Exception:
            pass
        try:
            unmount_fuse(paths["working_plain"])
        except Exception:
            pass
        cleanup_failed_vault_init(
            paths,
            vault_existed=vault_existed,
            working_existed=working_existed,
            staging_existed=staging_existed,
        )
        save_global_config(prev_config)
        evict_passphrase(project_name)
        raise

    print(f"Project '{project_name}' bootstrapped and open.")
    launch_interactive_shell(project_name, paths, timeout_seconds=timeout_seconds)

def handle_open(
    args: EgitArgs,
    project_name: str,
    paths: ProjectPaths,
    config: GlobalConfig | None = None,
    *,
    merge: bool = True,
) -> None:
    timeout_seconds: int | None = None
    if merge:
        effective_config: GlobalConfig = config if config is not None else {"default": None, "projects": {}}
        timeout_seconds = resolve_timeout_seconds(args, effective_config, project_name)

    # 1. Ensure passphrase is in keyring and mount working/ R/W if not already mounted
    key_id, newly_cached = ensure_passphrase_in_keyring(project_name)
    try:
        working_state: str = get_mount_state(paths["working_plain"])
        if working_state == "Mounted (RO)":
            unmount_fuse(paths["working_plain"])
            working_state = "Unmounted"
        if working_state == "Unmounted":
            mount_gocryptfs(paths["working_cipher"], paths["working_plain"], key_id, readonly=False)

        if not args.local:
            # 2. Verify staging has no active EDITING or SYNCING lock state (unless -ff)
            verify_no_active_transaction(paths, dangerous_force=args.dangerous_force)

            # 3. Unmount staging if mounted, then sync latest ciphertext from remote
            if os.path.ismount(paths["staging_plain"]):
                unmount_fuse(paths["staging_plain"])

            local_config: LocalConfig = load_local_config(paths["local_config"])
            locksync: LockSync = get_locksync(paths, local_config, force=args.dangerous_force)
            locksync.sync()

            # 4. Mount staging/data/ Read-Only (-ro) using cached passphrase
            mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=True)
    except Exception:
        if newly_cached and not os.path.ismount(paths["working_plain"]):
            evict_passphrase(project_name)
        raise

    # 5. Fetch upstream refs and (if merge=True) attempt fast-forward merge in working/repo
    if not args.local:
        git_fetch_and_ff_merge(paths["working_repo"], merge=merge)

    if merge:
        if args.local:
            print(f"Project '{project_name}' is open (local only).")
        else:
            print(f"Project '{project_name}' is open.")
        launch_interactive_shell(project_name, paths, timeout_seconds=timeout_seconds)
    else:
        print(f"Fetched latest changes for '{project_name}'.")

def handle_fetch(args: EgitArgs, project_name: str, paths: ProjectPaths, config: GlobalConfig | None = None) -> None:
    handle_open(args, project_name, paths, config, merge=False)

def handle_close(args: EgitArgs, project_name: str, paths: ProjectPaths) -> None:
    # 1a. Check for active transaction on staging (requires -ff / --dangerous-force)
    verify_no_active_transaction(paths, dangerous_force=args.dangerous_force)

    # 1b. Check for uncommitted or unpushed Git changes in working/repo (requires -f / --force)
    if get_mount_state(paths["working_plain"]) != "Unmounted":
        has_changes, git_state = has_uncommitted_or_unpushed_changes(paths["working_repo"])
        if has_changes and not args.force:
            raise EgitError(
                f"Working repository for '{project_name}' has unsaved changes ({git_state}). "
                "Use -f / --force to close anyway."
            )

    # 2. Unmount staging and working via fusermount -u and clean up empty mountpoint dirs
    unmount_fuse(paths["staging_plain"])
    unmount_fuse(paths["working_plain"])
    cleanup_all_empty_mount_dirs()

    # 3. Revoke and unlink session passphrase from kernel keyring
    evict_passphrase(project_name)
    print(f"Project '{project_name}' is closed.")

def handle_dirty(args: EgitArgs, project_name: str, paths: ProjectPaths) -> None:
    # 1. Verify working is mounted so egit.json is accessible and no transaction is active
    ensure_working_mounted(project_name, paths)
    verify_no_active_transaction(paths, dangerous_force=args.dangerous_force)

    key_id, _ = ensure_passphrase_in_keyring(project_name)
    local_config: LocalConfig = load_local_config(paths["local_config"])
    locksync: LockSync = get_locksync(paths, local_config, force=args.dangerous_force)

    # 2. Unmount staging if currently mounted (e.g. RO) before modifying ciphertext
    was_staging_mounted: bool = os.path.ismount(paths["staging_plain"])
    if was_staging_mounted:
        unmount_fuse(paths["staging_plain"])

    # 3. Acquire remote RW lock, sync upstream ciphertext down, and make staging/data u+w
    try:
        locksync.edit()
    except Exception:
        if (
            was_staging_mounted
            and get_lock_state(paths) == LocalState.NONE
            and not os.path.ismount(paths["staging_plain"])
        ):
            try:
                mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=True)
            except Exception:
                pass
        raise

    # 4. Mount staging/data/ R/W using cached passphrase
    try:
        mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=False)
    except Exception:
        locksync.lock_mgr.release(LockType.RW)
        raise

    print(f"Staging for '{project_name}' is locked (EDITING) and mounted R/W.")

def handle_write(args: EgitArgs, project_name: str, paths: ProjectPaths) -> None:
    # 1. Verify working is mounted and staging has an active EDITING lock
    ensure_working_mounted(project_name, paths)
    lock_state: LocalState = get_lock_state(paths)
    if lock_state != LocalState.EDITING:
        raise EgitError(
            f"Staging for '{project_name}' is not in EDITING state (current lock state: {lock_state})."
        )

    key_id, _ = ensure_passphrase_in_keyring(project_name)
    local_config: LocalConfig = load_local_config(paths["local_config"])
    locksync: LockSync = get_locksync(paths, local_config, force=args.dangerous_force)

    # 2. Unmount staging R/W to flush all FUSE writes to disk before rsyncing
    unmount_fuse(paths["staging_plain"])

    # 3. Upload staging/data/ ciphertext to remote, release lock, and set a-w
    locksync.save()

    # 4. Remount staging/data/ Read-Only (-ro)
    mount_gocryptfs(paths["staging_cipher"], paths["staging_plain"], key_id, readonly=True)
    print(f"Staging for '{project_name}' is synced, unlocked, and remounted RO.")

def handle_push(args: EgitArgs, project_name: str, paths: ProjectPaths) -> None:
    # 1. Verify working is mounted and working/repo has commits ready to push
    ensure_working_mounted(project_name, paths)
    if not has_unpushed_commits(paths["working_repo"]) and not args.force:
        raise EgitError(
            f"Working repository for '{project_name}' has no unpushed commits. "
            "Commit your changes first, or use -f / --force to push anyway."
        )

    # 2. Prep (dirty): unmount staging RO, lock & sync down via locksync.edit(), mount staging R/W
    handle_dirty(args, project_name, paths)

    # 3. Git Push: push from working/repo to staging (halts with lock & R/W mount intact on failure)
    git_push_to_staging(paths["working_repo"])

    # 4. Finalize (write): unmount staging R/W, sync up & unlock via locksync.save(), remount RO
    handle_write(args, project_name, paths)
    print(f"Successfully pushed '{project_name}'.")

# ==========================================
# 4. Keyring, FUSE, LockSync & Git Helpers
# ==========================================
def get_keyring_key_name(project_name: str) -> str:
    return f"egit:{project_name}"

def ensure_user_keyring_linked() -> None:
    """Ensures the user keyring (@u) is linked into the session keyring (@s) so keys in @u are possessed."""
    subprocess.run(
        ["keyctl", "link", "@u", "@s"],
        capture_output=True,
        text=True,
    )

def find_keyring_key(project_name: str) -> str | None:
    """Searches the user keyring (@u) for the project's key ID."""
    ensure_user_keyring_linked()
    key_name: str = get_keyring_key_name(project_name)
    res = subprocess.run(
        ["keyctl", "search", "@u", "user", key_name],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    key_id: str = res.stdout.strip()
    return key_id or None

def cache_passphrase(project_name: str, passphrase: str) -> str:
    """Stores the project passphrase in the Linux user keyring (@u) and returns its key ID."""
    if not passphrase:
        raise EgitError("Passphrase cannot be empty.")
    ensure_user_keyring_linked()
    key_name: str = get_keyring_key_name(project_name)
    try:
        res = subprocess.run(
            ["keyctl", "padd", "user", key_name, "@u"],
            input=passphrase,
            capture_output=True,
            text=True,
            check=True,
        )
        key_id: str = res.stdout.strip()
        subprocess.run(
            ["keyctl", "setperm", key_id, "0x3f3f0000"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"Failed to cache passphrase in kernel keyring: {e.stderr.strip()}") from e
    return key_id

def prompt_nonempty(prompt: str) -> str:
    """Prompts the user for a non-empty string."""
    try:
        value: str = input(prompt).strip()
    except EOFError as e:
        raise EgitError(f"Missing required input for: {prompt.strip()}") from e
    if not value:
        raise EgitError(f"Input cannot be empty ({prompt.strip()}).")
    return value

def prompt_passphrase(prompt: str) -> str:
    """Prompts for a passphrase via TTY or stdin if piped."""
    if sys.stdin.isatty():
        passphrase: str = getpass.getpass(prompt)
    else:
        line: str = sys.stdin.readline()
        if not line:
            raise EgitError("Passphrase input was empty or EOF reached.")
        passphrase = line.rstrip("\r\n")
    if not passphrase:
        raise EgitError("Passphrase cannot be empty.")
    return passphrase

def resolve_init_inputs(
    args: EgitArgs, config: GlobalConfig, *, confirm_passphrase: bool = False
) -> tuple[str, str, str, str]:
    """Resolves or prompts for (project_name, remote_host, remote_path, passphrase)."""
    project_name: str = (args.project or "").strip()
    if not project_name or "/" in project_name or "\0" in project_name or project_name in {".", ".."}:
        raise EgitError(f"Invalid project name: '{project_name}'.")

    if project_name in config.get("projects", {}) and not args.force:
        raise EgitError(
            f"Project '{project_name}' already exists in {GLOBAL_CONFIG_FILE}. "
            "Use -f / --force to overwrite."
        )

    base_cipher: Path = VAULTS_DIR / project_name
    if (
        project_name in config.get("projects", {})
        and "ciphertext_dir" in config["projects"][project_name]
    ):
        base_cipher = Path(config["projects"][project_name]["ciphertext_dir"])

    if not args.force:
        if (base_cipher / "working" / "gocryptfs.conf").exists() or (base_cipher / "staging" / "data").exists():
            raise EgitError(
                f"Vault directory '{base_cipher}' already exists. "
                "Use -f / --force to overwrite."
            )

    remote_host: str = (args.remote_host or "").strip()
    if not remote_host:
        remote_host = prompt_nonempty("Remote host (e.g. user@server.example.com): ")

    remote_path: str = (args.remote_path or "").strip()
    if not remote_path:
        remote_path = prompt_nonempty(f"Remote path (e.g. /var/git/{project_name}): ")

    passphrase: str = prompt_passphrase(f"Passphrase for '{project_name}': ")
    if confirm_passphrase:
        confirm: str = prompt_passphrase(f"Confirm passphrase for '{project_name}': ")
        if passphrase != confirm:
            raise EgitError("Passphrases do not match.")
    return project_name, remote_host, remote_path, passphrase

def ensure_passphrase_in_keyring(project_name: str) -> tuple[str, bool]:
    """Returns (key_id, newly_cached), prompting the user if not already in the keyring."""
    existing_id: str | None = find_keyring_key(project_name)
    if existing_id is not None:
        return existing_id, False

    passphrase: str = prompt_passphrase(f"Passphrase for '{project_name}': ")
    key_id: str = cache_passphrase(project_name, passphrase)
    return key_id, True

def evict_passphrase(project_name: str) -> None:
    """Revokes and unlinks the project passphrase from the Linux user keyring (@u)."""
    key_name: str = get_keyring_key_name(project_name)
    while True:
        key_id: str | None = find_keyring_key(project_name)
        if key_id is None:
            break
        subprocess.run(["keyctl", "revoke", key_id], capture_output=True, text=True)
        unlink_res = subprocess.run(["keyctl", "unlink", key_id, "@u"], capture_output=True, text=True)
        if unlink_res.returncode != 0:
            break
    subprocess.run(["keyctl", "purge", "user", key_name], capture_output=True, text=True)

def _run_gocryptfs(args: list[str], key_id: str, err_prefix: str) -> None:
    """Runs gocryptfs with args, piping the cached passphrase from keyctl."""
    key_proc = subprocess.Popen(
        ["keyctl", "print", key_id],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        res = subprocess.run(
            ["gocryptfs", *args],
            stdin=key_proc.stdout,
            capture_output=True,
            text=True,
        )
    finally:
        if key_proc.stdout is not None:
            key_proc.stdout.close()
        key_stderr_bytes: bytes = key_proc.stderr.read() if key_proc.stderr is not None else b""
        if key_proc.stderr is not None:
            key_proc.stderr.close()
        key_rc: int = key_proc.wait()

    if key_rc != 0:
        err: str = key_stderr_bytes.decode(errors="replace").strip()
        raise EgitError(f"Failed to read passphrase from kernel keyring (key {key_id}): {err}")
    if res.returncode != 0:
        err_msg: str = res.stderr.strip() or res.stdout.strip()
        raise EgitError(f"{err_prefix}: {err_msg}")

def init_gocryptfs(cipher_dir: Path, key_id: str, *, force: bool = False) -> None:
    """Initializes a gocryptfs vault at cipher_dir using the cached passphrase in keyctl."""
    if cipher_dir.exists() and any(cipher_dir.iterdir()):
        if not force:
            raise EgitError(
                f"Ciphertext directory '{cipher_dir}' is not empty. "
                "Use -f / --force to overwrite."
            )
        subprocess.run(["chmod", "-R", "u+w", str(cipher_dir)], capture_output=True, text=True)
        for child in cipher_dir.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()

    cipher_dir.mkdir(parents=True, exist_ok=True)
    _run_gocryptfs(
        ["-init", "-q", str(cipher_dir)],
        key_id,
        f"Failed to initialize gocryptfs vault at '{cipher_dir}'",
    )

def mount_gocryptfs(cipher_dir: Path, mount_point: Path, key_id: str, *, readonly: bool = False) -> None:
    """Mounts a gocryptfs vault by piping the cached passphrase from keyctl."""
    if not (cipher_dir / "gocryptfs.conf").exists():
        raise EgitError(f"gocryptfs configuration not found in '{cipher_dir}'.")

    mount_point.mkdir(parents=True, exist_ok=True)

    args: list[str] = ["-ro"] if readonly else []
    args.extend([str(cipher_dir), str(mount_point)])
    try:
        _run_gocryptfs(
            args,
            key_id,
            f"Failed to mount '{cipher_dir}' at '{mount_point}'",
        )
    except Exception:
        cleanup_mount_point(mount_point)
        raise

def remove_empty_dir(path: Path) -> bool:
    """Removes path if it is an existing, unmounted, empty directory. Returns True if removed."""
    if not path.exists() or not path.is_dir() or path.is_symlink() or os.path.ismount(path):
        return False
    try:
        path.rmdir()
        return True
    except OSError:
        return False

def cleanup_mount_point(mount_point: Path) -> None:
    """Removes an unmounted empty mountpoint and empty parent directories up to RUN_DIR."""
    curr: Path = mount_point
    while True:
        if not remove_empty_dir(curr):
            break
        if curr == RUN_DIR or curr.parent == curr:
            break
        curr = curr.parent

def cleanup_failed_vault_init(
    paths: ProjectPaths,
    *,
    vault_existed: bool,
    working_existed: bool,
    staging_existed: bool,
) -> None:
    """Removes newly created vault directories after a failed create or bootstrap."""
    vault_dir: Path = paths["working_cipher"].parent
    if not vault_existed:
        if vault_dir.exists():
            subprocess.run(["chmod", "-R", "u+w", str(vault_dir)], capture_output=True, text=True)
            shutil.rmtree(vault_dir, ignore_errors=True)
        remove_empty_dir(VAULTS_DIR)
        return

    if not working_existed and paths["working_cipher"].exists():
        subprocess.run(["chmod", "-R", "u+w", str(paths["working_cipher"])], capture_output=True, text=True)
        shutil.rmtree(paths["working_cipher"], ignore_errors=True)
    if not staging_existed and paths["staging_locksync"].exists():
        subprocess.run(["chmod", "-R", "u+w", str(paths["staging_locksync"])], capture_output=True, text=True)
        shutil.rmtree(paths["staging_locksync"], ignore_errors=True)
    remove_empty_dir(vault_dir)
    remove_empty_dir(VAULTS_DIR)

def cleanup_all_empty_mount_dirs() -> None:
    """Cleans up any empty unmounted mountpoint directories under RUN_DIR."""
    if not RUN_DIR.exists() or not RUN_DIR.is_dir() or os.path.ismount(RUN_DIR):
        return
    for project_dir in list(RUN_DIR.iterdir()):
        if project_dir.is_dir() and not project_dir.is_symlink() and not os.path.ismount(project_dir):
            for child in list(project_dir.iterdir()):
                remove_empty_dir(child)
            remove_empty_dir(project_dir)
    remove_empty_dir(RUN_DIR)

def launch_interactive_shell(
    project_name: str,
    paths: ProjectPaths,
    *,
    timeout_seconds: int | None = DEFAULT_TIMEOUT_MINS * 60,
) -> None:
    """If running in a terminal, launches an interactive bash shell in working/repo and closes on exit."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return
    repo_path: Path = paths["working_repo"]
    env: dict[str, str] = os.environ.copy()
    rc_lines: list[str] = [
        "if [ -f /etc/bash.bashrc ]; then . /etc/bash.bashrc; fi",
        "if [ -f ~/.bashrc ]; then . ~/.bashrc; fi",
    ]
    if timeout_seconds is not None and timeout_seconds > 0:
        env["TMOUT"] = str(timeout_seconds)
        rc_lines.extend([
            "unset IGNOREEOF",
            "set +o ignoreeof",
            f"TMOUT={timeout_seconds}",
        ])
    else:
        env.pop("TMOUT", None)
        rc_lines.append("unset TMOUT")

    r_fd, w_fd = os.pipe()
    try:
        rc_script: str = f"exec {r_fd}<&-\n" + "\n".join(rc_lines) + "\n"
        os.write(w_fd, rc_script.encode())
    finally:
        os.close(w_fd)

    print(f"Launching interactive bash shell in '{repo_path}' (exit shell to close)...")
    try:
        proc = subprocess.Popen(
            ["bash", "--rcfile", f"/dev/fd/{r_fd}", "-i"],
            cwd=repo_path,
            env=env,
            pass_fds=(r_fd,),
        )
    finally:
        os.close(r_fd)
    old_sigint = signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        proc.wait()
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        # clear the terminal
        # \033[H  : cursor to home (1,1)
        # \033[2J : clear visible screen
        # \033[3J : clear scrollback buffer
        sys.stdout.write("\033[H\033[2J\033[3J")
        sys.stdout.flush()
    close_args = EgitArgs(project=project_name, command="close")
    handle_close(close_args, project_name, paths)

def unmount_fuse(mount_point: Path) -> None:
    """Unmounts a FUSE mountpoint via fusermount -u if currently mounted and removes empty mount dirs."""
    if not os.path.ismount(mount_point):
        cleanup_mount_point(mount_point)
        return
    try:
        subprocess.run(
            ["fusermount", "-u", str(mount_point)],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"Failed to unmount '{mount_point}': {e.stderr.strip()}") from e
    cleanup_mount_point(mount_point)

def get_mount_state(mount_point: Path) -> str:
    """Returns 'Unmounted', 'Mounted (R/W)', or 'Mounted (RO)'."""
    if not os.path.ismount(mount_point):
        return "Unmounted"

    try:
        st = os.statvfs(mount_point)
        if st.f_flag & os.ST_RDONLY:
            return "Mounted (RO)"
        return "Mounted (R/W)"
    except OSError:
        return "Mounted (???)"

def get_locksync(paths: ProjectPaths, local_config: LocalConfig, *, force: bool = False) -> LockSync:
    """Creates a LockSync instance for the project's staging directory."""
    return LockSync(
        local_dir=paths["staging_locksync"],
        remote_server=local_config["remote_host"],
        remote_dir=local_config["remote_path"],
        force=force,
    )

def get_lock_state(paths: ProjectPaths) -> LocalState:
    """Reads the locksync state (NONE, SYNCING, EDITING) from the staging directory."""
    mgr = LocalFolderManager(paths["staging_locksync"])
    return mgr.get_current_state()

def ensure_working_mounted(project_name: str, paths: ProjectPaths) -> None:
    """Ensures the project's working directory is mounted R/W."""
    state: str = get_mount_state(paths["working_plain"])
    if state == "Unmounted":
        raise EgitError(
            f"Project '{project_name}' is not open (working directory is unmounted). "
            "Run 'egit open' first."
        )
    if state == "Mounted (RO)":
        raise EgitError(
            f"Working directory for '{project_name}' is mounted read-only. "
            "Run 'egit open' to remount it R/W."
        )

def verify_no_active_transaction(paths: ProjectPaths, *, dangerous_force: bool = False) -> None:
    """Ensures staging has no active locksync lock and is not mounted R/W unless dangerous_force is set."""
    lock_state: LocalState = get_lock_state(paths)
    staging_mount: str = get_mount_state(paths["staging_plain"])

    if lock_state != LocalState.NONE and not dangerous_force:
        raise EgitError(
            f"Staging has an active locksync lock ({lock_state}). "
            "Use -ff / --dangerous-force to override."
        )
    if staging_mount == "Mounted (R/W)" and not dangerous_force:
        raise EgitError(
            "Staging is currently mounted R/W (active transaction). "
            "Use -ff / --dangerous-force to override."
        )

def git_init_working_repo(repo_path: Path, *, force: bool = False) -> None:
    """Initializes working/repo/ with git init on branch 'main' and creates the initial commit."""
    if repo_path.exists() and any(repo_path.iterdir()):
        if not force:
            raise EgitError(
                f"Working repository directory '{repo_path}' already exists and is not empty. "
                "Use -f / --force to overwrite."
            )
        shutil.rmtree(repo_path)

    repo_path.mkdir(parents=True, exist_ok=True)

    try:
        subprocess.run(
            ["git", "-C", str(repo_path), "init", "-b", "main"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"git init failed in '{repo_path}': {e.stderr.strip()}") from e

    commit_cmd: list[str] = ["git", "-C", str(repo_path)]
    name_res = subprocess.run(
        ["git", "-C", str(repo_path), "config", "user.name"],
        capture_output=True,
        text=True,
    )
    email_res = subprocess.run(
        ["git", "-C", str(repo_path), "config", "user.email"],
        capture_output=True,
        text=True,
    )
    if name_res.returncode != 0 or not name_res.stdout.strip():
        user: str = getpass.getuser() or "egit"
        commit_cmd.extend(["-c", f"user.name={user}"])
    if email_res.returncode != 0 or not email_res.stdout.strip():
        user = getpass.getuser() or "egit"
        host: str = socket.gethostname() or "localhost"
        commit_cmd.extend(["-c", f"user.email={user}@{host}"])

    commit_cmd.extend(["commit", "--allow-empty", "-m", "Initial commit"])
    try:
        subprocess.run(
            commit_cmd,
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"Failed to create initial commit in '{repo_path}': {e.stderr.strip()}") from e

def git_init_bare_repo(bare_path: Path) -> None:
    """Initializes a bare Git repository on branch 'main' at bare_path."""
    bare_path.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["git", "-C", str(bare_path), "init", "--bare", "-b", "main"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"git init --bare failed in '{bare_path}': {e.stderr.strip()}") from e

def git_configure_origin_and_push_main(repo_path: Path, staging_plain: Path) -> None:
    """Adds origin pointing to staging_plain and pushes 'main'."""
    remote_res = subprocess.run(
        ["git", "-C", str(repo_path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
    )
    remote_cmd: list[str]
    if remote_res.returncode == 0:
        remote_cmd = ["git", "-C", str(repo_path), "remote", "set-url", "origin", str(staging_plain)]
    else:
        remote_cmd = ["git", "-C", str(repo_path), "remote", "add", "origin", str(staging_plain)]

    try:
        subprocess.run(remote_cmd, capture_output=True, text=True, check=True)
        subprocess.run(
            ["git", "-C", str(repo_path), "push", "-u", "origin", "main"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"Failed to push initial commit to staging: {e.stderr.strip()}") from e

def git_clone_staging_to_working(staging_plain: Path, working_repo: Path, *, force: bool = False) -> None:
    """Clones the mounted bare staging repository into working/repo/."""
    if working_repo.exists() and any(working_repo.iterdir()):
        if not force:
            raise EgitError(
                f"Working repository directory '{working_repo}' already exists and is not empty. "
                "Use -f / --force to overwrite."
            )
        shutil.rmtree(working_repo)

    try:
        subprocess.run(
            ["git", "clone", str(staging_plain), str(working_repo)],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"git clone from staging failed: {e.stderr.strip()}") from e

def get_git_state(repo_path: Path) -> str:
    """Inspects working/repo for uncommitted changes and ahead/behind status."""
    if not (repo_path / ".git").exists():
        return "No repo"

    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), "status", "--porcelain=v1", "--branch"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return "Error"

    lines: list[str] = res.stdout.splitlines()
    branch_line: str = lines[0] if lines else ""
    file_lines: list[str] = lines[1:]

    states: list[str] = []
    if file_lines:
        states.append("Uncommitted")

    has_ahead: bool = "ahead " in branch_line
    has_behind: bool = "behind " in branch_line
    if not has_ahead and "..." not in branch_line:
        unpushed_res = subprocess.run(
            ["git", "-C", str(repo_path), "rev-list", "--count", "HEAD", "--not", "--remotes=origin"],
            capture_output=True,
            text=True,
        )
        if unpushed_res.returncode == 0 and unpushed_res.stdout.strip() not in {"", "0"}:
            has_ahead = True

    if has_ahead and has_behind:
        states.append("Diverged")
    elif has_ahead:
        states.append("Unpushed")
    elif has_behind:
        states.append("Behind")

    if not states:
        return "Clean"
    return ", ".join(states)

def has_uncommitted_or_unpushed_changes(repo_path: Path) -> tuple[bool, str]:
    """Returns (has_unsaved_work, git_state_description) for working/repo."""
    state: str = get_git_state(repo_path)
    if state in {"Clean", "Behind"}:
        return False, state
    return True, state

def has_unpushed_commits(repo_path: Path) -> bool:
    """Checks whether working/repo has local commits ready to be pushed to origin."""
    if not (repo_path / ".git").exists():
        raise EgitError(f"Git repository not found at '{repo_path}'.")

    state: str = get_git_state(repo_path)
    return "Unpushed" in state or "Diverged" in state

def git_push_to_staging(repo_path: Path) -> None:
    """Pushes committed changes from working/repo to origin (staging)."""
    if not (repo_path / ".git").exists():
        raise EgitError(f"Git repository not found at '{repo_path}'.")

    upstream_res = subprocess.run(
        ["git", "-C", str(repo_path), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
        capture_output=True,
        text=True,
    )
    if upstream_res.returncode == 0:
        push_cmd: list[str] = ["git", "-C", str(repo_path), "push"]
    else:
        push_cmd = ["git", "-C", str(repo_path), "push", "-u", "origin", "HEAD"]

    push_res = subprocess.run(
        push_cmd,
        capture_output=True,
        text=True,
    )
    if push_res.returncode != 0:
        err_detail: str = push_res.stderr.strip() or push_res.stdout.strip()
        raise EgitError(
            f"git push to staging failed in '{repo_path}':\n"
            f"{err_detail}\n"
            "Staging remains locked (EDITING) and mounted R/W. "
            "Resolve the divergence in working/repo, push to staging manually, and finish with 'egit write'."
        )

def git_fetch_and_ff_merge(repo_path: Path, *, merge: bool = True) -> None:
    """Fetches from origin and optionally attempts a fast-forward merge, warning on divergence."""
    if not (repo_path / ".git").exists():
        raise EgitError(f"Git repository not found at '{repo_path}'.")

    try:
        subprocess.run(
            ["git", "-C", str(repo_path), "fetch", "--tags", "--prune", "origin"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        raise EgitError(f"git fetch failed in '{repo_path}':\n{e.stderr.strip()}") from e

    if not merge:
        return

    merge_res = subprocess.run(
        ["git", "-C", str(repo_path), "merge", "--ff-only"],
        capture_output=True,
        text=True,
    )
    if merge_res.returncode != 0:
        err_detail: str = merge_res.stderr.strip() or merge_res.stdout.strip()
        print(
            f"Warning: Fast-forward merge could not be completed in '{repo_path}'.\n"
            f"{err_detail}\n"
            "Both working and staging mounts are active so you can merge or rebase manually.",
            file=sys.stderr,
        )

def check_remote_status(paths: ProjectPaths) -> None:
    """Helper to check remote lock and rsync drift (Requires Working to be mounted)."""
    if not os.path.ismount(paths["working_plain"]):
        print("  └─ Remote: Cannot check remote. Working directory is unmounted (config inaccessible).\n")
        return

    try:
        local_config: LocalConfig = load_local_config(paths["local_config"])
    except EgitError:
        print("  └─ Remote: Error reading local config.\n")
        return

    remote_host: str = local_config["remote_host"]
    remote_path: str = local_config["remote_path"]
    lock_info_path: str = f"{remote_path}/lock/info.txt"
    staging_remote: str = f"{remote_path}/data/"

    # --- Check SSH Lock ---
    print("  └─ Checking server lock... ", end="", flush=True)
    lock_cmd: list[str] = [
        "ssh", "-q", "-oBatchMode=yes", remote_host,
        f"cat {shlex.quote(lock_info_path)} 2>/dev/null || true"
    ]
    try:
        result = subprocess.run(lock_cmd, capture_output=True, text=True, timeout=10)
        raw_info: str = result.stdout.strip()
        if result.returncode == 0:
            if raw_info:
                try:
                    info: dict[str, Any] = json.loads(raw_info)
                    ltype = info.get("lock_type", "unknown")
                    host = info.get("hostname", "unknown")
                    ts = info.get("timestamp", "unknown")
                    print(f"LOCKED ({ltype} by {host} at {ts})")
                except json.JSONDecodeError:
                    print(f"LOCKED -> {raw_info}")
            else:
                print("UNLOCKED")
        else:
            print("ERROR (SSH connection failed)")
    except subprocess.TimeoutExpired:
        print("TIMEOUT")
    except Exception as e:
        print(f"ERROR ({e})")

    # --- Check Ciphertext Drift ---
    print("  └─ Checking upstream drift... ", end="", flush=True)
    # Using -acni --no-perms -s: archive + checksum (ignoring local a-w vs remote u+w), dry-run, itemize-changes
    rsync_cmd: list[str] = [
        "rsync", "-acni", "--no-perms", "-s", "--delete",
        f"{remote_host}:{staging_remote}",
        str(paths["staging_cipher"]) + "/"
    ]
    try:
        rsync_result = subprocess.run(rsync_cmd, capture_output=True, text=True, timeout=15)
        if rsync_result.returncode == 0:
            # Filter out empty lines and directory-only timestamp noise (.d..t......)
            changes: list[str] = [
                line for line in rsync_result.stdout.splitlines()
                if line.strip() and not line.startswith(".d..t")
            ]
            if changes:
                print(f"DRIFT DETECTED ({len(changes)} items differ)")
            else:
                print("IN SYNC")
        else:
            print("ERROR (rsync connection failed)")
    except subprocess.TimeoutExpired:
        print("TIMEOUT")
    except Exception as e:
        print(f"ERROR ({e})")

    print()  # Add a blank line for readability between projects

# ==========================================
# 5. CLI Entrypoint
# ==========================================
def main() -> None:
    common_parser = argparse.ArgumentParser(add_help=False)
    common_parser.add_argument(
        "-f", "--force", action="store_true", default=argparse.SUPPRESS,
        help="Force operation, overriding standard local safety checks",
    )
    common_parser.add_argument(
        "-ff", "--dangerous-force", dest="dangerous_force", action="store_true", default=argparse.SUPPRESS,
        help="Force operation, overriding active lock or transaction checks",
    )
    common_parser.add_argument(
        "-t", "--timeout", type=float, default=argparse.SUPPRESS,
        help="Interactive shell idle timeout in minutes (default: 20, 0 for no timeout)",
    )

    project_parser = argparse.ArgumentParser(add_help=False, parents=[common_parser])
    project_parser.add_argument(
        "-p", "--project", type=str, default=argparse.SUPPRESS,
        help="Specify project name (overrides current directory / default)",
    )

    parser = argparse.ArgumentParser(
        description="egit - Encrypted Git Vault Manager",
        parents=[common_parser],
    )

    subparsers = parser.add_subparsers(dest="command", required=True, title="Commands")

    cmd_create = subparsers.add_parser("create", parents=[common_parser], help="Create a new encrypted project")
    cmd_create.add_argument("project", type=str, help="Project name")
    cmd_create.add_argument("remote_host", nargs="?", default=None, help="SSH remote host (e.g. user@server.example.com)")
    cmd_create.add_argument("remote_path", nargs="?", default=None, help="Remote directory path (e.g. /var/git/project)")

    cmd_bootstrap = subparsers.add_parser("bootstrap", parents=[common_parser], help="Setup existing project on a new machine")
    cmd_bootstrap.add_argument("project", type=str, help="Project name")
    cmd_bootstrap.add_argument("remote_host", nargs="?", default=None, help="SSH remote host (e.g. user@server.example.com)")
    cmd_bootstrap.add_argument("remote_path", nargs="?", default=None, help="Remote directory path (e.g. /var/git/project)")

    cmd_open = subparsers.add_parser("open", parents=[common_parser], help="Mount vaults and pull changes")
    cmd_open.add_argument("project", nargs="?", default=argparse.SUPPRESS, help="Project name (defaults to default project)")
    cmd_open.add_argument(
        "-l", "--local", action="store_true", default=False,
        help="Open working repository locally without syncing with the remote server",
    )

    subparsers.add_parser("fetch", parents=[project_parser], help="Mount vaults and fetch changes without merging")
    subparsers.add_parser("close", parents=[project_parser], help="Safely unmount vaults")

    subparsers.add_parser("push", parents=[project_parser], help="Safe macro: push local changes to remote")
    subparsers.add_parser("dirty", parents=[project_parser], help="Lock remote, sync down, mount Staging R/W")
    subparsers.add_parser("write", parents=[project_parser], help="Unmount Staging R/W, sync up, unlock")

    cmd_status = subparsers.add_parser("status", parents=[project_parser], help="Check local mount and transaction states")
    cmd_status.add_argument("--remote", action="store_true", default=False, help="Check remote lock and drift")

    args: EgitArgs = parser.parse_args(namespace=EgitArgs())
    if args.dangerous_force:
        args.force = True

    try:
        config: GlobalConfig = load_global_config()

        # Route to the appropriate handler
        if args.command == "status":
            handle_status(args, config)
        elif args.command == "create":
            handle_create(args, config)
        elif args.command == "bootstrap":
            handle_bootstrap(args, config)
        else:
            guess_cwd: bool = args.command in {"fetch", "push", "dirty", "write"}
            project_name, paths = resolve_single_project(args, config, guess_from_cwd=guess_cwd)
            if args.command == "open":
                handle_open(args, project_name, paths, config)
            elif args.command == "fetch":
                handle_fetch(args, project_name, paths, config)
            elif args.command == "close":
                handle_close(args, project_name, paths)
            elif args.command == "push":
                handle_push(args, project_name, paths)
            elif args.command == "dirty":
                handle_dirty(args, project_name, paths)
            elif args.command == "write":
                handle_write(args, project_name, paths)
    except (EgitError, LockSyncError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[Cancelled] Operation interrupted by user.", file=sys.stderr)
        sys.exit(1)
    finally:
        cleanup_all_empty_mount_dirs()

if __name__ == "__main__":
    main()

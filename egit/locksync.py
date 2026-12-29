#!/usr/bin/env python3

import argparse
import json
import socket
import subprocess
import sys
import shlex
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, Self
from dataclasses import dataclass
from functools import cached_property

CONFIG_FILE_NAME = 'locksync.json'

class LockType(StrEnum):
    RO = "read-only"
    RW = "read-write"


class Direction(StrEnum):
    UP = "up"
    DOWN = "down"


class LocalState(StrEnum):
    SYNCING = "SYNCING"
    EDITING = "EDITING"
    NONE = "NONE"


class LockSyncError(Exception):
    """Custom exception for all locksync predictable failures."""
    pass


def guess_local_folder() -> Path:
    """Tries to auto-determine the local_folder based on locksync.json location."""
    cwd = Path.cwd()
    parents = [cwd]
    parents.extend(cwd.parents)
    for p in parents:
        if (p / CONFIG_FILE_NAME).exists():
            return p
    raise LockSyncError("could not find any locksync path in the parents of current directory.")


class LocalFolderManager:
    def __init__(self, local_path: Path) -> None:
        self.local_path = local_path
        self.data_path = local_path / "data"

    def initialize(self, force: bool) -> None:
        try:
            self.local_path.mkdir(parents=True, exist_ok=force)
            self.data_path.mkdir(exist_ok=force)
        except FileExistsError as e:
            raise LockSyncError(f"Path already exists: {e.filename}. Use --force to override.")

    def get_current_state(self) -> LocalState:
        if (self.local_path / LocalState.EDITING).exists():
            return LocalState.EDITING
        if (self.local_path / LocalState.SYNCING).exists():
            return LocalState.SYNCING
        return LocalState.NONE

    def read_state_file(self, state: LocalState) -> dict[str, Any]:
        path = self.local_path / state
        if not path.exists():
            raise LockSyncError(f"State file {state} not found.")
        with path.open("r") as f:
            data = json.load(f)
            if not isinstance(data, dict):
                raise LockSyncError(f"State file {state} contains invalid format.")
            return data

    def write_state_file(self, state: LocalState, info: dict[str, Any]) -> Path:
        self.clear_state_files()
        dest = self.local_path / state
        with dest.open("w") as f:
            json.dump(info, f, indent=4)
        return dest

    def clear_state_files(self) -> None:
        (self.local_path / LocalState.EDITING).unlink(missing_ok=True)
        (self.local_path / LocalState.SYNCING).unlink(missing_ok=True)

    def set_permissions(self, writable: bool) -> None:
        if not self.data_path.exists():
            raise LockSyncError(f"Local data path {self.data_path} does not exist.")

        mode = "u+w" if writable else "a-w"
        try:
            subprocess.run(["chmod", "-R", mode, str(self.data_path)], check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise LockSyncError(f"Failed to change permissions: {e.stderr}")


class RemoteClient:
    def __init__(self, remote_server: str, remote_dir: str, local_data_path: Path) -> None:
        self.remote_server = remote_server
        self.remote_dir = remote_dir
        self.local_data_path = local_data_path
        self.remote_data_path = f"{remote_dir}/data"
        self.remote_lock_path = f"{remote_dir}/lock"
        self.remote_info_path = f"{self.remote_lock_path}/info.txt"

    def run_ssh(self, cmd: str) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(["ssh", '-q', self.remote_server, cmd], check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise LockSyncError(f"SSH command failed.\nCommand: {cmd}\nStdout: {e.stdout}\nStderr: {e.stderr}")

    def run_ssh_nocheck(self, cmd: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["ssh", '-q', self.remote_server, cmd], capture_output=True, text=True)

    def run_rsync(self, direction: Direction) -> None:
        # Trailing slashes are critical in rsync to sync directory contents rather than the directory itself.
        local = f"{self.local_data_path}/"
        remote = f"{self.remote_server}:{self.remote_data_path}/"

        cmd = ["rsync", "-ac", "-s", "--delete"]
        if direction == Direction.UP:
            cmd.extend([local, remote])
        else:
            cmd.extend([remote, local])

        print(f"Running rsync ({direction})...")
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as e:
            raise LockSyncError(f"Rsync failed.\nStdout: {e.stdout}\nStderr: {e.stderr}")

    def remote_dir_exists(self) -> bool:
        res = self.run_ssh_nocheck(f"[ -d {shlex.quote(self.remote_dir)} ]")
        return res.returncode == 0

    def initialize_remote(self, force: bool) -> None:
        q_dir = shlex.quote(self.remote_dir)
        q_data = shlex.quote(self.remote_data_path)
        if force:
            self.run_ssh(f"mkdir -p {q_dir} {q_data}")
        else:
            res = self.run_ssh_nocheck(f"if [ -d {q_dir} ]; then exit 2; fi; mkdir {q_dir} {q_data}")
            if res.returncode == 2:
                raise LockSyncError(f"Remote directory {self.remote_dir} already exists. Use --force to override.")
            if res.returncode != 0:
                raise LockSyncError(
                    f"SSH command failed.\nCommand: mkdir {q_dir} {q_data}\nStdout: {res.stdout}\nStderr: {res.stderr}"
                )

@dataclass
class LockContext:
    manager: 'LockManager'
    lock_type: LockType

    def __enter__(self) -> None:
        pass

    def __exit__(self, *args: Any) -> None:
        self.manager.release(self.lock_type)

class LockManager:
    def __init__(self, local_mgr: LocalFolderManager, remote_client: RemoteClient) -> None:
        self.local_mgr = local_mgr
        self.remote = remote_client

    def acquire(self, lock_type: LockType, force: bool = False) -> LockContext:
        current_state = self.local_mgr.get_current_state()
        if current_state != LocalState.NONE and not force:
            raise LockSyncError(f"Local state indicates lock exists ({current_state}). Use --force to override.")

        q_dir = shlex.quote(self.remote.remote_dir)
        q_lock = shlex.quote(self.remote.remote_lock_path)
        q_info = shlex.quote(self.remote.remote_info_path)
        rm_cmd = f"rm -rf {q_lock}; " if force else ""

        template = (
            json.dumps(
                {
                    "lock_type": str(lock_type),
                    "hostname": socket.gethostname(),
                    "ip": "__IP__",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
                indent=4,
            )
            .replace("%", "%%")
            .replace('"__IP__"', '"%s"')
        )
        q_template = shlex.quote(template + "\n")

        # Single atomic SSH call: check remote_dir, mkdir lock, detect client IP, write info.txt, and echo JSON
        cmd = (
            f"if [ ! -d {q_dir} ]; then exit 2; fi; "
            f"{rm_cmd}"
            f"if mkdir {q_lock} 2>/dev/null; then "
            f'ip="${{SSH_CLIENT%% *}}"; [ -n "$ip" ] || ip="unknown"; '
            f'printf {q_template} "$ip" | tee {q_info}; '
            f"else "
            f"cat {q_info} 2>/dev/null || true; exit 1; "
            f"fi"
        )

        res = self.remote.run_ssh_nocheck(cmd)
        if res.returncode == 2:
            raise LockSyncError(f"Remote directory {self.remote.remote_dir} does not exist.")
        if res.returncode != 0:
            msg = "Remote lock already held!"
            remote_info_str = res.stdout.strip()
            if remote_info_str:
                msg += f"\n\n--- Remote Lock Info ---\n{remote_info_str}\n------------------------"
            else:
                msg += "\nCould not read remote info.txt (might be transitioning)."
            raise LockSyncError(msg)

        try:
            info = json.loads(res.stdout)
            target_state = LocalState.EDITING if lock_type == LockType.RW else LocalState.SYNCING
            self.local_mgr.write_state_file(target_state, info)
        except Exception as e:
            self.local_mgr.clear_state_files()
            self.remote.run_ssh_nocheck(f"rm -rf {q_lock}")
            raise LockSyncError(f"Failed to record lock state: {e}") from e

        return LockContext(self, lock_type)

    def _check_local_lock_state(self, lock_type: LockType) -> dict[str, Any]:
        current_state = self.local_mgr.get_current_state()

        if lock_type == LockType.RW and current_state == LocalState.EDITING:
            pass
        elif lock_type == LockType.RO and current_state == LocalState.SYNCING:
            pass
        else:
            raise LockSyncError(f"Local state is {current_state}, unexpected for lock type {lock_type}.")

        return self.local_mgr.read_state_file(current_state)

    def _validate_remote_info(self, local_info: dict[str, Any], remote_stdout: str) -> None:
        try:
            remote_info = json.loads(remote_stdout)
        except json.JSONDecodeError:
            raise LockSyncError("Remote info.txt is corrupt or invalid JSON.")

        if local_info != remote_info:
            raise LockSyncError("Remote lock info does not match local info. Lock was likely broken and re-acquired by another user.")

    def verify_lock(self, lock_type: LockType) -> None:
        local_info = self._check_local_lock_state(lock_type)
        info_res = self.remote.run_ssh_nocheck(f"cat {shlex.quote(self.remote.remote_info_path)}")

        if info_res.returncode != 0:
            raise LockSyncError("Could not read remote lock info. The remote lock may have been broken by another user.")

        self._validate_remote_info(local_info, info_res.stdout)

    def release(self, lock_type: LockType) -> None:
        try:
            try:
                local_info = self._check_local_lock_state(lock_type)
                q_lock = shlex.quote(self.remote.remote_lock_path)
                q_info = shlex.quote(self.remote.remote_info_path)
                q_expected = shlex.quote(json.dumps(local_info, indent=4))

                # Single atomic SSH call: verify remote info.txt matches local state, then remove lock
                cmd = (
                    f"content=$(cat {q_info} 2>/dev/null) || exit 1; "
                    f'if [ "$content" = {q_expected} ]; then '
                    f"rm -rf {q_lock}; "
                    f"else "
                    f'printf "%s\\n" "$content"; exit 2; '
                    f"fi"
                )
                res = self.remote.run_ssh_nocheck(cmd)
                if res.returncode == 1:
                    raise LockSyncError("Could not read remote lock info. The remote lock may have been broken by another user.")
                if res.returncode == 2:
                    self._validate_remote_info(local_info, res.stdout)
                    raise LockSyncError("Remote lock info does not match local info. Lock was likely broken and re-acquired by another user.")
                if res.returncode != 0:
                    raise LockSyncError(f"SSH command failed.\nCommand: {cmd}\nStdout: {res.stdout}\nStderr: {res.stderr}")
            except LockSyncError as e:
                print(f"\n[Warning] {e} Leaving remote lock intact.", file=sys.stderr)

            # Always enforce local read-only state and clear local lock files,
            # even if the remote lock was lost, to ensure local integrity.
            self.local_mgr.set_permissions(writable=False)
        finally:
            self.local_mgr.clear_state_files()


# --- Orchestrator class ---

@dataclass
class LockSync:
    local_dir: Path
    remote_server: str
    remote_dir: str
    force: bool = False

    @cached_property
    def local_mgr(self) -> LocalFolderManager:
        return LocalFolderManager(self.local_dir)

    @cached_property
    def remote(self) -> RemoteClient:
        return RemoteClient(self.remote_server, self.remote_dir, self.local_mgr.data_path)

    @cached_property
    def lock_mgr(self) -> LockManager:
        return LockManager(self.local_mgr, self.remote)

    @classmethod
    def from_config_json(cls, config_data: dict[str, Any], parent_loc: Path|None = None) -> Self:
        try:
            local_dir = config_data.get('local_dir', '')
            remote_server = config_data['remote_server']
            remote_dir = config_data['remote_dir']
        except KeyError as kerr:
            raise LockSyncError(f"config data missing key '{kerr.args[0]}'") from None
        ldir = Path(local_dir).expanduser()
        if not ldir.is_absolute():
            if parent_loc is None:
                raise LockSyncError("local_dir in config is relative path but parent_loc is not given")
            ldir = parent_loc / ldir
        return cls(local_dir = ldir,
                   remote_server = remote_server,
                   remote_dir = remote_dir,
                   )

    @classmethod
    def from_config_file(cls, config_loc: Path) -> Self:
        with config_loc.open('r') as f:
            dic = json.load(f)
        parent_loc = config_loc.absolute().parent
        return cls.from_config_json(dic, parent_loc)

    def save_config_file(self, config_loc: Path|None = None) -> None:
        if config_loc is None:
            config_loc = self.local_dir / CONFIG_FILE_NAME
        if not self.force and config_loc.exists():
            raise LockSyncError(f"Config already exists at {config_loc}. Use --force to overwrite.")
        with config_loc.open('w') as f:
            json.dump(
                {"remote_server": self.remote_server, "remote_dir": self.remote_dir},
                f,
                indent=4,
            )

    def create(self) -> None:
        self.local_mgr.initialize(self.force)
        self.remote.initialize_remote(self.force)
        self.local_mgr.set_permissions(writable=False)
        print("Successfully created remote sync folder and local configuration.")

    def add(self) -> None:
        self.local_mgr.initialize(self.force)
        self.local_mgr.set_permissions(writable=False)

        print("Fetching initial data...")
        self.sync()
        print("Successfully added and downloaded sync folder.")

    def sync(self) -> None:
        with self.lock_mgr.acquire(LockType.RO, self.force):
            self.local_mgr.set_permissions(writable=True)
            self.remote.run_rsync(Direction.DOWN)
        print("Successfully downloaded latest data.")

    def edit(self) -> None:
        self.lock_mgr.acquire(LockType.RW, self.force)
        self.local_mgr.set_permissions(writable=True)

        try:
            self.remote.run_rsync(Direction.DOWN)
        except BaseException:
            # If rsync fails during lock acquisition, release lock and restore read-only state
            self.lock_mgr.release(LockType.RW)
            raise

        print("Successfully locked for editing. You may now modify files in data/.")

    def save(self) -> None:
        self.lock_mgr.verify_lock(LockType.RW)
        self.remote.run_rsync(Direction.UP)

        # We only release if rsync succeeds. If it fails, they still own the lock and can retry.
        self.lock_mgr.release(LockType.RW)
        print("Successfully uploaded changes and released lock.")



# --- CLI Commands ---


def main() -> None:
    parser = argparse.ArgumentParser(description="Strict lock-based folder synchronization utility.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # Base parser for common arguments
    parent_parser = argparse.ArgumentParser(add_help=False)
    parent_parser.add_argument("local_folder", type=Path, nargs='?', default=None, help="Path to local synchronization folder")
    parent_parser.add_argument("remote_server", nargs='?', default=None, help="SSH remote server (e.g. user@host)")
    parent_parser.add_argument("remote_dir", nargs='?', default=None, help="Path to remote synchronization directory")
    parent_parser.add_argument("-f", "--force", action="store_true", help="Force operation / break locks")
    parent_parser.add_argument("-n", "--no-config", action="store_true", help="Do not read/write config file")

    subparsers.add_parser("create", parents=[parent_parser], help="Create a new sync folder on remote")
    subparsers.add_parser("add", parents=[parent_parser], help="add an existing remote sync folder")
    subparsers.add_parser("sync", parents=[parent_parser], help="Sync remote changes locally without locking")
    subparsers.add_parser("edit", parents=[parent_parser], help="Sync locally and acquire read-write lock")
    subparsers.add_parser("save", parents=[parent_parser], help="Upload local changes to remote and release lock")

    args = parser.parse_args()

    if args.remote_dir is not None:
        # got all command-line args
        orch = LockSync(local_dir = args.local_folder,
                        remote_server = args.remote_server,
                        remote_dir = args.remote_dir)
    elif args.no_config:
        print("ERROR: need all command-line args when running with --no-config", file=sys.stderr)
        sys.exit(1)
    elif args.command in {'create', 'add'}:
        print("ERROR: need all command-line args when creating or adding", file=sys.stderr)
        sys.exit(1)
    else:
        if args.local_folder is None:
            args.local_folder = guess_local_folder()
        cfile = args.local_folder / CONFIG_FILE_NAME
        if cfile.exists():
            orch = LockSync.from_config_file(cfile)
        else:
            print(f"ERROR: no config file found at {cfile}", file=sys.stderr)
            sys.exit(1)

    orch.force = args.force

    try:
        match args.command:
            case 'create':
                orch.create()
                if not args.no_config:
                    orch.save_config_file()
            case 'add':
                orch.add()
                if not args.no_config:
                    orch.save_config_file()
            case 'sync':
                orch.sync()
            case 'edit':
                orch.edit()
            case 'save':
                orch.save()
            case _:
                assert False, "should be unreachable"
    except LockSyncError as e:
        print(f"\n[Error] {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[Cancelled] Operation interrupted by user.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

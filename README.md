# egit & locksync — Encrypted Git Vault Manager

This package provides two layered command-line tools for managing encrypted data and Git repositories across personal machines via an untrusted or semi-trusted SSH server:

1. **`locksync`**: A general-purpose, strict lock-based folder synchronization utility using `ssh` and `rsync`. It enforces a single-writer / safe-reader discipline via atomic remote `mkdir` locks and local read-only (`chmod a-w`) permissions when idle.
2. **`egit`**: An encrypted Git vault manager built on top of `gocryptfs`, `git`, and `locksync`.

The remote SSH server only ever sees `gocryptfs` ciphertext and a `locksync` lock directory; it never holds keys, mounts a filesystem, or runs `git`. Locally, plaintext mounts live in RAM under `$XDG_RUNTIME_DIR` (`/run/user/$UID`), and your project passphrase is cached in the Linux kernel keyring (`keyctl`) during an active session so it never touches the filesystem.

---

## Quick Start

### 1. Prerequisites & Installation

Ensure the required system tools are installed (e.g., on Debian/Ubuntu):

```bash
sudo apt install git gocryptfs fuse3 keyutils rsync openssh-client python3-pip pipx
```

Install `egit` and `locksync` from the repository root:

```bash
pipx install .
# Or with pip:
pip install --user .
```

### 2. Basic `egit` Workflow

```bash
# 1. Create a new encrypted project (sets it as default and mounts it)
egit create notes user@server.example.com /var/git/notes

# 2. Work inside the decrypted Git repository in RAM ($XDG_RUNTIME_DIR)
cd "/run/user/$(id -u)/egit/notes/working/repo"
echo "# My Secret Notes" > README.md
git add README.md
git commit -m "Add README"

# 3. Push committed changes through staging to the remote server
egit push

# 4. Check local mount/git status (add --remote to check server lock & drift)
egit status
egit status --remote

# 5. Unmount vaults, remove empty mountpoint directories, and evict passphrase when done
cd ~
egit close
```

**Resume work later or set up a second machine:**

```bash
# On the same machine: mount vaults, sync from remote, fast-forward, and open a bash shell in working/repo
# (exiting the shell automatically runs 'egit close')
egit open

# On a second machine: clone an existing remote project
egit bootstrap notes user@server.example.com /var/git/notes
```

### 3. Standalone `locksync` Usage

You can also use `locksync` directly to synchronize any folder with strict remote locking:

```bash
# Initialize a new synced folder (or use 'locksync add' on a second machine)
locksync create ~/syncfolder user@server.example.com /var/sync/folder

# Lock remote and make ~/syncfolder/data writable
locksync edit ~/syncfolder
echo "hello" > ~/syncfolder/data/hello.txt

# Upload changes, release the remote lock, and restore read-only permissions
locksync save ~/syncfolder

# Pull latest changes read-only from another machine
locksync sync ~/syncfolder
```

---

## Goals & Design Principles

* **Zero plaintext on the remote server:** The remote host acts strictly as a storage target for `rsync` and atomic directory locks over SSH.
* **In-memory session key caching (`keyctl`):** Both your machine-local **Working** vault and the shared **Staging** bare repository are protected by your project passphrase. When you open a project, `egit` caches the passphrase in the Linux kernel user keyring (`keyctl`) so `staging` can be mounted and unmounted automatically without ever writing passphrases to disk or `tmpfs`, and without requiring any extra keyfile for disaster recovery.
* **Decoupled sync boundary:** `rsync` never runs against an active working tree or a mounted writable FUSE filesystem. All Git pushes go to a local bare **Staging** repo first, which is unmounted to flush FUSE writes before `locksync` syncs its ciphertext to the server.
* **Enforced read-only idle state:** Whenever a `locksync` folder is not actively syncing or locked for editing, write permissions (`chmod -R a-w`) are stripped from its `data/` directory on disk.
* **Flaky-network resilience:** Remote locking uses atomic `mkdir` operations over SSH with persistent JSON metadata (`lock/info.txt` matching local `SYNCING` or `EDITING` state files) rather than ephemeral connection-bound locks, preventing silent corruption if a connection drops mid-sync.
* **Transparent, standard-tool recovery:** Every state transition uses plain JSON files, filesystem permissions, `gocryptfs`, `keyctl`, `git`, `ssh`, and `rsync`. If anything breaks, you can inspect and recover the entire system using standard Linux CLI tools (see [Manual Recovery & Emergency Playbook](#part-3-manual-recovery--emergency-playbook)).

---

## Architecture & Directory Layout

For an `egit` project named `passwords`, files are organized across three tiers: XDG configuration/data on local disk, volatile mountpoints in `$XDG_RUNTIME_DIR`, and the remote SSH directory.

### 1. Local Disk (Unencrypted Config & Encrypted Backends)

```text
~/.config/egit/
└── config.json                        # Global unencrypted project registry

~/.local/share/egit/vaults/passwords/  # Default ciphertext_dir ($XDG_DATA_HOME)
├── working/                           # gocryptfs ciphertext (unlocked by user passphrase)
│   ├── gocryptfs.conf
│   ├── gocryptfs.diriv
│   └── ...
└── staging/                           # locksync folder managing staging ciphertext
    ├── EDITING (or SYNCING)           # Present ONLY while a locksync lock is held
    └── data/                          # gocryptfs ciphertext (unlocked via keyctl session key)
        ├── gocryptfs.conf             # Kept chmod a-w when no lock is active
        ├── gocryptfs.diriv
        └── ...
```

**Global configuration (`~/.config/egit/config.json`):**
```json
{
  "default": "passwords",
  "timeout": 20,
  "projects": {
    "passwords": {
      "ciphertext_dir": "/home/alice/.local/share/egit/vaults/passwords"
    }
  }
}
```
*(Optional `"timeout"` specifies the interactive shell idle timeout in minutes, defaulting to `20`; `0` disables the timeout. It can be set globally or per project, or overridden on the CLI with `-t` / `--timeout`.)*

### 2. Local Runtime Mounts (`tmpfs` Plaintext Views) & Kernel Keyring

During an open session, the project passphrase is held in the Linux user keyring (`@u`) as a `user` key named `egit:<project>` (e.g., `egit:passwords`) and piped to `gocryptfs` via `keyctl`.

```text
/run/user/$UID/egit/passwords/         # Base runtime mount directory ($XDG_RUNTIME_DIR)
├── working/                           # working/ ciphertext mounted R/W during an open session
│   ├── egit.json                      # Encrypted per-repo remote settings
│   └── repo/                          # Checked-out Git working tree
│       ├── .git/                      # 'origin' points to /run/user/$UID/egit/passwords/staging
│       └── ...                        # Your tracked files
└── staging/                           # staging/data/ ciphertext mounted RO (or R/W during push/dirty)
    ├── HEAD                           # Bare Git repository
    ├── config
    ├── objects/
    └── refs/
```

**Local repository configuration (`working/egit.json`):**
```json
{
  "remote_host": "user@server.example.com",
  "remote_path": "/var/git/passwords"
}
```

Keeping `repo/` as a subdirectory inside `working/` ensures `egit.json` sits outside the Git working tree and cannot be accidentally committed. Because `egit` stores `remote_host` and `remote_path` inside encrypted `working/egit.json`, it drives `locksync` without writing an unencrypted `locksync.json` inside `staging/`.

### 3. Remote Server (SSH Target)

```text
/var/git/passwords/                    # remote_path (remote_dir in locksync)
├── data/                              # Exact rsync mirror of local staging/data/ ciphertext
│   ├── gocryptfs.conf
│   ├── gocryptfs.diriv
│   └── ...
└── lock/                              # Present ONLY during active locksync operations
    └── info.txt                       # JSON copy of the lock holder's SYNCING or EDITING file
```

**Lock metadata format (`staging/SYNCING`, `staging/EDITING`, and remote `lock/info.txt`):**
```json
{
    "lock_type": "read-write",
    "hostname": "thinkpad",
    "ip": "192.0.2.10",
    "timestamp": "2026-12-28T15:04:05.123456+00:00"
}
```

---

## Part 1: `locksync` — Lock-Based Folder Synchronization

`locksync` can be used standalone on any directory or as the underlying synchronization engine for `egit`'s `staging/` directory.

### Standalone Directory Layout

When used directly from the CLI without `--no-config`, a `locksync` folder `<local_folder>` contains:

```text
<local_folder>/
├── locksync.json                      # Saved remote_server and remote_dir
├── EDITING (or SYNCING)               # Present only while holding a remote lock
└── data/                              # Actual synchronized files (chmod a-w when idle)
```

**`locksync.json` format:**
```json
{
    "remote_server": "user@server.example.com",
    "remote_dir": "/path/on/remote"
}
```

### `locksync` State Machine

| Local State | State File | `data/` Permissions | Remote `lock/info.txt` `lock_type` | Meaning |
| :--- | :--- | :--- | :--- | :--- |
| `NONE` | *(none)* | Read-Only (`a-w`) | *(no `lock/` dir)* | Idle; safe at rest. |
| `SYNCING` | `SYNCING` | Writable (`u+w`) | `"read-only"` | Transient state while downloading via `rsync`. |
| `EDITING` | `EDITING` | Writable (`u+w`) | `"read-write"` | Locked for local modifications until `save`. |

### `locksync` Command Reference

```text
locksync <command> [local_folder] [remote_server] [remote_dir] [-f/--force] [-n/--no-config]
```

If `local_folder` is omitted on `sync`, `edit`, or `save`, `locksync` searches the current working directory and its parents for `locksync.json`.

* **`locksync create <local_folder> <remote_server> <remote_dir>`**
  1. Creates `<local_folder>/data` locally and `<remote_dir>/data` on the remote server via SSH.
  2. Strips write permissions (`chmod -R a-w <local_folder>/data`).
  3. Writes `<local_folder>/locksync.json` (unless `-n / --no-config` is passed).
* **`locksync add <local_folder> <remote_server> <remote_dir>`**
  1. Creates `<local_folder>/data` locally and verifies `<remote_dir>` exists on the server.
  2. Acquires a `"read-only"` lock (creates remote `<remote_dir>/lock`, writes local `SYNCING`, uploads to `<remote_dir>/lock/info.txt`).
  3. Sets `chmod -R u+w <local_folder>/data` and runs `rsync -ac -s --delete <remote_server>:<remote_dir>/data/ <local_folder>/data/`.
  4. Verifies and releases the remote lock (`rm -rf <remote_dir>/lock`), removes `SYNCING`, sets `chmod -R a-w <local_folder>/data`, and saves `locksync.json` (unless `-n`).
* **`locksync sync [local_folder]`**
  1. Acquires a `"read-only"` lock (`SYNCING`).
  2. Sets `chmod -R u+w data/`, `rsync`s `<remote_dir>/data/` down to local `data/`, and releases the lock (restoring `chmod -R a-w data/` and deleting `SYNCING`).
* **`locksync edit [local_folder]`**
  1. Acquires a `"read-write"` lock (`EDITING`), sets `chmod -R u+w data/`, and `rsync`s `<remote_dir>/data/` down to local `data/` so you start with the latest upstream files (releasing the lock if the download fails).
  2. Leaves `data/` writable (`u+w`) and the remote lock held so you can modify files in `data/`.
* **`locksync save [local_folder]`**
  1. Verifies local `EDITING` matches remote `<remote_dir>/lock/info.txt` (halting if another machine broke your lock).
  2. Runs `rsync -ac -s --delete <local_folder>/data/ <remote_server>:<remote_dir>/data/`.
  3. If `rsync` succeeds, removes remote `<remote_dir>/lock`, sets `chmod -R a-w <local_folder>/data`, and removes local `EDITING`.

---

## Part 2: `egit` — Encrypted Git Vault Manager

All `egit` commands accept `-f / --force` to override standard local safety checks, `-ff / --dangerous-force` to override active lock or transaction checks, and `-t / --timeout <minutes>` to set the interactive Bash shell idle timeout in minutes (default `20`, or `0` for no timeout). `create` and `bootstrap` take `<project>` as a required first positional argument, `open` accepts `[project]` as an optional positional argument, and the remaining commands accept `-p / --project <name>`. When `-p` is omitted, `fetch`, `push`, `dirty`, and `write` first try to infer the project from the current working directory (e.g., when run inside a project's `working` directory) before falling back to `"default"` in `~/.config/egit/config.json`.

### `egit status [--remote]`
Inspects local mount, lock, and Git states without touching the network by default.
* **Without `--remote`:** Displays a table of all configured projects (or the single project specified with `-p`) showing:
  * `WORKING`: `Unmounted`, `Mounted (R/W)`, or `Mounted (RO)`
  * `STAGING`: `Unmounted`, `Mounted (RO)`, or `Mounted (R/W)`
  * `LOCK`: `NONE`, `SYNCING`, or `EDITING` (read directly from `staging/` on disk, so it is always visible even when `working` is unmounted)
  * `GIT`: When `working` is mounted, inspects `working/repo` and reports `Clean`, `Uncommitted`, `Unpushed`, `Behind`, or `Diverged` (`-` when `working` is unmounted)
* **With `--remote`:** Connects via SSH (requires `working` to be mounted so `egit.json` is readable) to inspect `<remote_path>/lock/info.txt` and runs `rsync -acni --no-perms -s --delete` between `<remote_host>:<remote_path>/data/` and local `staging/data/` to detect ciphertext drift.

### `egit create <project> [remote_host] [remote_path]`
Initializes a brand-new encrypted project from scratch and leaves it open.
1. Prompts for `remote_host` and `remote_path` (if not supplied on the command line) and your project passphrase (asking twice to confirm they match), caches the passphrase in the kernel keyring (`keyctl padd user "egit:<project>" @u`), and registers the project in `~/.config/egit/config.json`.
2. Initializes `working/` ciphertext with `gocryptfs -init` using the cached passphrase and mounts it R/W at `/run/user/$UID/egit/<project>/working`.
3. Writes `egit.json` inside `working/`, initializes `working/repo/` with `git init`, and creates the initial commit.
4. Uses `LockSync.create()` and `LockSync.edit()` on `staging/` to initialize `<remote_path>/data`, acquire the remote `"read-write"` lock (`staging/EDITING`), and make `staging/data/` writable.
5. Initializes `staging/data/` ciphertext with `gocryptfs -init` using the cached passphrase, mounts it R/W at `/run/user/$UID/egit/<project>/staging`, runs `git init --bare`, adds `origin` in `working/repo/`, and pushes `main` to `staging`.
6. Finishes via the `write` workflow: unmounts `staging` R/W (flushing FUSE caches), runs `LockSync.save()` (uploading `staging/data/` ciphertext to `<remote_path>/data/`, releasing the remote lock, setting `staging/data/` `a-w`, and clearing `staging/EDITING`), and remounts `staging` Read-Only (`-ro`).
7. If run interactively from a terminal, launches a new interactive `bash` shell in `working/repo/` and automatically attempts `egit close` when that shell exits.

### `egit bootstrap <project> [remote_host] [remote_path]`
Sets up an existing remote project on a second machine.
1. Prompts for `remote_host` and `remote_path` (if not supplied on the command line) and the project's passphrase, caching it in the kernel keyring (`keyctl padd user "egit:<project>" @u`).
2. Registers the project in `~/.config/egit/config.json`.
3. Runs `LockSync.add()` on `staging/` to acquire a temporary `"read-only"` lock, `rsync` `<remote_path>/data/` down into `staging/data/`, release the remote lock, and set `staging/data/` `a-w`.
4. Mounts `staging/data/` Read-Only (`-ro`) at `/run/user/$UID/egit/<project>/staging` using the cached passphrase (verifying the passphrase before initializing `working/`).
5. Initializes a machine-local `working/` `gocryptfs` vault using the cached passphrase, mounts it R/W, writes `egit.json`, and clones `staging` into `working/repo/`.
6. If run interactively from a terminal, launches a new interactive `bash` shell in `working/repo/` and automatically attempts `egit close` when that shell exits.

### `egit open [-l/--local] [project]` & `egit fetch`
Starts a working session and pulls (`open`) or fetches (`fetch`) upstream updates.
1. Prompts for your project passphrase (if not already present in the kernel keyring), caches it as `egit:<project>` via `keyctl`, and mounts `working/` R/W if not already mounted.
2. If `-l` / `--local` is passed to `egit open`, skips steps 3–6 below (does not contact the remote server, mount `staging`, or run `git fetch`/`merge`).
3. Verifies `staging/` has no active `EDITING` or `SYNCING` lock state (halts unless `-ff / --dangerous-force` is passed).
4. Unmounts `staging` if currently mounted, runs `LockSync.sync()` to pull the latest `<remote_path>/data/` ciphertext down into `staging/data/` under a `"read-only"` lock, and immediately releases the remote lock.
5. Mounts `staging/data/` Read-Only (`-ro`) at `/run/user/$UID/egit/<project>/staging` using the cached passphrase from `keyctl` (keeping `origin` accessible for read-only Git queries while preventing accidental direct pushes).
6. Runs `git fetch --tags --prune origin` inside `working/repo/`. For `egit open`, also runs `git merge --ff-only` (if histories have diverged, warns you and leaves both mounts active so you can merge or rebase inside `working/repo/`). For `egit fetch`, stops after fetching without modifying your working tree or current branch.
7. For `egit open`, if run interactively from a terminal, launches a new interactive `bash` shell in `working/repo/` and automatically attempts `egit close` when that shell exits.

### `egit push`
Publishes committed local work to the remote server. Composed of `dirty` + `git push` + `write`:
1. Verifies `working` is mounted and `working/repo` has commits ready to push.
2. **Prep (`egit dirty`):** Unmounts `staging` (if mounted RO), runs `LockSync.edit()` (acquiring the remote `"read-write"` lock, syncing any upstream `<remote_path>/data/` changes down into `staging/data/`, setting `staging/EDITING`, and making `staging/data/` `u+w`), and mounts `staging/data/` R/W at `/run/user/$UID/egit/<project>/staging`.
3. **Git Push:** Runs `git push` from `working/repo` to `staging`.
   * *If `git push` fails (e.g., non-fast-forward):* Halts immediately without unmounting or unlocking. You can resolve the divergence in `working/repo`, run `git push` manually against the R/W `staging` mount, and finish with `egit write`.
4. **Finalize (`egit write`):** Unmounts `staging` R/W to flush all ciphertext to disk, runs `LockSync.save()` to `rsync` `staging/data/` up to `<remote_path>/data/`, releases the remote lock, sets `staging/data/` `a-w`, clears `staging/EDITING`, and remounts `staging` Read-Only (`-ro`).

### `egit dirty` & `egit write`
Low-level recovery and manual transaction commands.
* **`egit dirty`:** Unmounts `staging` (if RO), runs `LockSync.edit()` on `staging/`, and mounts `staging/data/` R/W so you can perform manual Git operations (force-pushes, branch pruning, history repairs) against `origin`.
* **`egit write`:** Verifies `staging/EDITING` is active, unmounts `staging` R/W, runs `LockSync.save()` to upload `staging/data/` and release the lock, and remounts `staging/data/` RO.

### `egit close`
Ends a session, clears plaintext mounts from RAM, and evicts the cached passphrase.
1. Checks for active work before unmounting:
   * **Uncommitted or unpushed Git changes in `working/repo`:** Refuses to close unless `-f / --force` (or `-ff / --dangerous-force`) is specified.
   * **Active transaction (`staging` in `EDITING` or `SYNCING` state, or mounted R/W):** Refuses to close unless `-ff / --dangerous-force` is specified.
2. Unmounts `/run/user/$UID/egit/<project>/staging` and `/run/user/$UID/egit/<project>/working` via `fusermount -u` and cleans up any empty mountpoint directories under `/run/user/$UID/egit`.
3. Revokes and unlinks `egit:<project>` from the Linux kernel keyring (`keyctl`).

---

## Part 3: Manual Recovery & Emergency Playbook

If `egit` or `locksync` is unavailable, interrupted mid-operation, or in a wedged state, you can inspect and recover everything using standard Linux tools (`gocryptfs`, `fusermount`, `chmod`, `rsync`, `ssh`, `git`).

In the examples below, assume:
* Project name: `passwords`
* Local vault path: `VAULT=~/.local/share/egit/vaults/passwords`
* Runtime mount path: `RUN=/run/user/$(id -u)/egit/passwords`
* Remote SSH target: `REMOTE_HOST=user@server.example.com`, `REMOTE_DIR=/var/git/passwords`

### Scenario 1: Manually Mount and Inspect Vaults Locally

To decrypt and access your local `working` and `staging` repositories without `egit`:

```bash
VAULT=~/.local/share/egit/vaults/passwords
RUN=/run/user/$(id -u)/egit/passwords
mkdir -p "$RUN/working" "$RUN/staging"

# 1. Mount working/ R/W (will prompt for your project passphrase)
gocryptfs "$VAULT/working" "$RUN/working"

# 2. Inspect remote configuration and Git working tree
cat "$RUN/working/egit.json"
git -C "$RUN/working/repo" status

# 3. Mount staging/data/ Read-Only (using your project passphrase)
gocryptfs -ro "$VAULT/staging/data" "$RUN/staging"

# 4. Inspect the bare staging repo
git -C "$RUN/staging" log --oneline --graph --all
```

To cleanly unmount and clear any cached keyring passphrase when finished:
```bash
fusermount -u "$RUN/staging"
fusermount -u "$RUN/working"
keyctl purge user "egit:passwords" 2>/dev/null || true
```

### Scenario 2: Recover from an Interrupted `edit` / `dirty` / `push`

If a connection dropped or a process crashed while `locksync` or `egit` was holding a lock:

1. **Check local and remote lock state:**
   ```bash
   # Check local locksync state files:
   cat "$VAULT/staging/EDITING" "$VAULT/staging/SYNCING" 2>/dev/null

   # Check remote lock file:
   ssh "$REMOTE_HOST" "cat '$REMOTE_DIR/lock/info.txt'"
   ```

2. **If `staging` is mounted R/W and you want to ABORT local staging changes and reset to the remote server's state:**
   ```bash
   # 1. Unmount staging if mounted
   fusermount -u "$RUN/staging" 2>/dev/null || true

   # 2. Make local staging/data writable and pull fresh ciphertext from remote
   chmod -R u+w "$VAULT/staging/data"
   rsync -avz -s --delete "$REMOTE_HOST:$REMOTE_DIR/data/" "$VAULT/staging/data/"

   # 3. Re-lock local permissions and remove local & remote lock files
   chmod -R a-w "$VAULT/staging/data"
   rm -f "$VAULT/staging/EDITING" "$VAULT/staging/SYNCING"
   ssh "$REMOTE_HOST" "rm -rf '$REMOTE_DIR/lock'"
   ```

3. **If you already pushed good commits to `staging` and want to FINISH uploading them to the server manually:**
   ```bash
   # 1. Unmount staging first so gocryptfs flushes all ciphertext!
   fusermount -u "$RUN/staging"

   # 2. Verify you still own the remote lock (compare output with local EDITING)
   cat "$VAULT/staging/EDITING"
   ssh "$REMOTE_HOST" "cat '$REMOTE_DIR/lock/info.txt'"

   # 3. Rsync local staging/data/ ciphertext up to the remote server
   rsync -avz -s --delete "$VAULT/staging/data/" "$REMOTE_HOST:$REMOTE_DIR/data/"

   # 4. Release the remote lock, restore read-only permissions, and clear EDITING
   ssh "$REMOTE_HOST" "rm -rf '$REMOTE_DIR/lock'"
   chmod -R a-w "$VAULT/staging/data"
   rm -f "$VAULT/staging/EDITING" "$VAULT/staging/SYNCING"
   ```

### Scenario 3: Manually Push Local `working/repo` Commits to the Server

If you need to perform a full push cycle manually without `egit` or `locksync`:

```bash
# 1. Ensure staging is unmounted before touching ciphertext
fusermount -u "$RUN/staging" 2>/dev/null || true

# 2. Acquire the remote lock atomically (fails if directory already exists)
ssh "$REMOTE_HOST" "mkdir '$REMOTE_DIR/lock'"

# 3. Sync remote ciphertext down first so staging is up to date
chmod -R u+w "$VAULT/staging/data"
rsync -avz -s --delete "$REMOTE_HOST:$REMOTE_DIR/data/" "$VAULT/staging/data/"

# 4. Mount staging R/W and push from working/repo
gocryptfs "$VAULT/staging/data" "$RUN/staging"
git -C "$RUN/working/repo" push origin main

# 5. Unmount staging to flush FUSE buffers before rsyncing
fusermount -u "$RUN/staging"

# 6. Sync ciphertext up to remote, lock down local permissions, and unlock remote
rsync -avz -s --delete "$VAULT/staging/data/" "$REMOTE_HOST:$REMOTE_DIR/data/"
chmod -R a-w "$VAULT/staging/data"
ssh "$REMOTE_HOST" "rm -rf '$REMOTE_DIR/lock'"
```

### Scenario 4: Disaster Recovery from Only the Remote Server

If your local machine is lost and you only have the remote SSH directory (`$REMOTE_DIR/data/`) and your memorized project passphrase:

```bash
mkdir -p ~/recovery/cipher ~/recovery/plain ~/recovery/repo

# 1. Download the encrypted bare repository from the server
rsync -avz -s "$REMOTE_HOST:$REMOTE_DIR/data/" ~/recovery/cipher/

# 2. Mount the ciphertext Read-Only (prompts for your project passphrase)
gocryptfs -ro ~/recovery/cipher ~/recovery/plain

# 3. Clone the decrypted bare repository into a normal Git working tree
git clone ~/recovery/plain ~/recovery/repo

# 4. Unmount the recovery mount
fusermount -u ~/recovery/plain
```

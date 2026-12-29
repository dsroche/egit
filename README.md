# egit — Encrypted Git Vault Manager

`egit` is a self-hosted, single-script tool for managing encrypted Git repositories synchronized across personal machines via an untrusted or semi-trusted SSH server.

The server only ever sees `gocryptfs` ciphertext and an atomic lock directory; it never holds keys, mounts the filesystem, or runs `git`. Locally, plaintext mounts live under `$XDG_RUNTIME_DIR` (`/run/user/$UID`), and cryptographic keys are nested so a human passphrase unlocks the local working environment, which in turn holds a high-entropy random keyfile for the shared bare repository.

---

## Goals & Design Principles

* **Zero plaintext on the remote server:** The remote host acts strictly as a dumb storage target for `rsync` and atomic directory locks over SSH.
* **Key isolation (nested trust):** Each machine's local **Working** container uses its own `gocryptfs` master key protected by your passphrase. Inside that container lives a random 256-bit passphrase file used to unlock the shared **Staging** bare repository.
* **Decoupled sync boundary:** `rsync` never runs against an active working tree or a mounted writable FUSE filesystem. All Git pushes go to a local bare **Staging** repo first, which is unmounted to flush writes before syncing ciphertext to the server.
* **Flaky-network resilience:** Remote locking uses atomic `mkdir` operations over SSH with persistent metadata (`READ` vs. `DIRTY`) rather than ephemeral connection-bound locks, preventing silent corruption if a connection drops mid-sync.
* **Fail-safe recovery:** Unexpected states (diverged Git history, interrupted pushes, existing remote locks) halt cleanly with a clear explanation rather than guessing. Low-level primitives (`dirty`, `write`) and `--force` overrides let you inspect and finish transactions manually.
* **Zero external Python dependencies:** Written in strictly typed Python (3.12+) using only the standard library, driving standard Linux tools (`gocryptfs`, `fusermount`, `git`, `ssh`, `rsync`).

---

## Architecture & Directory Layout

For a project named `passwords`, files are organized across three tiers: XDG configuration/data on local disk, volatile mountpoints in `$XDG_RUNTIME_DIR`, and the remote SSH directory.

### 1. Local Disk (Unencrypted Config & Encrypted Backends)

```text
~/.config/egit/
└── config.json                        # Global unencrypted project registry

~/.local/share/egit/vaults/passwords/  # Default ciphertext_dir ($XDG_DATA_HOME)
├── working/                           # gocryptfs ciphertext (unlocked by user passphrase)
│   ├── gocryptfs.conf
│   └── ...
└── staging/                           # gocryptfs ciphertext (unlocked by nested keyfile)
    ├── gocryptfs.conf
    └── ...
```

**Global configuration (`~/.config/egit/config.json`):**
```json
{
  "default": "passwords",
  "projects": {
    "passwords": {
      "ciphertext_dir": "/home/alice/.local/share/egit/vaults/passwords"
    }
  }
}
```

### 2. Local Runtime Mounts (`tmpfs` Plaintext Views)

```text
/run/user/$UID/egit/passwords/         # Base runtime mount directory ($XDG_RUNTIME_DIR)
├── working/                           # Mounted R/W during an open session
│   ├── .egit.json                     # Encrypted per-repo remote settings
│   ├── .staging_passphrase            # Random keyfile used to mount staging/
│   ├── DIRTY_STAGING                  # Present ONLY while staging is open for writing
│   └── repo/                          # Actual checked-out Git working tree
│       ├── .git/                      # 'origin' points to ../../staging
│       ├── README.md
│       ├── egit.py                    # Self-hosted copy of the script
│       └── ...                        # Your tracked files
└── staging/                           # Bare Git repository (Mounted RO during normal use)
    ├── HEAD
    ├── objects/
    ├── refs/
    └── ...
```

**Local repository configuration (`working/.egit.json`):**
```json
{
  "remote_host": "user@server.example.com",
  "remote_path": "/var/git/passwords",
  "staging_keyfile": ".staging_passphrase"
}
```

Keeping `repo/` as a subdirectory inside `working/` ensures `.egit.json`, `.staging_passphrase`, and `DIRTY_STAGING` sit outside the Git working tree and cannot be accidentally committed.

### 3. Remote Server (SSH Target)

```text
/var/git/passwords/                    # remote_path on remote_host
├── staging/                           # Exact rsync mirror of local staging/ ciphertext
│   ├── gocryptfs.conf
│   └── ...
└── lock/                              # Present ONLY during active remote reads/writes
    └── info                           # e.g., "state=DIRTY host=thinkpad timestamp=1735430000"
```

---

## Command Reference & Workflows

All commands accept `-p / --project <name>` (falling back to `"default"` in `config.json`) and `-f / --force` to override non-fatal safety stops when you know it is safe to proceed.

### `egit status [--remote]`
Inspects local mount states without touching the network by default.
* **Without `-p`:** Displays a summary table of all configured projects showing whether `working` is mounted, whether `staging` is unmounted / `RO` / `R/W`, and whether `DIRTY_STAGING` is set (when `working` is mounted).
* **With `--remote`:** Connects via SSH (requires `working` to be mounted so `.egit.json` is readable) to check if `lock/` exists on the server and runs `rsync --dry-run` to detect ciphertext drift between the server and local `staging`.

### `egit create -p <project>`
Initializes a brand-new encrypted project from scratch and leaves it open.
1. Prompts for `remote_host` and `remote_path`, verifying over SSH that `remote_path` does not already exist.
2. Registers the project in `~/.config/egit/config.json`.
3. Initializes `working` ciphertext with `gocryptfs -init` (prompting for your master passphrase) and mounts it R/W.
4. Generates `.staging_passphrase` (256-bit random hex) and `.egit.json`, initializes `working/repo/` with Git, adds `README.md` and `egit.py`, and creates the initial commit.
5. Initializes `staging` ciphertext using `.staging_passphrase`, mounts it R/W, and initializes a bare Git repository inside it.
6. Creates `<remote_path>/staging` on the server, acquires the remote lock (`state=DIRTY`), touches `DIRTY_STAGING`, and pushes `main` from `working/repo` to `staging`.
7. Runs the `write` finalizer: unmounts `staging` (flushing FUSE caches), `rsync`s `staging` ciphertext to the server, clears `DIRTY_STAGING`, releases the remote lock, and remounts `staging` Read-Only (`-ro`).

### `egit bootstrap -p <project>`
Sets up an existing remote project on a second machine.
1. Prompts for `remote_host`, `remote_path`, and the project's `.staging_passphrase` (transferred out-of-band from an existing machine).
2. Acquires the remote lock (`state=READ`), `rsync`s remote `staging/` ciphertext down to local `staging/`, and immediately releases the remote lock.
3. Initializes a fresh machine-local `working` `gocryptfs` directory (with your chosen passphrase for this machine), mounts it R/W, and writes `.egit.json` and `.staging_passphrase`.
4. Mounts `staging` Read-Only using `.staging_passphrase` and clones `staging` into `working/repo/`.

### `egit open`
Starts a working session and fetches upstream updates.
1. Mounts `working` R/W if not already mounted (prompting for your passphrase).
2. Verifies `DIRTY_STAGING` is not present (halts unless `-f` is passed).
3. Acquires the remote lock (`state=READ`), `rsync`s remote `staging/` down to local `staging/` (unmounting local `staging` first if it was already mounted RO), and **immediately releases the remote lock**.
4. Mounts `staging` Read-Only using `.staging_passphrase`.
5. Runs `git fetch origin` inside `working/repo/`, followed by `git merge --ff-only`. If histories have diverged, warns you and leaves both mounts active so you can merge or rebase inside `working/repo/`.

### `egit push`
Publishes committed local work to the remote server. Composed of `dirty` + `git push` + `write`:
1. Verifies `working` is mounted and `working/repo` has commits ready to push.
2. **Prep (`egit dirty`):** Unmounts `staging` (if RO), acquires the remote lock (`state=DIRTY`), `rsync`s remote `staging/` down to local `staging/` (catching any upstream pushes made since `open`), sets `DIRTY_STAGING`, and mounts `staging` R/W.
3. **Git Push:** Runs `git push` from `working/repo` to `staging`.
   * *If `git push` fails (e.g., non-fast-forward):* Halts immediately without unmounting or unlocking. You can resolve the divergence in `working/repo`, run `git push` manually against the R/W `staging` remote, and finish with `egit write`.
4. **Finalize (`egit write`):** Unmounts `staging` R/W to flush all ciphertext to disk, `rsync`s local `staging/` ciphertext up to the remote server, deletes `DIRTY_STAGING`, releases the remote lock, and remounts `staging` Read-Only.

### `egit dirty` & `egit write`
Low-level recovery and manual transaction commands.
* **`egit dirty`:** Acquires the remote `DIRTY` lock, syncs remote `staging` ciphertext down, sets `DIRTY_STAGING`, and mounts `staging` R/W so you can perform manual Git operations (force-pushes, branch pruning, history repairs) against `origin`.
* **`egit write`:** Verifies `DIRTY_STAGING` is set (and we hold the remote lock), unmounts `staging` R/W, `rsync`s ciphertext up to the remote, removes `DIRTY_STAGING`, releases the remote lock, and remounts `staging` RO.

### `egit close`
Ends a session and clears plaintext mounts from RAM.
1. Checks for `DIRTY_STAGING` (and optionally uncommitted Git changes). If `DIRTY_STAGING` exists, refuses to unmount and warns that a transaction/remote lock is still active unless `-f / --force` is specified.
2. Unmounts `staging` and `working` via `fusermount -u`.

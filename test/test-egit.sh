#!/usr/bin/env bash

set -euo pipefail
shopt -s nullglob

testdir=$(dirname "$(readlink -f "$0")")

export PATH="$testdir/tbin:$PATH"
export PYTHONPATH="$testdir/..${PYTHONPATH:+:$PYTHONPATH}"

rm -f "$testdir/temp"
tmpdir=$(mktemp -d --tmpdir egit_test_XXXXXXXX)

ln -s "$tmpdir" "$testdir/temp"

thome="$tmpdir/home"
export HOME="$thome"
export XDG_CONFIG_HOME="$thome/.config"
export XDG_DATA_HOME="$thome/.local/share"
export XDG_RUNTIME_DIR="$tmpdir/run"

export GIT_AUTHOR_NAME="Egit Test"
export GIT_AUTHOR_EMAIL="test@example.com"
export GIT_COMMITTER_NAME="Egit Test"
export GIT_COMMITTER_EMAIL="test@example.com"

mkdir -p "$thome" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_RUNTIME_DIR"

cd "$testdir"/..

cleanup() {
  for mnt in "$XDG_RUNTIME_DIR"/egit/*/*; do
    if mountpoint -q "$mnt" 2>/dev/null; then
      fusermount -u "$mnt" 2>/dev/null || true
    fi
  done
  keyctl purge user "egit:plain" >/dev/null 2>&1 || true
  keyctl purge user "egit:copy" >/dev/null 2>&1 || true
  rm -f "$testdir/temp"
  chmod -R u+w "$tmpdir" 2>/dev/null || true
  rm -rf "$tmpdir"
  return 0
}
trap cleanup EXIT

PASS="test-passphrase-123"
plain_repo="$XDG_RUNTIME_DIR/egit/plain/working/repo"
copy_repo="$XDG_RUNTIME_DIR/egit/copy/working/repo"

# 1. Status with no projects configured
status_out=$(python3 -m egit.egit status)
[[ "$status_out" == *"No projects configured yet."* ]]

# 2. Create project 'plain' (and test mismatched passphrases & --force overwrite)
echo "vvvvvvvvvv should give an error (create with mismatched passphrases) vvvvvvvvvvvvvvvv"
if printf '%s\n%s\n' "$PASS" "wrong-confirmation" | python3 -m egit.egit create plain servername remfold; then
  echo "ERROR: create with mismatched passphrases should have failed!"
  exit 1
fi
printf '%s\n%s\n' "$PASS" "$PASS" | python3 -m egit.egit create plain servername remfold
echo "vvvvvvvvvv should give an error (create without --force) vvvvvvvvvvvvvvvv"
if printf '%s\n%s\n' "$PASS" "$PASS" | python3 -m egit.egit create plain servername remfold; then
  echo "ERROR: create without --force should have failed!"
  exit 1
fi
printf '%s\n%s\n' "$PASS" "$PASS" | python3 -m egit.egit create --force plain servername remfold

# Verify status & remote status on newly created project
status_out=$(python3 -m egit.egit status --remote)
[[ "$status_out" == *"plain"* ]]
[[ "$status_out" == *"Mounted (R/W)"* ]]
[[ "$status_out" == *"Mounted (RO)"* ]]
[[ "$status_out" == *"NONE"* ]]
[[ "$status_out" == *"Clean"* ]]
[[ "$status_out" == *"UNLOCKED"* ]]
[[ "$status_out" == *"IN SYNC"* ]]

# 3. Uncommitted & unpushed changes prevent close without -f; push uploads changes
echo "contents" >"$plain_repo/f0"
status_out=$(python3 -m egit.egit status)
[[ "$status_out" == *"Uncommitted"* ]]

echo "vvvvvvvvvv should give an error (close with uncommitted changes) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit close; then
  echo "ERROR: close with uncommitted changes should have failed!"
  exit 1
fi

git -C "$plain_repo" add f0
git -C "$plain_repo" commit -m "Add f0"
status_out=$(python3 -m egit.egit status)
[[ "$status_out" == *"Unpushed"* ]]

echo "vvvvvvvvvv should give an error (close with unpushed commits) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit close; then
  echo "ERROR: close with unpushed commits should have failed!"
  exit 1
fi

python3 -m egit.egit push
status_out=$(python3 -m egit.egit status --remote)
[[ "$status_out" == *"Clean"* ]]
[[ "$status_out" == *"IN SYNC"* ]]

# 4. Close and re-open 'plain' (testing keyring eviction, wrong passphrase rejection, and empty dir cleanup)
python3 -m egit.egit close
status_out=$(python3 -m egit.egit status)
[[ "$status_out" == *"Unmounted"* ]]
if [[ -e "$XDG_RUNTIME_DIR/egit" ]]; then
  echo "ERROR: empty mountpoint directories were not cleaned up on close!"
  exit 1
fi

echo "vvvvvvvvvv should give an error (open with wrong passphrase) vvvvvvvvvvvvvvvv"
if printf '%s\n' "wrong-passphrase" | python3 -m egit.egit open; then
  echo "ERROR: open with wrong passphrase should have failed!"
  exit 1
fi
if [[ -e "$XDG_RUNTIME_DIR/egit" ]]; then
  echo "ERROR: empty mountpoint directories were not cleaned up after failed open!"
  exit 1
fi

printf '%s\n' "$PASS" | python3 -m egit.egit open
[[ -f "$plain_repo/f0" ]]

# 5. Bootstrap second instance 'copy' from remote (testing wrong passphrase rejection & vault cleanup)
echo "vvvvvvvvvv should give an error (bootstrap with wrong passphrase) vvvvvvvvvvvvvvvv"
if printf '%s\n' "wrong-passphrase" | python3 -m egit.egit bootstrap copy servername remfold; then
  echo "ERROR: bootstrap with wrong passphrase should have failed!"
  exit 1
fi
if [[ -e "$XDG_DATA_HOME/egit/vaults/copy" ]]; then
  echo "ERROR: failed bootstrap did not clean up newly created vault directory!"
  exit 1
fi

printf '%s\n' "$PASS" | python3 -m egit.egit bootstrap copy servername remfold
diff -s "$plain_repo/f0" "$copy_repo/f0"

# 6. Dirty / Write workflow and remote lock contention (inferring project 'copy' from cwd)
(cd "$copy_repo" && python3 -m egit.egit dirty)
status_out=$(python3 -m egit.egit status -p copy)
[[ "$status_out" == *"EDITING"* ]]

remote_status_out=$(python3 -m egit.egit status --remote -p plain)
[[ "$remote_status_out" == *"LOCKED (read-write"* ]]

echo "vvvvvvvvvv should give an error (open while remote lock is held) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit open plain </dev/null; then
  echo "ERROR: open should have failed while remote lock is held!"
  exit 1
fi
if [[ -e "$XDG_RUNTIME_DIR/egit/plain/staging" ]]; then
  echo "ERROR: unmounted staging mountpoint directory was not cleaned up after failed open!"
  exit 1
fi

# Close 'plain' and re-open with -l / --local while remote lock is still held by 'copy'
python3 -m egit.egit close -p plain
printf '%s\n' "$PASS" | python3 -m egit.egit open -l plain
[[ -f "$plain_repo/f0" ]]
status_out=$(python3 -m egit.egit status -p plain)
[[ "$status_out" == *"Mounted (R/W)"* ]]
[[ "$status_out" == *"Unmounted"* ]]

echo "vvvvvvvvvv should give an error (close -f during active EDITING transaction) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit close -f -p copy; then
  echo "ERROR: close -f should have failed while staging is in EDITING state!"
  exit 1
fi

mkdir -p "$copy_repo/fold/er"
echo "nested" >"$copy_repo/fold/er/f1"
git -C "$copy_repo" add fold/er/f1
git -C "$copy_repo" commit -m "Add nested folder and f1"
git -C "$copy_repo" push
(cd "$copy_repo/fold/er" && python3 -m egit.egit write)

# 7. Detect upstream drift on 'plain', fetch without merging via 'fetch', then pull via 'open'
drift_out=$(python3 -m egit.egit status --remote -p plain)
[[ "$drift_out" == *"DRIFT DETECTED"* ]]

(cd "$plain_repo" && python3 -m egit.egit fetch)
status_out=$(python3 -m egit.egit status -p plain)
[[ "$status_out" == *"Behind"* ]]
if [[ -e "$plain_repo/fold/er/f1" ]]; then
  echo "ERROR: fetch should not have merged changes into working tree!"
  exit 1
fi

python3 -m egit.egit open plain </dev/null
if [[ ! -d "$plain_repo/fold/er" ]] || [[ ! -f "$plain_repo/fold/er/f1" ]]; then
  echo "ERROR: directory sync test failed!"
  exit 1
fi
diff -s "$plain_repo/fold/er/f1" "$copy_repo/fold/er/f1"

# 8. Non-fast-forward conflict during push and manual resolution via write
echo "updated by copy" >"$copy_repo/f0"
git -C "$copy_repo" add f0
git -C "$copy_repo" commit -m "Update f0 on copy"
(cd "$copy_repo" && python3 -m egit.egit push)

echo "added by plain" >"$plain_repo/f2"
git -C "$plain_repo" add f2
git -C "$plain_repo" commit -m "Add f2 on plain"

echo "vvvvvvvvvv should give an error (non-fast-forward push) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit push -p plain; then
  echo "ERROR: non-fast-forward push should have failed!"
  exit 1
fi

# Staging should remain in EDITING and Mounted (R/W) so we can resolve and write
status_out=$(python3 -m egit.egit status -p plain)
[[ "$status_out" == *"EDITING"* ]]
[[ "$status_out" == *"Mounted (R/W)"* ]]

git -C "$plain_repo" fetch origin
git -C "$plain_repo" rebase origin/main
git -C "$plain_repo" push
python3 -m egit.egit write -p plain

python3 -m egit.egit open copy </dev/null
diff -s "$plain_repo/f0" "$copy_repo/f0"
diff -s "$plain_repo/f2" "$copy_repo/f2"

# 9. Close both projects cleanly and verify mountpoint cleanup
python3 -m egit.egit close -p plain
python3 -m egit.egit close -p copy
if [[ -e "$XDG_RUNTIME_DIR/egit" ]]; then
  echo "ERROR: empty mountpoint directories were not cleaned up after closing all projects!"
  exit 1
fi

# 10. Interactive TTY 'egit open' launches bash in working/repo and auto-closes on idle timeout
cat >"$thome/.bashrc" <<'EOF'
set -o ignoreeof
export IGNOREEOF=10
EOF

python3 - "$PASS" "$plain_repo" <<'EOF'
import fcntl
import os
import pty
import select
import subprocess
import sys
import termios

passphrase = sys.argv[1]
expected_repo = sys.argv[2]

def setup_controlling_tty():
    os.setsid()
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

master_fd, slave_fd = pty.openpty()
proc = subprocess.Popen(
    ["python3", "-m", "egit.egit", "open", "-t", "0.01", "plain"],
    stdin=slave_fd,
    stdout=slave_fd,
    stderr=slave_fd,
    preexec_fn=setup_controlling_tty,
    close_fds=True,
)
os.close(slave_fd)

output = b""
sent_pass = False
sent_cmds = False

while True:
    r, _, _ = select.select([master_fd], [], [], 10.0)
    if not r:
        break
    try:
        chunk = os.read(master_fd, 4096)
    except OSError:
        break
    if not chunk:
        break
    output += chunk
    text = output.decode(errors="replace")
    if not sent_pass and "Passphrase for 'plain':" in text:
        os.write(master_fd, (passphrase + "\n").encode())
        sent_pass = True
    if not sent_cmds and "Launching interactive bash shell" in text:
        os.write(master_fd, b"printf '%s:%s\\n' \"$PWD\" \"$TMOUT\" > \"$HOME/tty_pwd.txt\"\n")
        sent_cmds = True

os.close(master_fd)
rc = proc.wait(timeout=15)
if rc != 0:
    print(output.decode(errors="replace"), file=sys.stderr)
    sys.exit(rc)
EOF

[[ "$(cat "$thome/tty_pwd.txt")" == "$plain_repo:1" ]]
status_out=$(python3 -m egit.egit status -p plain)
[[ "$status_out" == *"Unmounted"* ]]
if [[ -e "$XDG_RUNTIME_DIR/egit" ]]; then
  echo "ERROR: empty mountpoint directories were not cleaned up after interactive open exit!"
  exit 1
fi

echo "EGIT TEST PASSED"

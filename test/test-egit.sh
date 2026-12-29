#!/usr/bin/env bash

set -euo pipefail
shopt -s nullglob

testdir=$(dirname "$(readlink -f "$0")")

export PATH="$testdir/tbin:$PATH"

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

# 2. Create project 'plain' (and test --force overwrite)
printf '%s\n' "$PASS" | python3 -m egit.egit create -p plain servername remfold
echo "vvvvvvvvvv should give an error (create without --force) vvvvvvvvvvvvvvvv"
if printf '%s\n' "$PASS" | python3 -m egit.egit create -p plain servername remfold; then
  echo "ERROR: create without --force should have failed!"
  exit 1
fi
printf '%s\n' "$PASS" | python3 -m egit.egit create --force -p plain servername remfold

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

# 4. Close and re-open 'plain' (testing keyring eviction and wrong passphrase rejection)
python3 -m egit.egit close
status_out=$(python3 -m egit.egit status)
[[ "$status_out" == *"Unmounted"* ]]

echo "vvvvvvvvvv should give an error (open with wrong passphrase) vvvvvvvvvvvvvvvv"
if printf '%s\n' "wrong-passphrase" | python3 -m egit.egit open; then
  echo "ERROR: open with wrong passphrase should have failed!"
  exit 1
fi

printf '%s\n' "$PASS" | python3 -m egit.egit open
[[ -f "$plain_repo/f0" ]]

# 5. Bootstrap second instance 'copy' from remote
printf '%s\n' "$PASS" | python3 -m egit.egit bootstrap -p copy servername remfold
diff -s "$plain_repo/f0" "$copy_repo/f0"

# 6. Dirty / Write workflow and remote lock contention
python3 -m egit.egit dirty -p copy
status_out=$(python3 -m egit.egit status -p copy)
[[ "$status_out" == *"EDITING"* ]]

remote_status_out=$(python3 -m egit.egit status --remote -p plain)
[[ "$remote_status_out" == *"LOCKED (read-write"* ]]

echo "vvvvvvvvvv should give an error (open while remote lock is held) vvvvvvvvvvvvvvvv"
if python3 -m egit.egit open -p plain; then
  echo "ERROR: open should have failed while remote lock is held!"
  exit 1
fi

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
python3 -m egit.egit write -p copy

# 7. Detect upstream drift on 'plain', fetch without merging via 'fetch', then pull via 'open'
drift_out=$(python3 -m egit.egit status --remote -p plain)
[[ "$drift_out" == *"DRIFT DETECTED"* ]]

python3 -m egit.egit fetch -p plain
status_out=$(python3 -m egit.egit status -p plain)
[[ "$status_out" == *"Behind"* ]]
if [[ -e "$plain_repo/fold/er/f1" ]]; then
  echo "ERROR: fetch should not have merged changes into working tree!"
  exit 1
fi

python3 -m egit.egit open -p plain
if [[ ! -d "$plain_repo/fold/er" ]] || [[ ! -f "$plain_repo/fold/er/f1" ]]; then
  echo "ERROR: directory sync test failed!"
  exit 1
fi
diff -s "$plain_repo/fold/er/f1" "$copy_repo/fold/er/f1"

# 8. Non-fast-forward conflict during push and manual resolution via write
echo "updated by copy" >"$copy_repo/f0"
git -C "$copy_repo" add f0
git -C "$copy_repo" commit -m "Update f0 on copy"
python3 -m egit.egit push -p copy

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

python3 -m egit.egit open -p copy
diff -s "$plain_repo/f0" "$copy_repo/f0"
diff -s "$plain_repo/f2" "$copy_repo/f2"

# 9. Close both projects cleanly
python3 -m egit.egit close -p plain
python3 -m egit.egit close -p copy

echo "EGIT TEST PASSED"

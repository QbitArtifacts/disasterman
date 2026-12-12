#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_DIR="$(mktemp -d /tmp/disasterman-test.XXXXXX)"
SSHD_TEST_PID=""
PAIRING_TEST_PID=""
WEB_TEST_PID=""

cleanup() {
    if [[ -n "$SSHD_TEST_PID" ]] && kill -0 "$SSHD_TEST_PID" 2>/dev/null; then
        kill "$SSHD_TEST_PID" 2>/dev/null || true
        wait "$SSHD_TEST_PID" 2>/dev/null || true
    fi
    if [[ -n "$PAIRING_TEST_PID" ]] && kill -0 "$PAIRING_TEST_PID" 2>/dev/null; then
        kill "$PAIRING_TEST_PID" 2>/dev/null || true
        wait "$PAIRING_TEST_PID" 2>/dev/null || true
    fi
    if [[ -n "$WEB_TEST_PID" ]] && kill -0 "$WEB_TEST_PID" 2>/dev/null; then
        kill "$WEB_TEST_PID" 2>/dev/null || true
        wait "$WEB_TEST_PID" 2>/dev/null || true
    fi
    rm -rf "$TMP_DIR"
}
trap cleanup EXIT

pass() { printf '[PASS] %s\n' "$1"; }
fail() { printf '[FAIL] %s\n' "$1" >&2; exit 1; }
assert_eq() {
    local expected="$1" actual="$2" msg="$3"
    if [[ "$expected" != "$actual" ]]; then
        fail "$msg (expected='$expected', actual='$actual')"
    fi
}

echo "=== 1. Syntax checks ==="
for script in \
    "$REPO_ROOT/agent/docker-entrypoint.sh" \
    "$REPO_ROOT/agent/copy_all_volumes_except_untagged.sh" \
    "$REPO_ROOT/agent/disasterman-ssh-command.sh" \
    "$REPO_ROOT/agent/sync_server_key.sh" \
    "$REPO_ROOT/server/docker-entrypoint.sh" \
    "$REPO_ROOT/server/pull_backups.sh"; do
    bash -n "$script" || fail "bash -n failed for $script"
done
python3 -m py_compile \
    "$REPO_ROOT/server/pull_scheduler.py" \
    "$REPO_ROOT/server/pairing_server.py" \
    "$REPO_ROOT/server/restore_engine.py" \
    "$REPO_ROOT/server/web/db.py" \
    "$REPO_ROOT/server/web/jobs.py" \
    "$REPO_ROOT/server/web/app.py" \
    "$REPO_ROOT/server/web/server.py"
pass "All shell and Python scripts pass syntax validation"

echo "=== 2. Pull scheduler, restore engine & custom web panel unit tests ==="
python3 -m unittest "$REPO_ROOT/tests/test_pull_scheduler.py" "$REPO_ROOT/tests/test_restore_engine.py" "$REPO_ROOT/tests/test_web_panel.py"
CRON_SCHEDULE="0 4 * * *" python3 "$REPO_ROOT/server/pull_scheduler.py" --validate
if CRON_SCHEDULE="invalid cron" python3 "$REPO_ROOT/server/pull_scheduler.py" --validate 2>/dev/null; then
    fail "pull_scheduler.py --validate should reject invalid schedule"
fi
pass "Pull scheduler, restore engine, and custom web panel unit tests passed"

echo "=== 3. Generate ephemeral SSH keypairs for tests ==="
mkdir -p "$TMP_DIR/keys"
ssh-keygen -t ed25519 -N "" -f "$TMP_DIR/keys/server_ssh_key" >/dev/null
ssh-keygen -t ed25519 -N "" -f "$TMP_DIR/keys/agent_ssh_host_key" >/dev/null
ssh-keygen -t ed25519 -N "" -f "$TMP_DIR/keys/legacy_agent_key" >/dev/null
ssh-keygen -t ed25519 -N "" -f "$TMP_DIR/keys/legacy_server_host_key" >/dev/null
printf 'disasterman-agent %s\n' "$(cat "$TMP_DIR/keys/agent_ssh_host_key.pub")" > "$TMP_DIR/keys/agent_known_hosts"
printf 'disasterman %s\n' "$(cat "$TMP_DIR/keys/legacy_server_host_key.pub")" > "$TMP_DIR/keys/server_known_hosts"

echo "=== 4. Agent forced-command SSH wrapper tests ==="
VOL_DIR="$TMP_DIR/volumes"
ANON_VOL="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
NAMED_VOL="postgres_data"
NAMED_VOL_2="redis_data"
mkdir -p "$VOL_DIR/$ANON_VOL/_data" "$VOL_DIR/$NAMED_VOL/_data" "$VOL_DIR/$NAMED_VOL_2/_data"
printf 'live-pg-data\n' > "$VOL_DIR/$NAMED_VOL/_data/live.txt"
printf 'live-redis-data\n' > "$VOL_DIR/$NAMED_VOL_2/_data/live.txt"
printf 'anon-keep-me\n' > "$VOL_DIR/$ANON_VOL/_data/anon.txt"
printf 'DOCKER-METADATA-DB\n' > "$VOL_DIR/metadata.db"
printf 'DOCKER-BACKING-DEV\n' > "$VOL_DIR/backingFsBlockDev"

MOCK_RDIFF_AGENT="$TMP_DIR/mock-rdiff-agent.sh"
MOCK_RDIFF_AGENT_LOG="$TMP_DIR/mock-rdiff-agent.log"
cat > "$MOCK_RDIFF_AGENT" <<EOF
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$MOCK_RDIFF_AGENT_LOG"
echo "MOCK_RDIFF_SERVER_OK"
EOF
chmod +x "$MOCK_RDIFF_AGENT"

AGENT_ENV_FILE="$TMP_DIR/agent-pull.env"
PULL_MARKER="$TMP_DIR/last-pull-success"
{
    printf 'NODE_NAME=%q\n' "worker-node-01"
    printf 'VOLUMES_DIR=%q\n' "$VOL_DIR"
    printf 'BACKUP_LOCK_FILE=%q\n' "$TMP_DIR/agent.lock"
    printf 'PULL_LAST_SUCCESS_FILE=%q\n' "$PULL_MARKER"
    printf 'RDIFF_BACKUP_BIN=%q\n' "$MOCK_RDIFF_AGENT"
    printf 'ALLOW_HOT_RESTORE=%q\n' "true"
} > "$AGENT_ENV_FILE"

# 4a. node-info returns NODE_NAME, VOLUMES_DIR, hot-restore flags, named volumes with sizes, and excludes only 64-hex anonymous volume
node_info_out="$(AGENT_PULL_ENV_FILE="$AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="node-info" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh")"
grep -qx "NODE_NAME=worker-node-01" <<< "$node_info_out" || fail "Missing NODE_NAME in node-info"
grep -qx "VOLUMES_DIR=$VOL_DIR" <<< "$node_info_out" || fail "Missing VOLUMES_DIR in node-info"
grep -qx "ALLOW_HOT_RESTORE=true" <<< "$node_info_out" || fail "Missing ALLOW_HOT_RESTORE=true in node-info"
grep -qx "VOLUMES_WRITABLE=true" <<< "$node_info_out" || fail "Missing VOLUMES_WRITABLE=true in node-info"
grep -qx "EXCLUDE=$VOL_DIR/$ANON_VOL" <<< "$node_info_out" || fail "Missing anonymous volume EXCLUDE in node-info"
grep -Eq "^VOLUME=$NAMED_VOL [1-9][0-9]*$" <<< "$node_info_out" || fail "Missing named volume '$NAMED_VOL' with positive size in node-info: $node_info_out"
grep -Eq "^VOLUME=$NAMED_VOL_2 [1-9][0-9]*$" <<< "$node_info_out" || fail "Missing named volume '$NAMED_VOL_2' with positive size in node-info"
if grep -q "^EXCLUDE=.*$NAMED_VOL" <<< "$node_info_out"; then
    fail "Named volume should NOT be excluded in node-info"
fi
if grep -Eq "^VOLUME=(metadata\.db|backingFsBlockDev|$ANON_VOL) " <<< "$node_info_out"; then
    fail "Docker internals and anonymous volumes must NOT appear as VOLUME= in node-info"
fi
pass "Agent wrapper node-info returns validated metadata, named volumes with sizes, and excludes only anonymous volumes"

# 4b. Unauthorized commands rejected with exit 126
for bad_cmd in "" "id" "cat /etc/passwd" "rdiff-backup --server --restrict /" "rdiff-backup --server --restore /etc" "node-info; id" "rdiff-backup --server /etc"; do
    rc=0
    AGENT_PULL_ENV_FILE="$AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="$bad_cmd" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh" >/dev/null 2>&1 || rc=$?
    assert_eq "126" "$rc" "Unauthorized SSH command '$bad_cmd' must be refused with exit 126"
done
pass "Agent wrapper rejects all unauthorized SSH commands with exit 126"

# 4c. Invalid NODE_NAME (path traversal) rejected
BAD_ENV_FILE="$TMP_DIR/bad-agent-pull.env"
printf 'NODE_NAME=%q\nVOLUMES_DIR=%q\n' "../escape" "$VOL_DIR" > "$BAD_ENV_FILE"
if AGENT_PULL_ENV_FILE="$BAD_ENV_FILE" SSH_ORIGINAL_COMMAND="node-info" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh" >/dev/null 2>&1; then
    fail "Agent wrapper must reject path-traversal NODE_NAME"
fi
pass "Agent wrapper rejects invalid/path-traversal NODE_NAME"

# 4d. rdiff-backup --server invokes --restrict-read-only and writes pull timestamp marker
rdiff_out="$(AGENT_PULL_ENV_FILE="$AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="rdiff-backup --server" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh")"
assert_eq "MOCK_RDIFF_SERVER_OK" "$rdiff_out" "rdiff-backup --server should run mock binary"
assert_eq "--server --restrict-read-only $VOL_DIR" "$(tail -n 1 "$MOCK_RDIFF_AGENT_LOG")" "Agent wrapper must enforce --restrict-read-only on VOLUMES_DIR"
[[ -s "$PULL_MARKER" ]] || fail "PULL_LAST_SUCCESS_FILE should be written after successful pull"
pass "Agent wrapper enforces --restrict-read-only and updates last-pull timestamp"

# 4e. rdiff-backup --server --restore invokes --restrict (writable) when ALLOW_HOT_RESTORE=true
restore_out="$(AGENT_PULL_ENV_FILE="$AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="rdiff-backup --server --restore" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh")"
assert_eq "MOCK_RDIFF_SERVER_OK" "$restore_out" "rdiff-backup --server --restore should run mock binary"
assert_eq "--server --restrict $VOL_DIR" "$(tail -n 1 "$MOCK_RDIFF_AGENT_LOG")" "Agent restore wrapper must enforce --restrict on VOLUMES_DIR"

# 4f. Read-only node (ALLOW_HOT_RESTORE=false) refuses --restore with exit 126
RO_AGENT_ENV_FILE="$TMP_DIR/agent-pull-ro.env"
{
    printf 'NODE_NAME=%q\n' "worker-node-01"
    printf 'VOLUMES_DIR=%q\n' "$VOL_DIR"
    printf 'BACKUP_LOCK_FILE=%q\n' "$TMP_DIR/agent.lock"
    printf 'PULL_LAST_SUCCESS_FILE=%q\n' "$PULL_MARKER"
    printf 'RDIFF_BACKUP_BIN=%q\n' "$MOCK_RDIFF_AGENT"
    printf 'ALLOW_HOT_RESTORE=%q\n' "false"
} > "$RO_AGENT_ENV_FILE"
rc=0
AGENT_PULL_ENV_FILE="$RO_AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="rdiff-backup --server --restore" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh" >/dev/null 2>&1 || rc=$?
assert_eq "126" "$rc" "Hot restore must be refused with exit 126 when ALLOW_HOT_RESTORE=false"

# 4g. Mutual exclusion on agent lock between backup and restore
rc=0
(
    exec 9>"$TMP_DIR/agent.lock"
    flock -n 9
    AGENT_PULL_ENV_FILE="$AGENT_ENV_FILE" SSH_ORIGINAL_COMMAND="rdiff-backup --server --restore" bash "$REPO_ROOT/agent/disasterman-ssh-command.sh" >/dev/null 2>&1
) || rc=$?
assert_eq "75" "$rc" "Agent must reject concurrent restore with exit 75 when backup lock is held"
pass "Agent wrapper enforces ALLOW_HOT_RESTORE, --restrict on VOLUMES_DIR, and backup/restore mutual exclusion"

# Provide a minimal envsubst fallback in PATH if gettext-base is not installed on the test host
if ! command -v envsubst >/dev/null 2>&1; then
    mkdir -p "$TMP_DIR/bin"
    cat > "$TMP_DIR/bin/envsubst" <<'PYEOF'
#!/usr/bin/env python3
import os, re, sys
allowed = set(re.findall(r'\$([A-Za-z_][A-Za-z0-9_]*)', sys.argv[1])) if len(sys.argv) > 1 else None
text = sys.stdin.read()
def repl(m):
    k = m.group(1)
    if allowed is None or k in allowed:
        return os.environ.get(k, "")
    return m.group(0)
sys.stdout.write(re.sub(r'\$([A-Za-z_][A-Za-z0-9_]*)', repl, text))
PYEOF
    chmod +x "$TMP_DIR/bin/envsubst"
    export PATH="$TMP_DIR/bin:$PATH"
fi

echo "=== 5. Agent & Server mode detection tests ==="
run_agent_dry() {
    local mode_dir="$1"
    shift
    mkdir -p "$mode_dir"
    env \
    DRY_RUN_CONFIG_ONLY=true \
    NODE_NAME="worker-node-01" \
    AGENT_SSH_USER="$(id -un)" \
    PULL_SSH_DIR="$mode_dir/pull_ssh" \
    SSH_DIR="$mode_dir/push_ssh" \
    AGENT_HOST_KEY_DEST="$mode_dir/agent_host_key" \
    AGENT_SSH_HOST_KEYS_DIR="$mode_dir/agent_host_keys" \
    AGENT_PULL_ENV_FILE="$mode_dir/agent-pull.env" \
    AGENT_SSHD_CONFIG="$mode_dir/sshd_config" \
    CRON_TEMPLATE="$REPO_ROOT/agent/backups.cron" \
    CRON_DEST="$mode_dir/backups.cron" \
    BACKUP_LOCK_FILE="$mode_dir/agent.lock" \
    PULL_LAST_SUCCESS_FILE="$mode_dir/last-pull" \
    "$@" \
    bash "$REPO_ROOT/agent/docker-entrypoint.sh"
}

# 5a. Agent pure pull
out="$(run_agent_dry "$TMP_DIR/a_pull" \
    PULL_AUTHORIZED_KEY_FILE="$TMP_DIR/keys/server_ssh_key.pub" \
    AGENT_SSH_HOST_KEY_FILE="$TMP_DIR/keys/agent_ssh_host_key" \
    SSH_PRIVATE_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" 2>&1)"
grep -qx "RESOLVED_MODE=pull" <<< "$out" || fail "Agent auto should resolve to pull: $out"
[[ ! -f "$TMP_DIR/a_pull/backups.cron" ]] || fail "Pure pull agent should not configure push cron"
grep -q 'PasswordAuthentication no' "$TMP_DIR/a_pull/sshd_config" || fail "Agent sshd_config missing PasswordAuthentication no"
if grep -q 'Subsystem sftp' "$TMP_DIR/a_pull/sshd_config"; then
    fail "Agent sshd_config must not enable SFTP subsystem"
fi
grep -q 'restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty' "$TMP_DIR/a_pull/pull_ssh/authorized_keys_pull" || fail "Agent authorized_keys missing forced-command restrictions"
pass "Agent auto-detects pure pull mode with hardened sshd and no push cron"

# 5b. Agent hybrid
out="$(run_agent_dry "$TMP_DIR/a_hybrid" \
    PULL_AUTHORIZED_KEY_FILE="$TMP_DIR/keys/server_ssh_key.pub" \
    AGENT_SSH_HOST_KEY_FILE="$TMP_DIR/keys/agent_ssh_host_key" \
    SSH_PRIVATE_KEY_FILE="$TMP_DIR/keys/legacy_agent_key" \
    SSH_KNOWN_HOSTS_FILE="$TMP_DIR/keys/server_known_hosts" 2>&1)"
grep -qx "RESOLVED_MODE=hybrid" <<< "$out" || fail "Agent auto should resolve to hybrid: $out"
grep -q "HYBRID_MODE=\"true\"" "$TMP_DIR/a_hybrid/backups.cron" || fail "Hybrid agent cron must set HYBRID_MODE=true"
pass "Agent auto-detects hybrid mode and enables deduplication flag"

# 5c. Agent legacy push
out="$(run_agent_dry "$TMP_DIR/a_push" \
    PULL_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_PRIVATE_KEY_FILE="$TMP_DIR/keys/legacy_agent_key" \
    SSH_KNOWN_HOSTS_FILE="$TMP_DIR/keys/server_known_hosts" 2>&1)"
grep -qx "RESOLVED_MODE=push" <<< "$out" || fail "Agent auto should resolve to push: $out"
[[ ! -f "$TMP_DIR/a_push/sshd_config" ]] || fail "Legacy push agent should not configure pull sshd"
pass "Agent auto-detects legacy push mode"

# 5d. Agent missing secrets fails when AUTO_PAIRING=false
if run_agent_dry "$TMP_DIR/a_none" \
    AUTO_PAIRING=false \
    PULL_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_PRIVATE_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" >/dev/null 2>&1; then
    fail "Agent with no secrets and AUTO_PAIRING=false must fail"
fi
pass "Agent fails clearly when no secrets are mounted and AUTO_PAIRING=false"

# 5d-2. Agent zero-secret auto-pairing mode succeeds and enables key sync
out="$(run_agent_dry "$TMP_DIR/a_autopair" \
    PULL_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" \
    AGENT_SSH_HOST_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_PRIVATE_KEY_FILE="$TMP_DIR/nonexistent" \
    SSH_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" 2>&1)"
grep -qx "RESOLVED_MODE=pull" <<< "$out" || fail "Zero-secret agent should resolve to pull: $out"
grep -qx "ENABLE_KEY_SYNC=1" <<< "$out" || fail "Zero-secret agent must enable server public key sync: $out"
[[ -s "$TMP_DIR/a_autopair/agent_host_key" ]] || fail "Zero-secret agent should auto-generate SSH host key"
pass "Agent zero-secret auto-pairing resolves to pull, generates host key, and enables key sync"

run_server_dry() {
    local mode_dir="$1"
    shift
    mkdir -p "$mode_dir/backups" "$mode_dir/rdw" "$mode_dir/lock"
    env \
    DRY_RUN_CONFIG_ONLY=true \
    ADMIN_PASSWORD="test-strong-password" \
    BACKUPS_DIR="$mode_dir/backups" \
    RDIFFWEB_CONF_DIR="$mode_dir/rdw" \
    LOCK_DIR="$mode_dir/lock" \
    PULL_SSH_DIR="$mode_dir/pull_ssh" \
    SSH_DIR="$mode_dir/push_ssh" \
    SSH_HOST_KEY_DEST="$mode_dir/server_host_key" \
    SSH_HOST_KEYS_DIR="$mode_dir/host_keys" \
    SSHD_CONFIG="$mode_dir/sshd_config" \
    PULL_SCHEDULER_BIN="$REPO_ROOT/server/pull_scheduler.py" \
    "$@" \
    bash "$REPO_ROOT/server/docker-entrypoint.sh"
}

# 5e. Server pure pull -> ENABLE_PULL=1, ENABLE_LEGACY_SSHD=0
out="$(run_server_dry "$TMP_DIR/s_pull" \
    SERVER_SSH_KEY_FILE="$TMP_DIR/keys/server_ssh_key" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/keys/agent_known_hosts" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" 2>&1)"
grep -qx "RESOLVED_MODE=pull" <<< "$out" || fail "Server auto should resolve to pull: $out"
grep -qx "ENABLE_PULL=1" <<< "$out" || fail "Server pull mode must enable pull scheduler"
grep -qx "ENABLE_LEGACY_SSHD=0" <<< "$out" || fail "Server pure pull mode must disable incoming sshd"
[[ ! -f "$TMP_DIR/s_pull/sshd_config" ]] || fail "Server pure pull mode should not create sshd_config"
pass "Server auto-detects pure pull mode and disables incoming sshd"

# 5f. Server hybrid -> ENABLE_PULL=1, ENABLE_LEGACY_SSHD=1
out="$(run_server_dry "$TMP_DIR/s_hybrid" \
    SERVER_SSH_KEY_FILE="$TMP_DIR/keys/server_ssh_key" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/keys/agent_known_hosts" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/keys/legacy_agent_key.pub" \
    SSH_HOST_KEY_FILE="$TMP_DIR/keys/legacy_server_host_key" 2>&1)"
grep -qx "RESOLVED_MODE=hybrid" <<< "$out" || fail "Server auto should resolve to hybrid: $out"
grep -qx "ENABLE_PULL=1" <<< "$out" || fail "Server hybrid mode must enable pull"
grep -qx "ENABLE_LEGACY_SSHD=1" <<< "$out" || fail "Server hybrid mode must enable legacy sshd"
pass "Server auto-detects hybrid mode (pull + legacy incoming sshd)"

# 5g. Server legacy push -> ENABLE_PULL=0, ENABLE_LEGACY_SSHD=1
out="$(run_server_dry "$TMP_DIR/s_push" \
    SERVER_SSH_KEY_FILE="$TMP_DIR/nonexistent" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/keys/legacy_agent_key.pub" \
    SSH_HOST_KEY_FILE="$TMP_DIR/keys/legacy_server_host_key" 2>&1)"
grep -qx "RESOLVED_MODE=push" <<< "$out" || fail "Server auto should resolve to push: $out"
grep -qx "ENABLE_PULL=0" <<< "$out" || fail "Server push mode must not enable pull"
grep -qx "ENABLE_LEGACY_SSHD=1" <<< "$out" || fail "Server push mode must enable legacy sshd"
pass "Server auto-detects legacy push mode"

# 5h. Server missing secrets fails when AUTO_PAIRING=false
if run_server_dry "$TMP_DIR/s_none" \
    AUTO_PAIRING=false \
    SERVER_SSH_KEY_FILE="$TMP_DIR/nonexistent" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" >/dev/null 2>&1; then
    fail "Server with no secrets and AUTO_PAIRING=false must fail"
fi
pass "Server fails clearly when no secrets are mounted and AUTO_PAIRING=false"

# 5h-2. Server zero-secret auto-pairing succeeds (auto-generates SSH keypair + admin password)
out="$(run_server_dry "$TMP_DIR/s_autopair" \
    ADMIN_PASSWORD="" \
    ADMIN_PASSWORD_FILE="$TMP_DIR/nonexistent" \
    SERVER_SSH_KEY_FILE="$TMP_DIR/nonexistent" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" 2>&1)"
grep -qx "RESOLVED_MODE=pull" <<< "$out" || fail "Zero-secret server should resolve to pull: $out"
grep -qx "ENABLE_PULL=1" <<< "$out" || fail "Zero-secret server must enable pull"
grep -qx "ENABLE_LEGACY_SSHD=0" <<< "$out" || fail "Zero-secret server must disable legacy incoming sshd"
grep -qx "ENABLE_PAIRING_SERVER=1" <<< "$out" || fail "Zero-secret server must enable internal pairing server"
grep -qx "AGENT_STRICT_HOST_KEY_CHECKING=no" <<< "$out" || fail "Zero-secret server should allow recreated agent host keys over encrypted overlay"
[[ -s "$TMP_DIR/s_autopair/rdw/.admin_password" ]] || fail "Zero-secret server should persist auto-generated admin password"
[[ -s "$TMP_DIR/s_autopair/rdw/ssh/id_ed25519" ]] || fail "Zero-secret server should persist auto-generated SSH private key"
[[ -s "$TMP_DIR/s_autopair/rdw/ssh/id_ed25519.pub" ]] || fail "Zero-secret server should persist auto-generated SSH public key"
# Re-running with same volume must keep the same generated admin password and SSH key
pw_before="$(cat "$TMP_DIR/s_autopair/rdw/.admin_password")"
key_before="$(cat "$TMP_DIR/s_autopair/rdw/ssh/id_ed25519.pub")"
run_server_dry "$TMP_DIR/s_autopair" \
    ADMIN_PASSWORD="" \
    ADMIN_PASSWORD_FILE="$TMP_DIR/nonexistent" \
    SERVER_SSH_KEY_FILE="$TMP_DIR/nonexistent" \
    AGENT_KNOWN_HOSTS_FILE="$TMP_DIR/nonexistent" \
    SSH_AUTHORIZED_KEY_FILE="$TMP_DIR/nonexistent" >/dev/null 2>&1
assert_eq "$pw_before" "$(cat "$TMP_DIR/s_autopair/rdw/.admin_password")" "Auto-generated admin password must persist across restarts"
assert_eq "$key_before" "$(cat "$TMP_DIR/s_autopair/rdw/ssh/id_ed25519.pub")" "Auto-generated server SSH key must persist across restarts"
pass "Server zero-secret auto-pairing persists generated SSH keypair and admin password across restarts"

echo "=== 6. Hybrid push deduplication test ==="
PUSH_CALLED_FILE="$TMP_DIR/push-called"
MOCK_PUSH_RDIFF="$TMP_DIR/mock-push-rdiff.sh"
cat > "$MOCK_PUSH_RDIFF" <<EOF
#!/usr/bin/env bash
touch "$PUSH_CALLED_FILE"
EOF
chmod +x "$MOCK_PUSH_RDIFF"

# Recent pull marker -> push must skip
date -u +%s > "$TMP_DIR/recent-pull"
SERVER=disasterman \
NODE_NAME=worker-node-01 \
VOLUMES_DIR="$VOL_DIR" \
BACKUP_LOCK_FILE="$TMP_DIR/push.lock" \
SSH_IDENTITY_FILE="$TMP_DIR/keys/legacy_agent_key" \
SSH_KNOWN_HOSTS_DEST="$TMP_DIR/keys/server_known_hosts" \
RDIFF_BACKUP_BIN="$MOCK_PUSH_RDIFF" \
HYBRID_MODE=true \
PULL_LAST_SUCCESS_FILE="$TMP_DIR/recent-pull" \
HYBRID_PUSH_SKIP_WINDOW=82800 \
bash "$REPO_ROOT/agent/copy_all_volumes_except_untagged.sh" 2>/dev/null
[[ ! -f "$PUSH_CALLED_FILE" ]] || fail "Hybrid push should have been skipped after recent pull"

# Stale pull marker -> push must run as fallback
echo "1000" > "$TMP_DIR/recent-pull"
SERVER=disasterman \
NODE_NAME=worker-node-01 \
VOLUMES_DIR="$VOL_DIR" \
BACKUP_LOCK_FILE="$TMP_DIR/push.lock" \
SSH_IDENTITY_FILE="$TMP_DIR/keys/legacy_agent_key" \
SSH_KNOWN_HOSTS_DEST="$TMP_DIR/keys/server_known_hosts" \
RDIFF_BACKUP_BIN="$MOCK_PUSH_RDIFF" \
HYBRID_MODE=true \
PULL_LAST_SUCCESS_FILE="$TMP_DIR/recent-pull" \
HYBRID_PUSH_SKIP_WINDOW=82800 \
bash "$REPO_ROOT/agent/copy_all_volumes_except_untagged.sh" 2>/dev/null
[[ -f "$PUSH_CALLED_FILE" ]] || fail "Hybrid push fallback should run when no recent pull succeeded"
pass "Hybrid push deduplication skips redundant pushes and falls back when pull is stale"

echo "=== 7. End-to-end live SSH + pull_backups.sh test ==="
# Pick an unused local TCP port
TEST_PORT="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
CURR_USER="$(id -un)"

LIVE_AUTH_KEYS="$TMP_DIR/live_authorized_keys"
printf 'command="/usr/bin/env AGENT_PULL_ENV_FILE=%s %s",restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty %s\n' \
    "$AGENT_ENV_FILE" "$REPO_ROOT/agent/disasterman-ssh-command.sh" "$(cat "$TMP_DIR/keys/server_ssh_key.pub")" > "$LIVE_AUTH_KEYS"
chmod 600 "$LIVE_AUTH_KEYS"

LIVE_SSHD_CONF="$TMP_DIR/live_sshd_config"
cat > "$LIVE_SSHD_CONF" <<EOF
Port $TEST_PORT
ListenAddress 127.0.0.1
HostKey $TMP_DIR/keys/agent_ssh_host_key
PidFile $TMP_DIR/live_sshd.pid
AuthorizedKeysFile $LIVE_AUTH_KEYS
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitEmptyPasswords no
AllowUsers $CURR_USER
AllowTcpForwarding no
X11Forwarding no
AllowAgentForwarding no
PermitTunnel no
UsePAM no
StrictModes no
EOF

"$(which sshd)" -D -e -f "$LIVE_SSHD_CONF" >"$TMP_DIR/sshd.log" 2>&1 &
SSHD_TEST_PID=$!

# Wait for sshd to accept connections
for _ in $(seq 1 30); do
    if python3 -c "import socket; s=socket.create_connection(('127.0.0.1', $TEST_PORT), 0.2); s.close()" 2>/dev/null; then
        break
    fi
    sleep 0.1
done

# 7a. Unauthorized command over real SSH is rejected with 126
rc=0
ssh -p "$TEST_PORT" -l "$CURR_USER" -i "$TMP_DIR/keys/server_ssh_key" \
    -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o HostKeyAlias=disasterman-agent \
    -o UserKnownHostsFile="$TMP_DIR/keys/agent_known_hosts" \
    -o IdentitiesOnly=yes \
    127.0.0.1 "id" >/dev/null 2>&1 || rc=$?
assert_eq "126" "$rc" "Live SSH must refuse unauthorized command with exit 126"
pass "Live SSH rejects unauthorized commands via forced-command wrapper"

# 7b. Wrong host key in known_hosts fails strict host-key verification
printf 'disasterman-agent %s\n' "$(cat "$TMP_DIR/keys/legacy_server_host_key.pub")" > "$TMP_DIR/keys/wrong_known_hosts"
if ssh -p "$TEST_PORT" -l "$CURR_USER" -i "$TMP_DIR/keys/server_ssh_key" \
    -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o HostKeyAlias=disasterman-agent \
    -o UserKnownHostsFile="$TMP_DIR/keys/wrong_known_hosts" \
    -o IdentitiesOnly=yes \
    127.0.0.1 "node-info" >/dev/null 2>&1; then
    fail "Live SSH must reject mismatched host key under StrictHostKeyChecking=yes"
fi
pass "Live SSH enforces strict host-key verification with HostKeyAlias"

# 7c. Full server/pull_backups.sh run against live sshd with mock rdiff-backup
BACKUPS_DEST="$TMP_DIR/server_backups"
mkdir -p "$BACKUPS_DEST"
PULL_VERIFY_LOG="$TMP_DIR/pull-verify.log"
MOCK_PULL_RDIFF="$TMP_DIR/mock-pull-rdiff.sh"
cat > "$MOCK_PULL_RDIFF" <<EOF
#!/usr/bin/env bash
set -euo pipefail
remote_schema=""
exclude_file=""
exclude_regexp=""
while [[ \$# -gt 0 ]]; do
    case "\$1" in
        --remote-schema) remote_schema="\$2"; shift 2 ;;
        --exclude-filelist) exclude_file="\$2"; shift 2 ;;
        --exclude-regexp) exclude_regexp="\$2"; shift 2 ;;
        *) break ;;
    esac
done
src="\$1"
dst="\$2"
{
    echo "SRC=\$src"
    echo "DST=\$dst"
    echo "REGEXP=\$exclude_regexp"
    echo "EXCLUDES=\$(tr '\n' ',' < "\$exclude_file")"
} > "$PULL_VERIFY_LOG"
# Actually execute the remote-schema command against the live sshd!
host="\${src%%::*}"
cmd="\${remote_schema//%s/\$host}"
eval "\$cmd" > "$TMP_DIR/remote-exec.out"
mkdir -p "\$dst"
EOF
chmod +x "$MOCK_PULL_RDIFF"

BACKUPS_DIR="$BACKUPS_DEST" \
PULL_LOCK_FILE="$TMP_DIR/pull.lock" \
NODE_LOCK_DIR="$TMP_DIR" \
SERVER_SSH_IDENTITY_FILE="$TMP_DIR/keys/server_ssh_key" \
AGENT_KNOWN_HOSTS_DEST="$TMP_DIR/keys/agent_known_hosts" \
AGENT_TARGETS="127.0.0.1" \
AGENT_SSH_PORT="$TEST_PORT" \
AGENT_SSH_USER="$CURR_USER" \
AGENT_HOST_KEY_ALIAS="disasterman-agent" \
RDIFF_BACKUP_BIN="$MOCK_PULL_RDIFF" \
bash "$REPO_ROOT/server/pull_backups.sh"

grep -Fqx "SRC=127.0.0.1::$VOL_DIR" "$PULL_VERIFY_LOG" || fail "Unexpected pull SRC: $(cat "$PULL_VERIFY_LOG")"
grep -Fqx "DST=$BACKUPS_DEST/worker-node-01" "$PULL_VERIFY_LOG" || fail "Unexpected pull DST (must preserve /backups/<NODE_NAME>): $(cat "$PULL_VERIFY_LOG")"
grep -Fqx "REGEXP=^$VOL_DIR/[a-f0-9]{64}\$" "$PULL_VERIFY_LOG" || fail "Unexpected exclude regexp: $(cat "$PULL_VERIFY_LOG")"
grep -q "$VOL_DIR/$ANON_VOL" "$PULL_VERIFY_LOG" || fail "Anonymous volume missing from exclude filelist"
if grep -q "$NAMED_VOL" "$PULL_VERIFY_LOG"; then
    fail "Named volume must not be in exclude filelist"
fi
assert_eq "MOCK_RDIFF_SERVER_OK" "$(cat "$TMP_DIR/remote-exec.out")" "Live SSH rdiff-backup --server execution failed"
pass "End-to-end pull_backups.sh pulls over live SSH into /backups/<NODE_NAME> with read-only restriction and anonymous volume exclusion"

# 7d. Duplicate NODE_NAME protection (two targets reporting the same NODE_NAME)
if BACKUPS_DIR="$BACKUPS_DEST" \
    PULL_LOCK_FILE="$TMP_DIR/pull.lock" \
    NODE_LOCK_DIR="$TMP_DIR" \
    SERVER_SSH_IDENTITY_FILE="$TMP_DIR/keys/server_ssh_key" \
    AGENT_KNOWN_HOSTS_DEST="$TMP_DIR/keys/agent_known_hosts" \
    AGENT_TARGETS="127.0.0.1 localhost" \
    AGENT_SSH_PORT="$TEST_PORT" \
    AGENT_SSH_USER="$CURR_USER" \
    AGENT_HOST_KEY_ALIAS="disasterman-agent" \
    RDIFF_BACKUP_BIN="$MOCK_PULL_RDIFF" \
    bash "$REPO_ROOT/server/pull_backups.sh" 2>"$TMP_DIR/dup.log"; then
    fail "pull_backups.sh must fail/skip when duplicate NODE_NAME is reported in the same cycle"
fi
grep -q "Duplicate NODE_NAME 'worker-node-01'" "$TMP_DIR/dup.log" || fail "Expected duplicate NODE_NAME error log"
pass "pull_backups.sh detects and blocks duplicate NODE_NAME spoofing/collisions"

echo "=== 8. stack.yml security & pull-mode configuration checks ==="
grep -q 'encrypted: "true"' "$REPO_ROOT/stack.yml" || fail "stack.yml must enable encrypted overlay network"
grep -q 'NODE_NAME={{.Node.Hostname}}' "$REPO_ROOT/stack.yml" || fail "stack.yml agent must expose stable NODE_NAME={{.Node.Hostname}}"
grep -q 'ALLOW_HOT_RESTORE=true' "$REPO_ROOT/stack.yml" || fail "stack.yml agent must enable ALLOW_HOT_RESTORE=true by default"
grep -qE '^[[:space:]]+-[[:space:]]+/var/lib/docker/volumes:/volumes$' "$REPO_ROOT/stack.yml" || fail "stack.yml agent must mount /var/lib/docker/volumes:/volumes writable by default for hot restore"
# Verify agent section does not mount server_ssh_key (private key)
agent_section="$(awk '/^    agent:/,0' "$REPO_ROOT/stack.yml")"
if grep -E '^[[:space:]]+-[[:space:]]+(server_ssh_key|agent_ssh_key)$' <<< "$agent_section"; then
    fail "stack.yml agent service must not mount server_ssh_key or legacy agent_ssh_key"
fi
pass "stack.yml uses encrypted overlay network, stable NODE_NAME, default hot-restore mount, and zero server credentials on agents"

echo "=== 9. Zero-secret auto-pairing, server relocation & node reinstall tests ==="
PAIRING_PORT_TEST="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
PAIRING_PUB_FILE="$TMP_DIR/pairing_server.pub"
cp "$TMP_DIR/keys/server_ssh_key.pub" "$PAIRING_PUB_FILE"

PAIRING_BIND_HOST="127.0.0.1" \
PAIRING_PORT="$PAIRING_PORT_TEST" \
SERVER_SSH_PUB_FILE="$PAIRING_PUB_FILE" \
CLUSTER_TOKEN="test-swarm-token-123" \
python3 "$REPO_ROOT/server/pairing_server.py" >"$TMP_DIR/pairing.log" 2>&1 &
PAIRING_TEST_PID=$!

for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${PAIRING_PORT_TEST}/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.1
done

SYNC_AUTH_DEST="$TMP_DIR/synced_authorized_keys_pull"

# 9a. Wrong or missing CLUSTER_TOKEN must be rejected
if PAIRING_URL="http://127.0.0.1:${PAIRING_PORT_TEST}/server.pub" \
    AUTHORIZED_KEYS_DEST="$SYNC_AUTH_DEST" \
    AGENT_SSH_USER="$CURR_USER" \
    CLUSTER_TOKEN="wrong-token" \
    bash "$REPO_ROOT/agent/sync_server_key.sh" --once >/dev/null 2>&1; then
    fail "sync_server_key.sh must fail when CLUSTER_TOKEN is wrong"
fi
[[ ! -s "$SYNC_AUTH_DEST" ]] || fail "authorized_keys should not be written on auth failure"

# 9b. Valid CLUSTER_TOKEN downloads public key and writes forced read-only command
PAIRING_URL="http://127.0.0.1:${PAIRING_PORT_TEST}/server.pub" \
AUTHORIZED_KEYS_DEST="$SYNC_AUTH_DEST" \
AGENT_SSH_USER="$CURR_USER" \
CLUSTER_TOKEN="test-swarm-token-123" \
bash "$REPO_ROOT/agent/sync_server_key.sh" --once
grep -Fq "$(cat "$TMP_DIR/keys/server_ssh_key.pub")" "$SYNC_AUTH_DEST" || fail "Synced authorized_keys missing initial server pubkey"
grep -Fq 'restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty' "$SYNC_AUTH_DEST" || fail "Synced authorized_keys missing SSH restrictions"

# 9c. Server node moved/recreated with a brand-new SSH keypair -> agent auto-rotates authorized_keys
ssh-keygen -t ed25519 -N "" -f "$TMP_DIR/keys/new_server_ssh_key" >/dev/null
cp "$TMP_DIR/keys/new_server_ssh_key.pub" "$PAIRING_PUB_FILE"

PAIRING_URL="http://127.0.0.1:${PAIRING_PORT_TEST}/server.pub" \
AUTHORIZED_KEYS_DEST="$SYNC_AUTH_DEST" \
AGENT_SSH_USER="$CURR_USER" \
CLUSTER_TOKEN="test-swarm-token-123" \
bash "$REPO_ROOT/agent/sync_server_key.sh" --once
grep -Fq "$(cat "$TMP_DIR/keys/new_server_ssh_key.pub")" "$SYNC_AUTH_DEST" || fail "Synced authorized_keys did not rotate to new server pubkey after server relocation"
if grep -Fq "$(cat "$TMP_DIR/keys/server_ssh_key.pub")" "$SYNC_AUTH_DEST"; then
    fail "Old server pubkey should be replaced after server relocation"
fi
pass "Auto-pairing protects /server.pub with optional CLUSTER_TOKEN and rotates keys automatically when server node moves"

# 9d. Reinstalled worker node (new ephemeral host key, no known_hosts) succeeds in zero-secret mode
BACKUPS_DIR="$BACKUPS_DEST" \
PULL_LOCK_FILE="$TMP_DIR/pull-nosecret.lock" \
NODE_LOCK_DIR="$TMP_DIR" \
SERVER_SSH_IDENTITY_FILE="$TMP_DIR/keys/server_ssh_key" \
AGENT_KNOWN_HOSTS_DEST="" \
AGENT_STRICT_HOST_KEY_CHECKING="no" \
AGENT_TARGETS="127.0.0.1" \
AGENT_SSH_PORT="$TEST_PORT" \
AGENT_SSH_USER="$CURR_USER" \
RDIFF_BACKUP_BIN="$MOCK_PULL_RDIFF" \
bash "$REPO_ROOT/server/pull_backups.sh"
pass "Zero-secret pull_backups.sh reconnects seamlessly to reinstalled/recreated worker nodes with new host keys"

echo "=== 10. End-to-end live SSH hot restore engine tests ==="
# Prepare a realistic historical backup repository for worker-node-01
HIST_REPO="$BACKUPS_DEST/worker-node-01"
mkdir -p "$HIST_REPO/rdiff-backup-data" "$HIST_REPO/$NAMED_VOL/_data" "$HIST_REPO/$NAMED_VOL_2/_data" "$HIST_REPO/$ANON_VOL/_data"
printf 'restored-pg-v1\n' > "$HIST_REPO/$NAMED_VOL/_data/live.txt"
printf 'restored-redis-v1\n' > "$HIST_REPO/$NAMED_VOL_2/_data/live.txt"
printf 'stale-anon-data\n' > "$HIST_REPO/$ANON_VOL/_data/anon.txt"
printf 'STALE-METADATA-DB\n' > "$HIST_REPO/metadata.db"
printf 'STALE-BACKING-DEV\n' > "$HIST_REPO/backingFsBlockDev"

RESTORE_OPS_LOG="$TMP_DIR/restore-ops.log"
MOCK_ENGINE_RDIFF="$TMP_DIR/mock-engine-rdiff.sh"
cat > "$MOCK_ENGINE_RDIFF" <<EOF
#!/usr/bin/env bash
set -euo pipefail
if [[ "\${1:-}" == "--list-increments" ]]; then
    echo "1700000000 directory"
    echo "1700086400 directory"
    exit 0
fi
if [[ "\${1:-}" == "--list-at-time" ]]; then
    target="\$3"
    (cd "\$target" && find . | sed 's|^\./||')
    exit 0
fi
remote_schema=""
is_restore=0
restore_at=""
while [[ \$# -gt 0 ]]; do
    case "\$1" in
        --remote-schema) remote_schema="\$2"; shift 2 ;;
        --exclude-filelist|--exclude-regexp) shift 2 ;;
        --force) shift ;;
        --restore-as-of) is_restore=1; restore_at="\$2"; shift 2 ;;
        *) break ;;
    esac
done
src="\$1"
dst="\$2"
if [[ -n "\$remote_schema" ]]; then
    if [[ "\$dst" == *"::"* ]]; then
        host="\${dst%%::*}"
        remote_path="\${dst#*::}"
        cmd="\${remote_schema//%s/\$host}"
        eval "\$cmd" >/dev/null
        echo "RESTORE|\$restore_at|\$src|\$remote_path" >> "$RESTORE_OPS_LOG"
        rm -rf "\$remote_path"
        cp -a "\$src" "\$remote_path"
    else
        host="\${src%%::*}"
        cmd="\${remote_schema//%s/\$host}"
        eval "\$cmd" >/dev/null
        echo "SAFETY_PULL|\$src|\$dst" >> "$RESTORE_OPS_LOG"
    fi
else
    cp -a "\$src" "\$dst"
fi
EOF
chmod +x "$MOCK_ENGINE_RDIFF"

run_engine_cli() {
    BACKUPS_DIR="$BACKUPS_DEST" \
    NODE_LOCK_DIR="$TMP_DIR" \
    SERVER_SSH_IDENTITY_FILE="$TMP_DIR/keys/server_ssh_key" \
    AGENT_KNOWN_HOSTS_DEST="$TMP_DIR/keys/agent_known_hosts" \
    AGENT_TARGETS="127.0.0.1" \
    AGENT_SSH_PORT="$TEST_PORT" \
    AGENT_SSH_USER="$CURR_USER" \
    AGENT_HOST_KEY_ALIAS="disasterman-agent" \
    RDIFF_BACKUP_BIN="$MOCK_ENGINE_RDIFF" \
    python3 "$REPO_ROOT/server/restore_engine.py" "$@"
}

# 10a. Live inventory over real SSH discovers node, named volumes, and can_hot_restore=true
inv_json="$(run_engine_cli inventory)"
python3 - "$inv_json" "$NAMED_VOL" "$NAMED_VOL_2" <<'PYEOF'
import json, sys
data = json.loads(sys.argv[1])
assert len(data["nodes"]) == 1, data
node = data["nodes"][0]
assert node["node_name"] == "worker-node-01"
assert node["online"] is True
assert node["can_hot_restore"] is True
live_names = [v["name"] for v in node["live_volumes"]]
assert sys.argv[2] in live_names and sys.argv[3] in live_names, live_names
assert "metadata.db" not in live_names
PYEOF
pass "Live SSH inventory discovers online Swarm node, hot-restore capability, and named volumes"

# 10b. Single-volume hot restore over live SSH with --at now --pre-backup pins timestamp before safety backup
restore_res_json="$(run_engine_cli restore-volume \
    --source-node worker-node-01 \
    --volume "$NAMED_VOL" \
    --at now \
    --target-node worker-node-01 \
    --target-volume "${NAMED_VOL}_restored" \
    --pre-backup)"
python3 - "$restore_res_json" <<'PYEOF'
import json, sys
res = json.loads(sys.argv[1])
assert res["ok"] is True, res
assert res["restore_as_of"] == "now", res
assert res["resolved_restore_as_of"] == "1700086400", res
assert res["pre_backup_performed"] is True, res
PYEOF
assert_eq "restored-pg-v1" "$(cat "$VOL_DIR/${NAMED_VOL}_restored/_data/live.txt")" "Single-volume hot restore must write historical data into target volume"
grep -q "^SAFETY_PULL|" "$RESTORE_OPS_LOG" || fail "Expected pre-restore safety pull backup when --pre-backup is set"
grep -q "^RESTORE|1700086400|" "$RESTORE_OPS_LOG" || fail "Expected --at now --pre-backup to pass pinned epoch 1700086400 to rdiff-backup"
rm -rf "$VOL_DIR/${NAMED_VOL}_restored"
pass "Single-volume hot restore over live SSH pins relative --at now before safety pre-backup and restores target volume"

# 10c. Full-node hot restore over live SSH restores all named volumes without corrupting metadata.db, backingFsBlockDev, or anonymous volumes
run_engine_cli restore-node \
    --source-node worker-node-01 \
    --at 1700000000 \
    --target-node worker-node-01 >/dev/null
assert_eq "restored-pg-v1" "$(cat "$VOL_DIR/$NAMED_VOL/_data/live.txt")" "Full-node restore must restore postgres_data"
assert_eq "restored-redis-v1" "$(cat "$VOL_DIR/$NAMED_VOL_2/_data/live.txt")" "Full-node restore must restore redis_data"
assert_eq "DOCKER-METADATA-DB" "$(cat "$VOL_DIR/metadata.db")" "Full-node restore must NOT overwrite Docker metadata.db"
assert_eq "DOCKER-BACKING-DEV" "$(cat "$VOL_DIR/backingFsBlockDev")" "Full-node restore must NOT overwrite Docker backingFsBlockDev"
assert_eq "anon-keep-me" "$(cat "$VOL_DIR/$ANON_VOL/_data/anon.txt")" "Full-node restore must NOT overwrite anonymous volumes"
pass "Full-node hot restore over live SSH restores all named volumes while preserving Docker internals and anonymous volumes"

# 10d. Mutual exclusion with pull_backups.sh node lock returns exit 75
rc=0
(
    exec 8>"$TMP_DIR/disasterman-node-worker-node-01.lock"
    flock -n 8
    run_engine_cli restore-volume --source-node worker-node-01 --volume "$NAMED_VOL" >/dev/null 2>&1
) || rc=$?
assert_eq "75" "$rc" "restore_engine.py must exit 75 when server node lock is held by backup"
pass "Per-node lock mutually excludes concurrent pull backups and hot restores"

# 10e. Read-only agent mode (ALLOW_HOT_RESTORE=false) refuses live SSH hot restore with exit 126
cp "$AGENT_ENV_FILE" "$TMP_DIR/agent-pull-orig.env"
cp "$RO_AGENT_ENV_FILE" "$AGENT_ENV_FILE"
rc=0
run_engine_cli restore-volume --source-node worker-node-01 --volume "$NAMED_VOL" >/dev/null 2>&1 || rc=$?
cp "$TMP_DIR/agent-pull-orig.env" "$AGENT_ENV_FILE"
assert_eq "126" "$rc" "Live SSH hot restore must be refused with exit 126 on read-only agent"
pass "Live SSH hot restore respects ALLOW_HOT_RESTORE=false read-only node protection"

# 10f. Downloadable archive CLI produces clean tar.gz excluding Docker internals and anonymous volumes
ARCHIVE_OUT="$TMP_DIR/worker-node-01.tar.gz"
run_engine_cli archive --node worker-node-01 --at 1700000000 --format tar.gz --output "$ARCHIVE_OUT" >/dev/null
archive_listing="$(tar -tzf "$ARCHIVE_OUT")"
grep -q "postgres_data/_data/live.txt" <<< "$archive_listing" || fail "Archive missing postgres_data"
if grep -qE "metadata\.db|backingFsBlockDev|$ANON_VOL" <<< "$archive_listing"; then
    fail "Archive must not include Docker internals or anonymous volumes: $archive_listing"
fi
pass "Downloadable archive CLI packages clean named volumes and strips Docker internals"

echo "=== 11. Custom web panel container integration & live startup checks ==="
if grep -qi 'pip install.*rdiffweb' "$REPO_ROOT/server/Dockerfile"; then
    fail "server/Dockerfile must no longer install rdiffweb"
fi
if [[ -f "$REPO_ROOT/server/rdw.conf.dist" ]]; then
    fail "server/rdw.conf.dist should be removed after replacing rdiffweb"
fi
grep -q 'http://127.0.0.1:8080/health' "$REPO_ROOT/server/Dockerfile" || fail "server/Dockerfile HEALTHCHECK must probe /health"
grep -q 'COPY server/web /opt/disasterman/web' "$REPO_ROOT/server/Dockerfile" || fail "server/Dockerfile must copy server/web into /opt/disasterman/web"
grep -q '/etc/rdiffweb' "$REPO_ROOT/server/Dockerfile" || fail "server/Dockerfile must keep /etc/rdiffweb volume compatibility"

WEB_PORT_TEST="$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')"
mkdir -p "$TMP_DIR/web_conf"
WEB_HOST="127.0.0.1" \
WEB_PORT="$WEB_PORT_TEST" \
RDIFFWEB_CONF_DIR="$TMP_DIR/web_conf" \
BACKUPS_DIR="$BACKUPS_DEST" \
NODE_LOCK_DIR="$TMP_DIR" \
ADMIN_USER="admin" \
DISASTERMAN_ADMIN_PASSWORD="StartupTestPassword123!" \
python3 "$REPO_ROOT/server/web/server.py" >"$TMP_DIR/web.log" 2>&1 &
WEB_TEST_PID=$!

web_ready=0
for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${WEB_PORT_TEST}/health" >/dev/null 2>&1; then
        web_ready=1
        break
    fi
    sleep 0.1
done
assert_eq "1" "$web_ready" "Custom web panel did not become ready on /health: $(cat "$TMP_DIR/web.log")"
curl -fsS "http://127.0.0.1:${WEB_PORT_TEST}/login/" | grep -q "DisasterMan" || fail "Web panel /login/ did not render DisasterMan UI"
[[ -s "$TMP_DIR/web_conf/disasterman.db" ]] || fail "Web panel must persist SQLite database in RDIFFWEB_CONF_DIR"
kill "$WEB_TEST_PID" 2>/dev/null || true
wait "$WEB_TEST_PID" 2>/dev/null || true
WEB_TEST_PID=""
pass "Custom web panel starts cleanly, serves /health and /login/, and persists SQLite DB in /etc/rdiffweb"

echo "ALL TESTS PASSED!"

#!/bin/bash
set -euo pipefail

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export PATH="$scratch:$PATH" MOCK_DIR="$scratch"
export RESTAGE_CONFIG="$scratch/vms.conf"
export RESTAGE_LOCK_DIR="$scratch"
printf '%s\n' 'Defender 104 10.10.20.101 hacker agent' 'RedEdr 121 10.10.20.121 hacker rededr,agent' > "$RESTAGE_CONFIG"

cat > "$scratch/qm" <<'EOF'
#!/bin/bash
set -eu
echo "$1 $2 ${3:-}" >> "$MOCK_DIR/events"
case $1 in
    status) printf 'status: %s\n' "$(cat "$MOCK_DIR/state" 2>/dev/null || echo stopped)" ;;
    start) echo running > "$MOCK_DIR/state" ;;
    stop) echo stopped > "$MOCK_DIR/state" ;;
    rollback) rm -f "$MOCK_DIR/rebooted" ;;
    snapshot) if [[ ${FAIL_LATEST:-0} == 1 && $3 == latest ]]; then exit 1; fi ;;
esac
EOF

cat > "$scratch/ssh" <<'EOF'
#!/bin/bash
set -eu
command=$(printf '%s' "${@: -1}" | awk '{print $NF}' | base64 -d | iconv -f UTF-16LE -t UTF-8)
case "$command" in
    *LastBootUpTime*)
        if [[ -f $MOCK_DIR/rebooted ]]; then echo 200; else echo 100; fi ;;
    *Register-ScheduledTask*Start-ScheduledTask*)
        IFS= read -r worker
        grep -q 'Microsoft.Update.Session' <<< "$(base64 -d <<< "$worker")"
        echo 'start-task' >> "$MOCK_DIR/events" ;;
    *status.txt*)
        if [[ ${FAIL_UPDATE:-0} == 1 ]]; then
            echo 'error: mocked update failure'
        elif [[ -f $MOCK_DIR/rebooted ]]; then
            echo clean
            echo 'clean-scan' >> "$MOCK_DIR/events"
        else
            echo reboot
        fi ;;
    *Unregister-ScheduledTask*) ;;
    *'shutdown.exe /r'*)
        touch "$MOCK_DIR/rebooted"
        echo reboot >> "$MOCK_DIR/events" ;;
    *'shutdown.exe /s'*) echo stopped > "$MOCK_DIR/state" ;;
    *update_rededr.ps1*) echo rededr >> "$MOCK_DIR/events" ;;
    *update_detonatoragent.ps1*) echo agent >> "$MOCK_DIR/events" ;;
    *) exit 1 ;;
esac
EOF

chmod +x "$scratch/qm" "$scratch/ssh"
script="$root/scripts/proxmox/detonator_restage.sh"

if "$script" 104 10.10.20.121 > "$scratch/output" 2>&1; then exit 1; fi
[[ ! -e $scratch/events ]]

if FAIL_UPDATE=1 "$script" Defender > "$scratch/output" 2>&1; then exit 1; fi
grep -q 'mocked update failure' "$scratch/output"
! grep -q '^delsnapshot ' "$scratch/events" || exit 1

: > "$scratch/events"
if FAIL_LATEST=1 "$script" 104 10.10.20.101 > "$scratch/output" 2>&1; then exit 1; fi
grep -q '^snapshot 104 restage_' "$scratch/events"
grep -q '^delsnapshot 104 latest$' "$scratch/events"
! grep -q '^delsnapshot 104 restage_' "$scratch/events" || exit 1

: > "$scratch/events"
"$script" --all > "$scratch/output" 2>&1 || { cat "$scratch/output"; exit 1; }
grep -E '^(rollback |reboot$|clean-scan$|rededr$|agent$|snapshot .* latest$)' "$scratch/events" | diff -u - <(cat <<'EOF'
rollback 104 latest
reboot
clean-scan
agent
snapshot 104 latest
rollback 121 latest
reboot
clean-scan
rededr
agent
snapshot 121 latest
EOF
)
echo 'Proxmox restage mock tests passed'
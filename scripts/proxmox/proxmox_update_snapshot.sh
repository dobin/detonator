#!/bin/bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
inventory=${RESTAGE_CONFIG:-$script_dir/vms.conf}
lock_dir=${RESTAGE_LOCK_DIR:-/run}
snapshot=latest

usage() {
    echo "Usage: $0 <name|VMID|--all> | <VMID> <VM_HOST>"
    echo "Inventory: $inventory (override with RESTAGE_CONFIG)"
}

fail() { echo "${vmid:+VM $vmid: }$*" >&2; exit 1; }
log() { printf '[VM %s] %s\n' "$vmid" "$*"; }

declare -a ids=()
declare -A names=() hosts=() users=() components=() by_name=()
vmid=

load_inventory() {
    local line name id host user updates extra
    [[ -r $inventory ]] || fail "Cannot read $inventory"
    while IFS= read -r line || [[ -n $line ]]; do
        read -r name id host user updates extra <<< "${line%%#*}"
        [[ -n $name ]] || continue
        [[ $name =~ ^[a-zA-Z][a-zA-Z0-9_-]*$ && $id =~ ^[1-9][0-9]{2,8}$ &&
           $host =~ ^[a-zA-Z0-9][a-zA-Z0-9.:-]*$ && $user =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ &&
           $updates =~ ^(agent|rededr|rededr,agent|agent,rededr)$ && -z $extra ]] ||
            fail "Invalid inventory row: $line"
        name=${name,,}
        [[ ! ${by_name[$name]+set} && ! ${hosts[$id]+set} ]] || fail "Duplicate VM name or ID: $line"
        ids+=("$id")
        names[$id]=$name hosts[$id]=$host users[$id]=$user components[$id]=$updates by_name[$name]=$id
    done < "$inventory"
    ((${#ids[@]})) || fail "Inventory is empty: $inventory"
}

state_is() { [[ $(qm status "$vmid") == "status: $1" ]]; }

wait_for() {
    local deadline=$((SECONDS + $1)) description=$2
    shift 2
    until "$@"; do
        ((SECONDS < deadline)) || fail "Timed out waiting for $description"
        sleep 5
    done
}

# Encode the command so neither the Unix shell nor the Windows SSH shell
# has to interpret its PowerShell quoting. stdin is available for data.
guest() {
    local limit=$1 body=$2 encoded
    local policy=${3:-}
    encoded=$(printf '%s' "\$ErrorActionPreference = 'Stop'; try { $body } catch { [Console]::Error.WriteLine(\$_); exit 1 }" |
        iconv -f UTF-8 -t UTF-16LE | base64 -w0)
    timeout "$limit" ssh -o BatchMode=yes -o ConnectTimeout=5 -o ServerAliveInterval=10 \
        -o ServerAliveCountMax=3 -o StrictHostKeyChecking=yes -l "$ssh_user" -- "$vm_host" \
        "powershell.exe -NoProfile -NonInteractive $policy -EncodedCommand $encoded"
}

boot_id() {
    guest 20 '(Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().Ticks' </dev/null | tr -d '\r'
}

booted() {
    local boot
    boot=$(boot_id 2>/dev/null) && [[ $boot =~ ^[0-9]+$ && $boot != "$1" ]]
}

windows_update() {
    local pass nonce task path before result deadline worker
    worker=$(base64 -w0 "$script_dir/windows_update_worker.ps1")
    for pass in {1..10}; do
        nonce=$(< /proc/sys/kernel/random/uuid)
        task="Detonator-WindowsUpdate-$nonce"
        # The SYSTEM task must not load code from a user-writable directory.
        path="Join-Path \$env:ProgramFiles '$task'"

        log "Windows Update pass $pass (guest task: $task)"
        guest 60 "
            \$dir = $path
            New-Item -ItemType Directory -Path \$dir | Out-Null
            \$script = Join-Path \$dir 'update.ps1'
            [IO.File]::WriteAllBytes(\$script, [Convert]::FromBase64String([Console]::ReadLine()))
            \$action = New-ScheduledTaskAction -Execute powershell.exe -Argument ('-NoProfile -NonInteractive -ExecutionPolicy Bypass -File \"' + \$script + '\"')
            \$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Hours 2)
            Register-ScheduledTask -TaskName '$task' -Action \$action -Settings \$settings -User SYSTEM -RunLevel Highest | Out-Null
            Start-ScheduledTask -TaskName '$task'
        " <<< "$worker" || fail "Could not start Windows Update task $task"

        deadline=$((SECONDS + 7200))
        while true; do
            result=$(guest 20 "
                \$status = Join-Path ($path) 'status.txt'
                if (Test-Path -LiteralPath \$status) {
                    Get-Content -LiteralPath \$status
                } else { 'running' }
            " </dev/null | tr -d '\r') || fail "Lost contact with Windows Update task $task"
            case "$result" in
                clean|reboot) break ;;
                running) ;;
                *) fail "Windows Update task $task: $result" ;;
            esac
            ((SECONDS < deadline)) || fail "Windows Update task $task timed out"
            sleep 15
        done

        guest 60 "
            Unregister-ScheduledTask -TaskName '$task' -Confirm:\$false
            Remove-Item -LiteralPath ($path) -Recurse -Force
        " </dev/null || fail "Could not remove completed task $task"

        if [[ $result == clean ]]; then
            log "Windows Update reports no applicable updates or pending update reboot."
            return 0
        fi

        before=$(boot_id) || fail 'Could not read Windows boot time'
        [[ $before =~ ^[0-9]+$ ]] || fail 'Invalid Windows boot time'
        log 'Rebooting Windows and waiting for a new boot before rescanning'
        guest 30 'shutdown.exe /r /t 10; exit $LASTEXITCODE' </dev/null || fail 'Could not schedule reboot'
        wait_for 600 'Windows to reboot and accept SSH' booted "$before"
    done
    fail 'Windows Update did not converge after 10 passes'
}

update_components() {
    local component filename
    local -a selected
    IFS=, read -r -a selected <<< "$updates"
    for component in "${selected[@]}"; do
        case "$component" in
            rededr) filename=update_rededr.ps1 ;;
            agent) filename=update_detonatoragent.ps1 ;;
        esac
        log "Running $filename on the SSH user's desktop"
        guest 900 "& (Join-Path \$env:USERPROFILE 'Desktop\\$filename')" '-ExecutionPolicy Bypass' </dev/null || fail "$filename failed"
    done
}

restage() (
    vmid=$1 vm_host=$2 ssh_user=$3 updates=$4
    local candidate state
    candidate="restage_$(date -u +%Y%m%d_%H%M%S)_$$"
    trap 'rc=$?; if ((rc != 0)); then echo "VM $vmid: restage failed; inspect VM state and snapshots before retrying (recovery snapshot, if created: $candidate)." >&2; fi' EXIT
    exec 9>"$lock_dir/detonator-restage-$vmid.lock" || fail 'Cannot open VM lock'
    flock -n 9 || fail 'Another restage is in progress for this VM'

    log "Stopping and rolling back to '$snapshot'"
    state=$(qm status "$vmid")
    if [[ $state != 'status: stopped' ]]; then
        qm stop "$vmid"
        wait_for 300 'VM to stop' state_is stopped
    fi
    qm rollback "$vmid" "$snapshot"
    qm start "$vmid"
    wait_for 600 'Windows to accept SSH (check the pinned host key and admin login)' booted ''
    windows_update
    update_components

    log 'Shutting down Windows'
    guest 30 'shutdown.exe /s /t 10; exit $LASTEXITCODE' </dev/null || fail 'Could not schedule shutdown'
    wait_for 600 'VM to stop' state_is stopped

    # Proxmox does not support renaming snapshots. Keep a verified candidate
    # until latest has been recreated; never discard both recovery points.
    log "Creating recovery snapshot '$candidate' before replacing '$snapshot'"
    qm snapshot "$vmid" "$candidate" --description "Restage recovery point for $snapshot"
    qm delsnapshot "$vmid" "$snapshot"
    qm snapshot "$vmid" "$snapshot" --description "Updated on $(date -u)"
    qm delsnapshot "$vmid" "$candidate"
    qm start "$vmid"
    wait_for 300 'VM to start' state_is running
    log 'Restage complete'
)

case ${1:-} in
    -h|--help) usage; exit 0 ;;
esac
if (($# < 1 || $# > 2)); then usage >&2; exit 2; fi

load_inventory
selection=${1,,}
if (($# == 2)); then
    [[ $1 =~ ^[1-9][0-9]{2,8}$ && $2 =~ ^[a-zA-Z0-9][a-zA-Z0-9.:-]*$ ]] || fail 'Invalid VMID or host'
    if [[ ${hosts[$1]:-} != "$2" ]]; then
        fail "VMID and host must match an inventory entry in $inventory"
    fi
    selected_ids=("$1")
elif [[ $selection == --all ]]; then
    selected_ids=("${ids[@]}")
else
    [[ $selection =~ ^[a-z0-9_-]+$ ]] || fail "Invalid VM selector: $1"
    id=${by_name[$selection]:-$selection}
    [[ ${hosts[$id]+set} ]] || fail "Unknown VM: $1"
    selected_ids=("$id")
fi

for id in "${selected_ids[@]}"; do
    printf 'Restaging %s (%s, %s)\n' "${names[$id]}" "$id" "${hosts[$id]}"
    restage "$id" "${hosts[$id]}" "${users[$id]}" "${components[$id]}"
done
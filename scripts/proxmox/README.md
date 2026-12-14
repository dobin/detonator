# Proxmox Setup Scripts



[detonator_restage.sh](scripts/proxmox/detonator_restage.sh) updates Windows VMs and refreshes their `latest` snapshots. Run it as root on the Proxmox host, not inside the Detonator container. Pause Detonator jobs for the VMs first; restaging stops them and discards changes made after `latest`.

Edit [vms.conf](scripts/proxmox/vms.conf) to set SSH hosts, users, and component updaters. The SSH account must be a Windows administrator with key-based login, and the Windows host keys must already be trusted by root on Proxmox. The guest must have access to its configured Windows Update source. Set `RESTAGE_CONFIG` to use another inventory.

From `scripts/proxmox`, use `./detonator_restage.sh Defender` or `./detonator_restage.sh 104` for one VM, or `./detonator_restage.sh --all` for the full inventory in order. The old `104 10.10.20.101` form also works when it matches the inventory. `--all` stops at the first failure.

Restaging rolls back to `latest`, installs applicable, non-hidden Windows updates from the configured source, and rescans after each required reboot. Once the scan is clean, it runs the configured component scripts from the SSH user's desktop, shuts down the guest, refreshes `latest`, and starts the guest again. On update failure it leaves `latest` untouched. If snapshot replacement is interrupted after deleting `latest`, the logged `restage_*` snapshot is the recovery point.


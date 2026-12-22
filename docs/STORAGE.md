# Putting development data on a separate volume

On mutable Linux with one trusted appliance owner, run `grave storage plan`
or, before installing, `python3 libexec/storage-layout.py plan`. It shows the
disk layout and lists separate writable local data mounts by free space.
Fresh raises also show this inventory by default. Discovery changes nothing.
The installer never partitions, formats or chooses a disk for you.

## Choose a destination

Use an existing, root-controlled, permanent ext4, XFS or Btrfs mount such
as `/mnt/devdata`. It needs a separate filesystem UUID, a matching required
boot mount in `/etc/fstab`, executable files, and space for the copy plus
2 GiB. Leave extra headroom for snapshots and future backups. Avoid system
paths, symlinks, nested mounts, whitespace and subvolumes inside the source
trees. The destination must have no previous `gravedecay-data` directory.
Use a dedicated data mount, away from Docker's own storage directory.

| Scope | Paths kept in place with bind mounts |
| --- | --- |
| Tools only | Owner's `~/.t3/runtime`, `~/.local/lib/node_modules`, `~/.cache` and `~/.npm` |
| Full (default when a volume is specified) | All of the above plus `agents`, `diggers` and `backups` under the appliance root |

This includes the owner's entire cache and npm directories, which can contain
unrelated data and credentials. Treat the volume as private. Repositories,
configuration, system-wide npm packages, custom backup paths and Docker
storage stay where they are.

When any of the three state directories is on Btrfs, full migration requires
a Btrfs destination with its own Snapper configuration for the exact mount,
timeline creation enabled, a snapshots directory and an active timeline timer.
The original snapshots do not follow a bind mount. Confirm the destination's
retention and test a restore there. Snapshot histories are now independent.
An ext4 data partition beside a Btrfs system can take **tools only**. These
tools and caches leave the original snapshot policy. Plan a protected volume
if agent state accounts for most of the space.

## Fresh installation

From a trusted checkout with a system Python 3.8 or newer, choose one command.

```sh
./raise.sh --profile generic --user grave --storage /mnt/devdata
./raise.sh --profile generic --user grave --storage /cont --tools-only
```

Without `--storage`, the existing layout is preserved. Re-raises check managed
mounts before creating directories. Multiple owners, immutable hosts and
already redirected source trees are outside this workflow.

## Existing appliance

1. Upgrade the CLI and units with an ordinary raise first. Verify an off-box
   backup of **all** affected paths, including tool directories, logins and
   uncommitted files. The normal appliance backup covers a subset.
2. Use independent administrator SSH or a console during a maintenance window.
   Finish agent jobs and close T3 sessions, tmux servers and other writers.
   Stop running diggers and record their units for manual restart. The helper
   checks for common active jobs and processes, but cannot detect every writer.
   It pauses active T3, dashboard, scheduler, Discord and backup/digest timers
   and requests their restart on exit. Do not run from a session they host.
3. Install rsync and use a trusted checkout. Substitute the system interpreter
   (for example `/usr/bin/python3.11` on Leap), mount and root as needed.

```sh
sudo /usr/bin/python3 -I libexec/storage-layout.py migrate /mnt/devdata --root /srv/dev
```

Append `--tools-only` for tools alone. By default, originals remain hidden
under the mounts, so the move redirects future growth **without reclaiming
existing space**. To reclaim space during the initial move, append `--release`
only after verifying a separate backup and ensuring nobody can write to the
old paths. It rechecks the old trees by checksum through open descriptors
after the mount and fstab switch, then removes their contents. Rerunning the
command cannot release retained originals. Snapshots may still hold blocks.

4. Check `grave storage check`, `grave doctor`, `df -h` and a new backup.
   Restart manually stopped services. Confirm the same checks after a planned
   reboot with console access. Data mounts are required at boot. An absent
   device may require recovery from the console.

## Recovery and reversal

The helper uses rsync with hard links, ACLs, xattrs and numeric IDs. It checks
the result with a checksum dry run, binds the new trees, checks live filesystem
and bind identities and verifies a temporary fstab before replacing the original.
The root-only destination directory contains `fstab.before` for comparison.
Preserve unrelated fstab edits.

* On a handled failure before replacement, the helper attempts to undo its
  mounts. A partial destination is left for inspection. Never merge over it.
  After interruption, compare `findmnt` with the marked block in `/etc/fstab`
  before starting writers. If the block is absent and no new writes occurred,
  unmount any remaining new binds and verify the originals. Move the unused
  destination aside before a retry.
* Once the block is installed, treat the new trees as authoritative even if
  cleanup or service restart failed. Check the volume UUID and each source
  and target before remounting. Run `sudo systemctl daemon-reload`, then
  `grave storage check`. Check services manually after an interrupted run.
* To reverse, stop all writers and timers again and take a fresh backup.
  Ensure the original filesystems have enough space. Record the source and
  target of every marked entry. Unmount just those binds, keeping the data
  volume mounted. Synchronize **from each data volume directory back to its
  original path** as root with `rsync -aHAXS --numeric-ids` and trailing
  slashes. Inspect obsolete files separately. Verify each pair with a
  checksum dry run including `--delete --itemize-changes` before proceeding.
  Never assume hidden originals are current. Remove only the block from
  `# BEGIN gravedecay storage` through `# END gravedecay storage`, verify
  with `findmnt --verify`, reload systemd and restart the recorded services.
  Keep the separate copy until verification is complete. Reverse managed
  mounts before uninstalling or purging.

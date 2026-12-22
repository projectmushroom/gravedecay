"""Unprivileged Linux storage probes shared by doctor, the timer and backups."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

GIB = 1024**3
PARTIAL = re.compile(r"\.incomplete-([0-9]{8}-[0-9]{6})\.[a-zA-Z0-9]{6}")


def pressure(used, total, warn, critical):
    if total <= 0:
        return "fail", 100
    pct = (100 * used + total - 1) // total
    return ("fail" if pct >= critical else "warn" if pct >= warn else "ok", pct)


def metadata(path, sysfs=Path("/sys/fs/btrfs")):
    # sysfs is per filesystem, including all subvolumes on the device.
    if not sysfs.exists():
        return None
    fields = subprocess.check_output(
        ["findmnt", "-nro", "FSTYPE,UUID", "-T", str(path)], text=True, timeout=5
    ).split()
    if fields and fields[0] == "btrfs":
        if len(fields) != 2 or not re.fullmatch(r"[0-9a-fA-F-]{36}", fields[1]):
            raise ValueError("Btrfs UUID unavailable")
        base = sysfs / fields[1] / "allocation/metadata"
        return (int((base / "bytes_used").read_text()), int((base / "total_bytes").read_text()))
    return None


def previous_size(backups):
    try:
        stamp = (backups / ".last-backup").read_text().strip()
        if re.fullmatch(r"[0-9]{8}-[0-9]{6}", stamp):
            manifest = json.loads((backups / stamp / "manifest.json").read_text())
            return sum(int(item["size"]) for item in manifest["artifacts"].values())
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # Doctor reports inventory problems. Allow a replacement backup.
    return 0


def mounted(path):
    # ismount alone misses same-filesystem bind mounts.
    return os.path.ismount(path) or subprocess.run(
        ["findmnt", "-n", "--mountpoint", str(path)], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=5).returncode == 0


def findings(args):
    if not 0 < args.warn < args.critical <= 100:
        raise ValueError("invalid DISK_WARN_PCT / DISK_CRIT_PCT")
    for mount in args.mounts:
        if not mount.is_absolute() or mount.is_symlink() or not mounted(mount):
            yield "fail", f"missing required mount: {mount}"
    if args.action == "mounts":
        return
    seen = set()
    root = args.root
    paths = [Path("/"), root, args.backups, Path.home(), root / "agents",
             root / "diggers", root / "worktrees", root / "repos", *args.mounts]
    for path in paths:
        if not path.exists():
            if path in (root, args.backups):
                yield "fail", f"missing storage directory: {path}"
            continue
        device = path.stat().st_dev
        if device in seen:
            continue
        seen.add(device)
        fs = os.statvfs(path)
        used = fs.f_blocks - fs.f_bfree
        level, pct = pressure(used, used + fs.f_bavail, args.warn, args.critical)
        yield level, f"disk {path}: {pct}% used, {fs.f_bavail*fs.f_frsize/GIB:.2f} GiB available"
        if fs.f_files:
            level, pct = pressure(fs.f_files - fs.f_favail, fs.f_files, args.warn, args.critical)
            if level != "ok":
                yield level, f"inodes {path}: {pct}% used"
        try:
            pool = metadata(path)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            yield "warn", f"metadata probe {path}: {exc}"
        else:
            if pool and pool[1]:
                level, pct = pressure(*pool, 75, 90)
                yield level, f"Btrfs metadata {path}: {pct}% used"
    if args.backups.is_dir():
        disk = shutil.disk_usage(args.backups)
        # Scale the floor down for small hosts and up as real backups grow.
        minimum = min(5*GIB, disk.total//10) + 2*previous_size(args.backups)
        if disk.free < minimum:
            yield "fail", f"backup space: need {minimum/GIB:.2f} GiB, have {disk.free/GIB:.2f} GiB"


def prune(backups, stamp, days):
    """Called only after publication, while grave holds the backup lock."""
    if days == 0:
        return
    if days < 0 or not re.fullmatch(r"[0-9]{8}-[0-9]{6}", stamp):
        raise ValueError("invalid retention or timestamp")
    cutoff = time.time() - days * 86400
    candidates = []
    for path in backups.iterdir():
        match = PARTIAL.fullmatch(path.name)
        if (match and match[1] < stamp and not path.is_symlink() and path.is_dir()
                and not mounted(path) and path.stat().st_mtime < cutoff):
            candidates.append(path)
    if candidates:
        subprocess.run([sys.executable, str(Path(__file__).with_name("backup-integrity.py")),
                        "verify", str(backups / stamp)], check=True)
        for path in candidates:
            try:
                shutil.rmtree(path)
            except OSError as exc:
                print(f"could not prune {path.name}: {exc}", file=sys.stderr)
            else:
                print(f"pruned incomplete backup {path.name}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["report", "preflight", "mounts", "prune"])
    parser.add_argument("root", type=Path)
    parser.add_argument("backups", type=Path)
    parser.add_argument("warn", type=int)
    parser.add_argument("critical", type=int)
    parser.add_argument("mounts", nargs="*", type=Path)
    parser.add_argument("--published")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    if args.action == "prune":
        prune(args.backups, args.published or "", args.days)
        return 0
    failed = False
    for level, message in findings(args):
        print(f"{level}\t{message}")
        failed |= level == "fail"
    return int(failed and args.action != "report")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        sys.exit(f"storage check failed: {error}")

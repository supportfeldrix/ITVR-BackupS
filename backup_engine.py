"""Backup engine: copy / mirror folders with optional verification and versioning."""
import fnmatch
import hashlib
import os
import re
import shutil
from datetime import datetime

MARKER = ".itvr_backup_marker"
VERSIONS_DIR = ".itvr_versions"
VERSION_RE = re.compile(r"^\d{8}_\d{6}$")  # names of folders inside .itvr_versions
MAX_LOG_LINES = 2000
MTIME_TOLERANCE = 2  # seconds (FAT/network shares round mtimes)


class BackupError(Exception):
    pass


def is_absolute(p):
    """True for normal absolute paths and Windows UNC paths (\\\\server\\share, even the bare share root)."""
    if os.path.isabs(p):
        return True
    return os.name == "nt" and p.startswith("\\\\") and len(p.strip("\\").split("\\")) >= 2


def _real(p):
    # normcase: Windows paths are case-insensitive, so C:\Data and c:\data must compare equal
    return os.path.normcase(os.path.realpath(os.path.abspath(p)))


def _is_inside(child, parent):
    child, parent = _real(child), _real(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def validate_paths(source, destination):
    """Raise BackupError for unsafe source/destination combinations."""
    if not source or not destination:
        raise BackupError("Source and destination are required")
    if not is_absolute(source) or not is_absolute(destination):
        raise BackupError("Source and destination must be absolute paths")
    if _is_inside(destination, source) or _is_inside(source, destination):
        raise BackupError("Source and destination must not contain each other")
    if _real(destination) in (_real(os.sep), _real(os.path.expanduser("~"))):
        raise BackupError("Destination cannot be a root or home folder")


def _has_backup_files(dest):
    return any(f != MARKER and not f.endswith(".itvr_tmp")
               for root, dirs, files in os.walk(dest) for f in files)


def prune_versions(dest, days, log=None):
    """Delete archived-version folders older than `days`. Returns the number removed. days<=0 keeps all."""
    vroot = os.path.join(dest, VERSIONS_DIR)
    if days <= 0 or not os.path.isdir(vroot):
        return 0
    cutoff = datetime.now().timestamp() - days * 86400
    removed = 0
    for name in os.listdir(vroot):
        path = os.path.join(vroot, name)
        if not VERSION_RE.match(name) or not os.path.isdir(path) or os.path.islink(path):
            continue  # never touch anything we did not create
        try:
            if datetime.strptime(name, "%Y%m%d_%H%M%S").timestamp() < cutoff:
                shutil.rmtree(path)
                removed += 1
                if log:
                    log(f"PRUNED old versions from {name}")
        except (ValueError, OSError) as e:
            if log:
                log(f"could not prune {name}: {e}")
    try:
        os.rmdir(vroot)  # only succeeds when empty
    except OSError:
        pass
    return removed


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _excluded(rel, name, patterns):
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p) for p in patterns)


def _needs_copy(src, dst):
    try:
        d = os.stat(dst)
    except FileNotFoundError:
        return True
    s = os.stat(src)
    return s.st_size != d.st_size or abs(s.st_mtime - d.st_mtime) > MTIME_TOLERANCE


def run_backup(job, stop_cb=None):
    """Execute a job (dict). Returns stats dict. Raises BackupError on fatal problems."""
    source, dest = job["source"], job["destination"]
    mode = job["mode"]  # copy | mirror
    verify = bool(job.get("verify"))
    keep_versions = bool(job.get("keep_versions"))
    patterns = [p.strip() for p in (job.get("excludes") or "").splitlines() if p.strip()]

    stats = {"copied": 0, "skipped": 0, "deleted": 0, "bytes": 0, "errors": 0, "log": []}

    def log(msg):
        if len(stats["log"]) < MAX_LOG_LINES:
            stats["log"].append(f"{datetime.now():%H:%M:%S} {msg}")

    validate_paths(source, dest)
    if not os.path.isdir(source):
        raise BackupError(f"Source folder not found or unreachable: {source}")
    os.makedirs(dest, exist_ok=True)

    marker_path = os.path.join(dest, MARKER)
    has_marker = os.path.exists(marker_path)
    if mode == "mirror" and not has_marker and os.listdir(dest):
        raise BackupError(
            "Mirror mode refuses to run on a non-empty destination this app did not create. "
            "Use an empty folder, or run once in Copy mode first."
        )
    if not has_marker:
        with open(marker_path, "w") as f:
            f.write("Managed by ITVR Backups\n")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    seen = set()
    files_seen = 0
    walk_failed = []  # folders that could not be listed (permissions, network drop, ...)

    def on_walk_error(err):
        walk_failed.append(err.filename)
        stats["errors"] += 1
        log(f"ERROR cannot read folder {err.filename}: {err.strerror or err}")

    def archive(dst_path, rel):
        vdir = os.path.join(dest, VERSIONS_DIR, stamp, os.path.dirname(rel))
        os.makedirs(vdir, exist_ok=True)
        shutil.move(dst_path, os.path.join(vdir, os.path.basename(rel)))

    # ---- copy phase
    for root, dirs, files in os.walk(source, followlinks=False, onerror=on_walk_error):
        if stop_cb and stop_cb():
            raise BackupError("Stopped by admin")
        rel_root = os.path.relpath(root, source)
        rel_root = "" if rel_root == "." else rel_root
        dirs[:] = [d for d in dirs if not _excluded(os.path.join(rel_root, d), d, patterns)]
        for d in dirs:
            seen.add(os.path.join(rel_root, d))
            os.makedirs(os.path.join(dest, rel_root, d), exist_ok=True)
        for name in files:
            rel = os.path.join(rel_root, name)
            if _excluded(rel, name, patterns):
                continue
            seen.add(rel)
            files_seen += 1
            src_f, dst_f = os.path.join(source, rel), os.path.join(dest, rel)
            if os.path.islink(src_f):
                continue
            try:
                if not _needs_copy(src_f, dst_f):
                    stats["skipped"] += 1
                    continue
                if os.path.exists(dst_f) and keep_versions:
                    archive(dst_f, rel)
                os.makedirs(os.path.dirname(dst_f), exist_ok=True)
                tmp = dst_f + ".itvr_tmp"
                shutil.copy2(src_f, tmp)
                if verify and _sha256(src_f) != _sha256(tmp):
                    os.remove(tmp)
                    raise BackupError("checksum mismatch after copy")
                os.replace(tmp, dst_f)
                stats["copied"] += 1
                stats["bytes"] += os.path.getsize(dst_f)
                log(f"COPIED {rel}")
            except Exception as e:  # keep going; record per-file errors
                stats["errors"] += 1
                log(f"ERROR {rel}: {e}")

    # ---- mirror phase (remove files no longer in source)
    if mode == "mirror" and walk_failed:
        # An unreadable folder looks empty. Deleting "missing" files now would destroy good backups.
        log(f"SKIPPED deleting from backup: {len(walk_failed)} source folder(s) could not be read")
    elif mode == "mirror" and files_seen == 0 and not keep_versions and _has_backup_files(dest):
        raise BackupError(
            "The source folder contains no files, so mirroring would delete everything from the backup. "
            "This often means a network share is offline or empty. Nothing was deleted. If this is "
            "intended, turn on 'keep previous versions' or clear the backup folder yourself.")
    elif mode == "mirror":
        for root, dirs, files in os.walk(dest, topdown=False):
            rel_root = os.path.relpath(root, dest)
            rel_root = "" if rel_root == "." else rel_root
            if rel_root.split(os.sep)[0] == VERSIONS_DIR:
                continue
            for name in files:
                rel = os.path.join(rel_root, name)
                if rel == MARKER or rel in seen or name.endswith(".itvr_tmp"):
                    continue
                try:
                    p = os.path.join(dest, rel)
                    if keep_versions:
                        archive(p, rel)
                    else:
                        os.remove(p)
                    stats["deleted"] += 1
                    log(f"DELETED {rel}")
                except Exception as e:
                    stats["errors"] += 1
                    log(f"ERROR deleting {rel}: {e}")
            if rel_root and rel_root not in seen:
                try:
                    os.rmdir(root)  # only succeeds when empty
                except OSError:
                    pass

    # ---- retention: drop archived versions older than the configured number of days
    try:
        n = prune_versions(dest, int(job.get("version_retention_days") or 0), log)
        if n:
            log(f"Removed {n} old version set(s)")
    except Exception as e:  # housekeeping must never fail the backup
        log(f"version cleanup skipped: {e}")

    log(
        f"Done: {stats['copied']} copied, {stats['skipped']} unchanged, "
        f"{stats['deleted']} deleted, {stats['errors']} errors"
    )
    return stats

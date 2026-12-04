"""Browse a backup and restore files from it (current copy or an archived version)."""
import os
import shutil
from datetime import datetime

from backup_engine import (MARKER, MAX_LOG_LINES, VERSION_RE, VERSIONS_DIR, BackupError, _is_inside,
                           _real, _sha256, is_absolute)

MAX_LIST = 2000
POLICIES = ("skip", "overwrite", "rename")


def _hidden(name, at_root):
    return name.endswith(".itvr_tmp") or name.endswith(".itvr_restore_tmp") or (
        at_root and name in (MARKER, VERSIONS_DIR))


def safe_parts(rel):
    """Split a client-supplied relative path into safe components. Rejects traversal."""
    parts = [p for p in str(rel or "").replace("\\", "/").split("/") if p not in ("", ".")]
    for p in parts:
        if p == ".." or "\x00" in p or (os.name == "nt" and (":" in p or p.endswith((" ", ".")))):
            raise BackupError("Invalid path")
    return parts


def base_dir(dest, version):
    if not version:
        return dest
    if not VERSION_RE.match(str(version)):
        raise BackupError("Invalid version")
    return os.path.join(dest, VERSIONS_DIR, version)


def resolve_in(base, rel):
    """Absolute path of `rel` inside `base`, guaranteed (after symlink resolution) not to escape it."""
    parts = safe_parts(rel)
    path = os.path.join(base, *parts) if parts else base
    rb, rp = _real(base), _real(path)
    if rp != rb and not rp.startswith(rb.rstrip(os.sep) + os.sep):
        raise BackupError("Invalid path")
    return path, parts


def list_versions(dest):
    vroot = os.path.join(dest, VERSIONS_DIR)
    out = []
    if os.path.isdir(vroot):
        for name in sorted(os.listdir(vroot), reverse=True):
            if VERSION_RE.match(name) and os.path.isdir(os.path.join(vroot, name)):
                when = datetime.strptime(name, "%Y%m%d_%H%M%S")
                out.append({"id": name, "label": when.strftime("%Y-%m-%d %H:%M:%S")})
    return out


def list_dir(dest, version, rel):
    if not os.path.isdir(dest):
        raise BackupError(f"Backup folder not found or unreachable: {dest}")
    base = base_dir(dest, version)
    path, parts = resolve_in(base, rel)
    if not os.path.isdir(path):
        raise BackupError("Folder not found in this backup")
    entries = []
    try:
        for e in os.scandir(path):
            if _hidden(e.name, at_root=(not parts and not version)):
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append({"name": e.name, "is_dir": is_dir, "size": 0 if is_dir else st.st_size,
                            "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")})
    except OSError as e:
        raise BackupError(f"Cannot read backup folder: {e.strerror or e}")
    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return {"entries": entries[:MAX_LIST], "truncated": len(entries) > MAX_LIST, "path": "/".join(parts)}


def _renamed(path, stamp):
    root, ext = os.path.splitext(path)
    cand, n = f"{root}.restored-{stamp}{ext}", 1
    while os.path.exists(cand):
        n += 1
        cand = f"{root}.restored-{stamp}-{n}{ext}"
    return cand


def prepare(job, items, target, version=None, policy="skip"):
    """Validate a restore request without copying anything. Returns (base, resolved, chosen)."""
    dest = job["destination"]
    if policy not in POLICIES:
        raise BackupError("Invalid conflict policy")
    if not target or not is_absolute(target):
        raise BackupError("Restore target must be an absolute path")
    if _is_inside(target, dest) or _is_inside(dest, target):
        raise BackupError("Restore target must be outside the backup folder")
    if not os.path.isdir(dest):
        raise BackupError(f"Backup folder not found or unreachable: {dest}")
    base = base_dir(dest, version)
    if not os.path.isdir(base):
        raise BackupError("That version no longer exists (it may have been cleaned up)")

    # resolve + de-duplicate selections (a selected folder already covers items inside it)
    resolved = {}
    for rel in items:
        path, parts = resolve_in(base, rel)
        if not os.path.exists(path):
            raise BackupError(f"Not found in backup: {'/'.join(parts) or '(root)'}")
        resolved[tuple(parts)] = path
    if not resolved:
        raise BackupError("Nothing selected to restore")
    chosen = [k for k in sorted(resolved, key=len)
              if not any(k[:i] in resolved for i in range(len(k)))]
    return base, resolved, chosen


def run_restore(job, items, target, version=None, policy="skip", verify=True, stop_cb=None):
    """Copy the selected items out of the backup into `target`, keeping their relative paths."""
    base, resolved, chosen = prepare(job, items, target, version, policy)

    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        raise BackupError(f"Cannot create restore folder: {e.strerror or e}")

    stats = {"copied": 0, "skipped": 0, "deleted": 0, "bytes": 0, "errors": 0, "log": []}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    def log(msg):
        if len(stats["log"]) < MAX_LOG_LINES:
            stats["log"].append(f"{datetime.now():%H:%M:%S} {msg}")

    def copy_file(src, rel_parts):
        if stop_cb and stop_cb():
            raise BackupError("Stopped by admin")
        dst = os.path.join(target, *rel_parts)
        label = "/".join(rel_parts)
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                if policy == "skip":
                    stats["skipped"] += 1
                    log(f"SKIPPED (exists) {label}")
                    return
                if policy == "rename":
                    dst = _renamed(dst, stamp)
            tmp = dst + ".itvr_restore_tmp"
            shutil.copy2(src, tmp)
            if verify and _sha256(src) != _sha256(tmp):
                os.remove(tmp)
                raise BackupError("checksum mismatch after copy")
            os.replace(tmp, dst)
            stats["copied"] += 1
            stats["bytes"] += os.path.getsize(dst)
            saved = os.path.basename(dst)
            log(f"RESTORED {label}" + (f" (saved as {saved})" if saved != rel_parts[-1] else ""))
        except BackupError as e:
            if "Stopped" in str(e):
                raise
            stats["errors"] += 1
            log(f"ERROR {label}: {e}")
        except Exception as e:
            stats["errors"] += 1
            log(f"ERROR {label}: {e}")

    for key in chosen:
        top = resolved[key]
        if os.path.isdir(top):
            for root, dirs, files in os.walk(top, followlinks=False):
                rel_root = os.path.relpath(root, base)
                at_root = rel_root == "." and not version
                dirs[:] = [d for d in dirs if not _hidden(d, at_root)]
                prefix = [] if rel_root == "." else rel_root.split(os.sep)
                for name in files:
                    if _hidden(name, at_root) or os.path.islink(os.path.join(root, name)):
                        continue
                    copy_file(os.path.join(root, name), prefix + [name])
        elif not os.path.islink(top):
            copy_file(top, list(key))

    log(f"Restore finished: {stats['copied']} restored, {stats['skipped']} skipped, {stats['errors']} errors")
    return stats

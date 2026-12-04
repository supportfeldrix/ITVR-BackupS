"""ITVR Backups - Flask backend (auth, jobs, scheduler, run history)."""
import getpass
import glob
import json
import logging
import logging.handlers
import os
import secrets
import socket
import sqlite3
import ssl
import sys
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

from flask import Flask, has_request_context, jsonify, request, send_file, send_from_directory, session
from werkzeug.security import check_password_hash, generate_password_hash

import backup_engine as engine
import mailer
import netconfig
import restore_engine
from secure_store import SecretStore


def hash_pw(p):
    # PBKDF2 works on every Python build (system Python on macOS lacks scrypt)
    return generate_password_hash(p, method="pbkdf2:sha256:600000")

# ---- paths (PyInstaller friendly: resources in bundle, data next to the exe)
if getattr(sys, "frozen", False):
    RES_DIR = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    APP_DIR = os.path.dirname(sys.executable)
else:
    RES_DIR = APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(RES_DIR, "static")
DATA_DIR = os.environ.get("ITVR_DATA_DIR", os.path.join(APP_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
try:
    os.chmod(DATA_DIR, 0o700)  # data folder holds the DB and keys: owner only (POSIX)
except OSError:
    pass
DB_PATH = os.path.join(DATA_DIR, "backups.db")
KEY_PATH = os.path.join(DATA_DIR, "secret.key")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
TLS_DIR = os.path.join(DATA_DIR, "tls")
STORE = SecretStore(os.path.join(DATA_DIR, "store.key"))  # encrypts secrets (SMTP password) at rest
NET_RUNNING = {"host": "127.0.0.1", "port": 5050, "https": False, "note": ""}
ROLES = {"admin", "viewer"}
APP_VERSION = "0.9.0"

LOG_DIR = os.path.join(DATA_DIR, "logs")
LOG_PATH = os.path.join(LOG_DIR, "itvr.log")


def _setup_logging():
    os.makedirs(LOG_DIR, exist_ok=True)
    logger = logging.getLogger("itvr")
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    ch = logging.StreamHandler()
    for h in (fh, ch):
        h.setFormatter(fmt)
        logger.addHandler(h)
    logger.propagate = False
    return logger


log = _setup_logging()


def _clean_log(value, limit=120):
    """Make user-controlled text safe for a one-line log entry (no newlines / control characters)."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(value))[:limit]


def audit(message):
    """Write an audit line: who (from the session), from where, and what."""
    who, ip = "-", "-"
    if has_request_context():
        ip = request.remote_addr or "-"
        try:
            user = current_user()
            who = user["username"] if user else "-"
        except Exception:
            pass
    log.info("AUDIT user=%s ip=%s %s", _clean_log(who, 64), ip, _clean_log(message, 300))

app = Flask(__name__, static_folder=None)


def _load_secret():
    if not os.path.exists(KEY_PATH):
        with open(KEY_PATH, "w") as f:
            f.write(secrets.token_hex(32))
        try:
            os.chmod(KEY_PATH, 0o600)
        except OSError:
            pass
    with open(KEY_PATH) as f:
        return f.read().strip()


app.config.update(
    SECRET_KEY=_load_secret(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Strict",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    MAX_CONTENT_LENGTH=1024 * 1024,  # no endpoint needs more than 1 MB
)

DB_LOCK = threading.RLock()


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA_BASELINE = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'viewer',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  source TEXT NOT NULL,
  destination TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'copy',
  schedule_type TEXT NOT NULL DEFAULT 'manual',
  interval_minutes INTEGER,
  daily_time TEXT,
  excludes TEXT DEFAULT '',
  verify INTEGER NOT NULL DEFAULT 0,
  keep_versions INTEGER NOT NULL DEFAULT 0,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_run_at TEXT,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL,
  job_name TEXT NOT NULL,
  trigger TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  files_copied INTEGER DEFAULT 0,
  files_skipped INTEGER DEFAULT 0,
  files_deleted INTEGER DEFAULT 0,
  bytes_copied INTEGER DEFAULT 0,
  errors INTEGER DEFAULT 0,
  message TEXT,
  log TEXT);
CREATE INDEX IF NOT EXISTS idx_runs_job ON runs(job_id, id DESC);
CREATE TABLE IF NOT EXISTS settings(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL);
"""


def _m1_baseline(c):
    c.executescript(SCHEMA_BASELINE)  # idempotent: also adopts databases made before versioning existed


def _m2_version_retention(c):
    cols = [r["name"] for r in c.execute("PRAGMA table_info(jobs)")]
    if "version_retention_days" not in cols:
        c.execute("ALTER TABLE jobs ADD COLUMN version_retention_days INTEGER NOT NULL DEFAULT 30")
        # Jobs that already existed keep their old versions forever until an admin opts in:
        # an upgrade must never silently delete backup data.
        c.execute("UPDATE jobs SET version_retention_days=0")


# Append new migrations to the END of this list. Never edit or reorder existing ones.
MIGRATIONS = [_m1_baseline, _m2_version_retention]


def _backup_db_before_migration(conn, from_version):
    dst = f"{DB_PATH}.bak-v{from_version}-{datetime.now():%Y%m%d_%H%M%S}"
    target = sqlite3.connect(dst)
    try:
        conn.backup(target)
    finally:
        target.close()
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass
    for old in sorted(glob.glob(DB_PATH + ".bak-v*"))[:-3]:  # keep the newest three
        try:
            os.remove(old)
        except OSError:
            pass
    log.info("Database backed up to %s before upgrade", dst)


def init_db():
    with DB_LOCK:
        conn = get_db()
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            if ver > len(MIGRATIONS):
                raise SystemExit(
                    f"This database was written by a newer version of ITVR Backups (schema {ver}; this "
                    f"version understands up to {len(MIGRATIONS)}). Install the newer version instead of downgrading.")
            if ver < len(MIGRATIONS):
                has_data = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
                if has_data:
                    _backup_db_before_migration(conn, ver)
                for i in range(ver, len(MIGRATIONS)):
                    log.info("Upgrading database schema %d -> %d", i, i + 1)
                    MIGRATIONS[i](conn)
                    conn.execute(f"PRAGMA user_version={i + 1}")
                    conn.commit()
            try:
                os.chmod(DB_PATH, 0o600)
            except OSError:
                pass
            # Anything left "running" from a previous crash is no longer running.
            conn.execute("UPDATE runs SET status='failed', finished_at=?, message='Interrupted (app restarted)' "
                         "WHERE status='running'", (now(),))
            conn.commit()
        finally:
            conn.close()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---- auth helpers
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT id,username,role FROM users WHERE id=?", (uid,)).fetchone()
    return dict(row) if row else None


def role_required(*roles):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            user = current_user()
            if not user:
                return jsonify(error="Not authenticated"), 401
            if user["role"] not in roles:
                return jsonify(error="Forbidden"), 403
            return fn(*a, **kw)
        return wrapper
    return deco


@app.before_request
def csrf_guard():
    # State-changing API calls must come from our own JS (custom header blocks cross-site forms).
    if request.method in ("POST", "PUT", "DELETE") and request.path.startswith("/api/"):
        if request.headers.get("X-Requested-With") != "ITVR":
            return jsonify(error="Missing CSRF header"), 400


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'"
    resp.headers["Cache-Control"] = "no-store"
    if NET_RUNNING["https"]:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    return resp


# ---- login with simple brute-force throttle
_FAILS = {}
_FAILS_LOCK = threading.Lock()


def _throttled(key):
    with _FAILS_LOCK:
        recent = [t for t in _FAILS.get(key, []) if time.time() - t < 300]
        _FAILS[key] = recent
        return len(recent) >= 5


def _record_fail(key):
    with _FAILS_LOCK:
        _FAILS.setdefault(key, []).append(time.time())


def _credential_error(username, password):
    if not (1 <= len(username) <= 64) or not all(ch.isalnum() or ch in "._-" for ch in username):
        return "Username: 1-64 letters, numbers, . _ -"
    if len(password) < 8:
        return "Password must be at least 8 characters"
    if len(password) > 128:
        return "Password must be at most 128 characters"
    if password.lower() == username.lower():
        return "Password must not be the same as the username"
    return None


@app.get("/api/setup/status")
def api_setup_status():
    with DB_LOCK, get_db() as c:
        n = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return jsonify(needed=(n == 0))


@app.post("/api/setup")
def api_setup():
    """First-run only: create the first administrator. Allowed only from the machine itself."""
    local = {"127.0.0.1", "::1"} | netconfig._local_ips()
    if request.remote_addr not in local:
        return jsonify(error="First-time setup must be done on the computer where ITVR Backups is installed "
                             "(open it there using http://localhost)."), 403
    d = request.get_json(silent=True) or {}
    username, password = str(d.get("username", "")).strip(), str(d.get("password", ""))
    err = _credential_error(username, password)
    if err:
        return jsonify(error=err), 400
    with DB_LOCK, get_db() as c:
        if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] != 0:
            return jsonify(error="Setup has already been completed"), 409
        uid = c.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                        (username, hash_pw(password), "admin", now())).lastrowid
    session.clear()
    session.permanent = True
    session["uid"] = uid
    audit(f"first-run setup: administrator '{username}' created")
    return jsonify(username=username, role="admin"), 201


@app.post("/api/login")
def api_login():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip()[:64]
    password = str(data.get("password", ""))[:256]
    key = f"{request.remote_addr}|{username.lower()}"
    if _throttled(key):
        log.warning("LOGIN blocked (too many attempts) user=%s ip=%s", _clean_log(username, 64), request.remote_addr)
        return jsonify(error="Too many attempts. Try again in 5 minutes."), 429
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    if not row or not check_password_hash(row["password_hash"], password):
        _record_fail(key)
        log.warning("LOGIN failed user=%s ip=%s", _clean_log(username, 64), request.remote_addr)
        return jsonify(error="Invalid username or password"), 401
    session.clear()
    session.permanent = True
    session["uid"] = row["id"]
    log.info("LOGIN ok user=%s ip=%s", row["username"], request.remote_addr)
    return jsonify(username=row["username"], role=row["role"])


@app.post("/api/logout")
def api_logout():
    audit("logout")
    session.clear()
    return jsonify(ok=True)


@app.get("/api/me")
def api_me():
    user = current_user()
    if not user:
        return jsonify(error="Not authenticated"), 401
    return jsonify(user)


# ---- jobs
JOB_FIELDS = ("id,name,source,destination,mode,schedule_type,interval_minutes,daily_time,"
              "excludes,verify,keep_versions,version_retention_days,enabled,last_run_at")
RUNNING = {}  # job_id -> threading.Event(stop)
RUNNING_LOCK = threading.Lock()


def _clean_job(data):
    name = str(data.get("name", "")).strip()
    source = str(data.get("source", "")).strip()
    dest = str(data.get("destination", "")).strip()
    mode = data.get("mode", "copy")
    stype = data.get("schedule_type", "manual")
    if not name or len(name) > 100:
        raise ValueError("Name is required (max 100 characters)")
    if mode not in ("copy", "mirror"):
        raise ValueError("Mode must be copy or mirror")
    if stype not in ("manual", "interval", "daily"):
        raise ValueError("Invalid schedule type")
    try:
        engine.validate_paths(source, dest)
    except engine.BackupError as e:
        raise ValueError(str(e))
    interval = daily = None
    if stype == "interval":
        try:
            interval = int(data.get("interval_minutes"))
        except (TypeError, ValueError):
            raise ValueError("Interval must be a number of minutes")
        if not 1 <= interval <= 10080:
            raise ValueError("Interval must be between 1 and 10080 minutes")
    if stype == "daily":
        daily = str(data.get("daily_time", ""))
        try:
            datetime.strptime(daily, "%H:%M")
        except ValueError:
            raise ValueError("Daily time must be HH:MM")
    try:
        retention = int(data.get("version_retention_days", 30))
    except (TypeError, ValueError):
        raise ValueError("Version retention must be a number of days (0 = keep forever)")
    if not 0 <= retention <= 3650:
        raise ValueError("Version retention must be between 0 and 3650 days")
    return dict(
        name=name, source=source, destination=dest, mode=mode, schedule_type=stype,
        interval_minutes=interval, daily_time=daily,
        excludes=str(data.get("excludes", ""))[:2000],
        verify=1 if data.get("verify") else 0,
        keep_versions=1 if data.get("keep_versions") else 0,
        version_retention_days=retention,
        enabled=0 if data.get("enabled") is False else 1,
    )


def _job_with_status(row):
    d = dict(row)
    with RUNNING_LOCK:
        d["running"] = d["id"] in RUNNING
    with DB_LOCK, get_db() as c:
        last = c.execute(
            "SELECT status FROM runs WHERE job_id=? AND status!='running' AND trigger!='restore' "
            "ORDER BY id DESC LIMIT 1",
            (d["id"],)).fetchone()
    d["last_status"] = last["status"] if last else None
    return d


@app.get("/api/jobs")
@role_required("admin", "viewer")
def api_jobs():
    with DB_LOCK, get_db() as c:
        rows = c.execute(f"SELECT {JOB_FIELDS} FROM jobs ORDER BY name").fetchall()
    return jsonify([_job_with_status(r) for r in rows])


@app.post("/api/jobs")
@role_required("admin")
def api_job_create():
    try:
        j = _clean_job(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with DB_LOCK, get_db() as c:
        cur = c.execute(
            "INSERT INTO jobs(name,source,destination,mode,schedule_type,interval_minutes,daily_time,"
            "excludes,verify,keep_versions,version_retention_days,enabled,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (j["name"], j["source"], j["destination"], j["mode"], j["schedule_type"],
             j["interval_minutes"], j["daily_time"], j["excludes"], j["verify"],
             j["keep_versions"], j["version_retention_days"], j["enabled"], now()))
    audit(f"job created id={cur.lastrowid} name='{j['name']}' {j['source']} -> {j['destination']} mode={j['mode']}")
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/jobs/<int:job_id>")
@role_required("admin")
def api_job_update(job_id):
    try:
        j = _clean_job(request.get_json(silent=True) or {})
    except ValueError as e:
        return jsonify(error=str(e)), 400
    with DB_LOCK, get_db() as c:
        cur = c.execute(
            "UPDATE jobs SET name=?,source=?,destination=?,mode=?,schedule_type=?,interval_minutes=?,"
            "daily_time=?,excludes=?,verify=?,keep_versions=?,version_retention_days=?,enabled=? WHERE id=?",
            (j["name"], j["source"], j["destination"], j["mode"], j["schedule_type"],
             j["interval_minutes"], j["daily_time"], j["excludes"], j["verify"],
             j["keep_versions"], j["version_retention_days"], j["enabled"], job_id))
    if cur.rowcount == 0:
        return jsonify(error="Job not found"), 404
    audit(f"job updated id={job_id} name='{j['name']}' {j['source']} -> {j['destination']} mode={j['mode']}")
    return jsonify(ok=True)


@app.delete("/api/jobs/<int:job_id>")
@role_required("admin")
def api_job_delete(job_id):
    with RUNNING_LOCK:
        if job_id in RUNNING:
            return jsonify(error="Job is running. Stop it first."), 409
    with DB_LOCK, get_db() as c:
        c.execute("DELETE FROM runs WHERE job_id=?", (job_id,))
        cur = c.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    if cur.rowcount == 0:
        return jsonify(error="Job not found"), 404
    audit(f"job deleted id={job_id}")
    return jsonify(ok=True)


@app.post("/api/jobs/<int:job_id>/run")
@role_required("admin")
def api_job_run(job_id):
    ok, msg = start_job(job_id, "manual")
    if ok:
        audit(f"job run started id={job_id}")
    return (jsonify(ok=True), 202) if ok else (jsonify(error=msg), 409 if "running" in msg else 404)


@app.post("/api/jobs/<int:job_id>/stop")
@role_required("admin")
def api_job_stop(job_id):
    with RUNNING_LOCK:
        ev = RUNNING.get(job_id)
    if not ev:
        return jsonify(error="Job is not running"), 409
    ev.set()
    audit(f"stop requested for job id={job_id}")
    return jsonify(ok=True)


# ---- execution
def start_job(job_id, trigger):
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return False, "Job not found"
    with RUNNING_LOCK:
        if job_id in RUNNING:
            return False, "Job is already running"
        stop = threading.Event()
        RUNNING[job_id] = stop
    threading.Thread(target=_execute, args=(dict(row), trigger, stop), daemon=True).start()
    return True, ""


def _execute(job, trigger, stop):
    with DB_LOCK, get_db() as c:
        run_id = c.execute(
            "INSERT INTO runs(job_id,job_name,trigger,started_at,status) VALUES(?,?,?,?,'running')",
            (job["id"], job["name"], trigger, now())).lastrowid
    status, message, st = "failed", "", None
    try:
        st = engine.run_backup(job, stop_cb=stop.is_set)
        status = "warning" if st["errors"] else "success"
        message = f"{st['errors']} file(s) failed" if st["errors"] else ""
    except engine.BackupError as e:
        status, message = ("stopped" if "Stopped" in str(e) else "failed"), str(e)
    except Exception as e:  # never let a thread die silently
        status, message = "failed", f"Unexpected error: {e}"
    finally:
        with RUNNING_LOCK:
            RUNNING.pop(job["id"], None)
    st = st or {}
    with DB_LOCK, get_db() as c:
        c.execute(
            "UPDATE runs SET finished_at=?,status=?,files_copied=?,files_skipped=?,files_deleted=?,"
            "bytes_copied=?,errors=?,message=?,log=? WHERE id=?",
            (now(), status, st.get("copied", 0), st.get("skipped", 0), st.get("deleted", 0),
             st.get("bytes", 0), st.get("errors", 0), message, "\n".join(st.get("log", [])), run_id))
        c.execute("UPDATE jobs SET last_run_at=? WHERE id=?", (now(), job["id"]))
    log.info("RUN #%s job='%s' (id %s) %s: copied=%s skipped=%s deleted=%s errors=%s %s",
             run_id, _clean_log(job["name"]), job["id"], status, st.get("copied", 0), st.get("skipped", 0),
             st.get("deleted", 0), st.get("errors", 0), _clean_log(message, 200))
    threading.Thread(target=_notify, args=(job, run_id, status, message, st), daemon=True).start()


# ---- email alerts
def load_email_cfg():
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='email'").fetchone()
    cfg = dict(mailer.DEFAULTS)
    if row:
        try:
            cfg.update(json.loads(row["value"]))
        except ValueError:
            pass
    cfg["password"] = STORE.decrypt(cfg.get("password", ""))  # plaintext only in memory
    return cfg


def save_email_cfg(cfg):
    """Persist email settings with the password encrypted."""
    stored = dict(cfg)
    stored["password"] = STORE.encrypt(cfg.get("password", ""))
    with DB_LOCK, get_db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES('email',?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (json.dumps(stored),))


def migrate_plaintext_secrets():
    """Encrypt an SMTP password saved by an older version in plaintext."""
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT value FROM settings WHERE key='email'").fetchone()
    if not row:
        return
    try:
        raw = json.loads(row["value"])
    except ValueError:
        return
    if raw.get("password") and not STORE.is_encrypted(raw["password"]):
        save_email_cfg(load_email_cfg())
        log.info("Migrated stored SMTP password to encrypted storage.")


def _notify(job, run_id, status, message, st):
    """Send an alert email for a finished run if the admin enabled it for this status."""
    try:
        cfg = load_email_cfg()
        if not cfg["enabled"] or not cfg.get(f"notify_{status}"):
            return
        lines = [
            f"Job:       {job['name']}",
            f"Status:    {status.upper()}",
            f"Source:    {job['source']}",
            f"Dest:      {job['destination']}",
            f"Copied:    {st.get('copied', 0)} file(s), {st.get('bytes', 0)} bytes",
            f"Unchanged: {st.get('skipped', 0)}",
            f"Deleted:   {st.get('deleted', 0)}",
            f"Errors:    {st.get('errors', 0)}",
        ]
        if message:
            lines += ["", f"Message: {message}"]
        errs = [l for l in st.get("log", []) if " ERROR " in l][:20]
        if errs:
            lines += ["", "First errors:"] + errs
        lines += ["", f"Run #{run_id} finished {now()}"]
        mailer.send_email(cfg, f"[ITVR Backups] {status.upper()}: {job['name']}", "\n".join(lines))
    except Exception as e:  # alert failure must never affect the backup itself
        log.warning("email alert failed for run %s: %s", run_id, e)


def _due(job, n):
    last = datetime.strptime(job["last_run_at"], "%Y-%m-%d %H:%M:%S") if job["last_run_at"] else None
    if job["schedule_type"] == "interval":
        return last is None or n >= last + timedelta(minutes=job["interval_minutes"])
    if job["schedule_type"] == "daily":
        h, m = map(int, job["daily_time"].split(":"))
        target = n.replace(hour=h, minute=m, second=0, microsecond=0)
        return n >= target and (last is None or last < target)
    return False


def scheduler_loop():
    last_maintenance = 0.0
    while True:
        try:
            if time.time() - last_maintenance > 3600:  # hourly housekeeping
                last_maintenance = time.time()
                prune_history()
            n = datetime.now()
            with DB_LOCK, get_db() as c:
                jobs = c.execute("SELECT * FROM jobs WHERE enabled=1 AND schedule_type!='manual'").fetchall()
            for j in jobs:
                if _due(dict(j), n):
                    start_job(j["id"], "schedule")
        except Exception as e:
            log.error("scheduler error: %s", e)
        time.sleep(30)


# ---- runs / summary
@app.get("/api/runs")
@role_required("admin", "viewer")
def api_runs():
    job_id = request.args.get("job_id", type=int)
    limit = min(request.args.get("limit", 100, type=int), 500)
    sql = ("SELECT id,job_id,job_name,trigger,started_at,finished_at,status,files_copied,files_skipped,"
           "files_deleted,bytes_copied,errors,message FROM runs")
    args = []
    if job_id:
        sql += " WHERE job_id=?"
        args.append(job_id)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with DB_LOCK, get_db() as c:
        return jsonify([dict(r) for r in c.execute(sql, args).fetchall()])


@app.get("/api/runs/<int:run_id>")
@role_required("admin", "viewer")
def api_run(run_id):
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return (jsonify(dict(row)), 200) if row else (jsonify(error="Run not found"), 404)


@app.get("/api/summary")
@role_required("admin", "viewer")
def api_summary():
    since = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK, get_db() as c:
        total = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        r = c.execute(
            "SELECT COUNT(*) n, COALESCE(SUM(status='success'),0) ok, COALESCE(SUM(status='warning'),0) warn,"
            "COALESCE(SUM(status='failed'),0) failed, COALESCE(SUM(bytes_copied),0) bytes "
            "FROM runs WHERE started_at>=? AND status!='running' AND trigger!='restore'", (since,)).fetchone()
        # jobs whose most recent finished run failed
        failing = c.execute(
            "SELECT COUNT(*) FROM jobs j WHERE (SELECT status FROM runs WHERE job_id=j.id AND status!='running' "
            "AND trigger!='restore' ORDER BY id DESC LIMIT 1)='failed'").fetchone()[0]
    with RUNNING_LOCK:
        running = len(RUNNING)
    return jsonify(certificate=cert_status(), jobs=total, running=running, failing=failing,
                   runs_24h=r["n"], success_24h=r["ok"],
                   warning_24h=r["warn"], failed_24h=r["failed"], bytes_24h=r["bytes"])


# ---- users
@app.get("/api/users")
@role_required("admin")
def api_users():
    with DB_LOCK, get_db() as c:
        return jsonify([dict(r) for r in c.execute(
            "SELECT id,username,role,created_at FROM users ORDER BY username").fetchall()])


@app.post("/api/users")
@role_required("admin")
def api_user_create():
    d = request.get_json(silent=True) or {}
    username, password, role = str(d.get("username", "")).strip(), str(d.get("password", "")), d.get("role", "viewer")
    err = _credential_error(username, password)
    if err:
        return jsonify(error=err), 400
    if role not in ROLES:
        return jsonify(error="Invalid role"), 400
    try:
        with DB_LOCK, get_db() as c:
            c.execute("INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)",
                      (username, hash_pw(password), role, now()))
    except sqlite3.IntegrityError:
        return jsonify(error="Username already exists"), 409
    audit(f"user created '{username}' role={role}")
    return jsonify(ok=True), 201


@app.put("/api/users/<int:uid>/password")
@role_required("admin", "viewer")
def api_user_password(uid):
    me = current_user()
    if me["role"] != "admin" and me["id"] != uid:
        return jsonify(error="Forbidden"), 403
    pw = str((request.get_json(silent=True) or {}).get("password", ""))
    if not 8 <= len(pw) <= 128:
        return jsonify(error="Password must be 8 to 128 characters"), 400
    with DB_LOCK, get_db() as c:
        cur = c.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_pw(pw), uid))
    if cur.rowcount:
        audit(f"password changed for user id={uid}")
    return (jsonify(ok=True), 200) if cur.rowcount else (jsonify(error="User not found"), 404)


@app.delete("/api/users/<int:uid>")
@role_required("admin")
def api_user_delete(uid):
    me = current_user()
    if me["id"] == uid:
        return jsonify(error="You cannot delete your own account"), 400
    with DB_LOCK, get_db() as c:
        target = c.execute("SELECT role FROM users WHERE id=?", (uid,)).fetchone()
        if not target:
            return jsonify(error="User not found"), 404
        if target["role"] == "admin" and c.execute(
                "SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0] <= 1:
            return jsonify(error="Cannot delete the last admin"), 400
        c.execute("DELETE FROM users WHERE id=?", (uid,))
    audit(f"user deleted id={uid}")
    return jsonify(ok=True)


# ---- email settings
def _public_email_cfg(cfg):
    out = {k: v for k, v in cfg.items() if k != "password"}
    out["has_password"] = bool(cfg.get("password"))
    return out


def _clean_email_cfg(data, existing):
    cfg = dict(mailer.DEFAULTS)
    cfg["enabled"] = bool(data.get("enabled"))
    cfg["smtp_host"] = str(data.get("smtp_host", "")).strip()[:255]
    cfg["security"] = data.get("security", "starttls")
    cfg["username"] = str(data.get("username", "")).strip()[:255]
    cfg["from_addr"] = str(data.get("from_addr", "")).strip()
    cfg["to_addrs"] = ", ".join(mailer.parse_recipients(data.get("to_addrs")))
    for k in ("notify_failed", "notify_warning", "notify_success", "notify_cert"):
        cfg[k] = bool(data.get(k))
    try:
        cfg["smtp_port"] = int(data.get("smtp_port"))
    except (TypeError, ValueError):
        raise ValueError("Port must be a number")
    if not 1 <= cfg["smtp_port"] <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    if cfg["security"] not in mailer.SECURITY_MODES:
        raise ValueError("Invalid security mode")
    # blank password = keep the stored one
    pw = str(data.get("password", ""))
    cfg["password"] = pw if pw else existing.get("password", "")
    if cfg["enabled"] or cfg["smtp_host"] or cfg["from_addr"] or cfg["to_addrs"]:
        if not cfg["smtp_host"]:
            raise ValueError("SMTP server is required")
        if not mailer.valid_address(cfg["from_addr"]):
            raise ValueError("A valid From address is required")
        rcpts = mailer.parse_recipients(cfg["to_addrs"])
        if not rcpts or len(rcpts) > 20 or not all(mailer.valid_address(r) for r in rcpts):
            raise ValueError("Enter 1-20 valid recipient addresses")
    return cfg


@app.get("/api/settings/email")
@role_required("admin")
def api_email_get():
    return jsonify(_public_email_cfg(load_email_cfg()))


@app.put("/api/settings/email")
@role_required("admin")
def api_email_put():
    try:
        cfg = _clean_email_cfg(request.get_json(silent=True) or {}, load_email_cfg())
    except ValueError as e:
        return jsonify(error=str(e)), 400
    save_email_cfg(cfg)
    audit(f"email settings saved (enabled={cfg['enabled']}, host={cfg['smtp_host']})")
    return jsonify(_public_email_cfg(cfg))


@app.post("/api/settings/email/test")
@role_required("admin")
def api_email_test():
    """Send a test mail using the form values (not necessarily saved yet)."""
    try:
        cfg = _clean_email_cfg(request.get_json(silent=True) or {}, load_email_cfg())
        mailer.send_email(cfg, "[ITVR Backups] Test email",
                          "This is a test message from ITVR Backups.\nYour email settings work.")
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        return jsonify(error=f"Send failed: {e}"), 502
    audit("test email sent")
    return jsonify(ok=True)


# ---- folder browser (lists directories on the machine running the app)
@app.get("/api/browse")
@role_required("admin")
def api_browse():
    path = request.args.get("path", "").strip()
    shortcuts = [{"name": "Home", "path": os.path.expanduser("~")}]
    if os.name == "nt":
        import string
        shortcuts += [{"name": f"{d}:", "path": f"{d}:\\"} for d in string.ascii_uppercase
                      if os.path.exists(f"{d}:\\")]
    else:
        shortcuts.append({"name": "/", "path": "/"})
        if os.path.isdir("/Volumes"):
            shortcuts.append({"name": "Volumes", "path": "/Volumes"})
        if os.path.isdir("/mnt"):
            shortcuts.append({"name": "/mnt", "path": "/mnt"})
    if not path:
        path = os.path.expanduser("~")
    if not engine.is_absolute(path):
        return jsonify(error="Path must be absolute"), 400
    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return jsonify(error="Folder not found"), 404
    try:
        entries = sorted(
            (e.name for e in os.scandir(path) if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
            key=str.lower)
    except PermissionError:
        return jsonify(error="Permission denied", path=path, parent=os.path.dirname(path),
                       dirs=[], shortcuts=shortcuts), 403
    except OSError as e:
        return jsonify(error=str(e)), 400
    parent = os.path.dirname(path)
    return jsonify(path=path, parent=parent if parent != path else None, shortcuts=shortcuts,
                   dirs=[{"name": n, "path": os.path.join(path, n)} for n in entries[:1000]])


# ---- static pages
# ---- restore
def _get_job(job_id):
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return dict(row) if row else None


@app.get("/api/jobs/<int:job_id>/versions")
@role_required("admin")
def api_job_versions(job_id):
    job = _get_job(job_id)
    if not job:
        return jsonify(error="Job not found"), 404
    try:
        return jsonify(restore_engine.list_versions(job["destination"]))
    except OSError as e:
        return jsonify(error=f"Cannot read backup folder: {e.strerror or e}"), 502


@app.get("/api/jobs/<int:job_id>/backup")
@role_required("admin")
def api_job_backup_list(job_id):
    job = _get_job(job_id)
    if not job:
        return jsonify(error="Job not found"), 404
    try:
        return jsonify(restore_engine.list_dir(job["destination"], request.args.get("version") or None,
                                               request.args.get("path", "")))
    except engine.BackupError as e:
        return jsonify(error=str(e)), 400


@app.post("/api/jobs/<int:job_id>/restore")
@role_required("admin")
def api_job_restore(job_id):
    job = _get_job(job_id)
    if not job:
        return jsonify(error="Job not found"), 404
    d = request.get_json(silent=True) or {}
    items = d.get("items")
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        return jsonify(error="Choose what to restore"), 400
    if len(items) > 500:
        return jsonify(error="Too many items selected (maximum 500). Select a parent folder instead."), 400
    version = str(d.get("version") or "") or None
    policy = d.get("policy", "skip")
    verify = bool(d.get("verify", True))
    target = job["source"] if d.get("target") == "original" else str(d.get("target_path", "")).strip()
    try:
        restore_engine.prepare(job, items, target, version, policy)  # fail fast with a clear message
    except engine.BackupError as e:
        return jsonify(error=str(e)), 400
    with RUNNING_LOCK:
        if job_id in RUNNING:
            return jsonify(error="This job is busy (backup or restore running). Try again when it finishes."), 409
        stop = threading.Event()
        RUNNING[job_id] = stop
    audit(f"restore started job id={job_id} items={len(items)} version={version or 'current'} "
          f"target={target} policy={policy}")
    threading.Thread(target=_execute_restore, args=(job, items, target, version, policy, verify, stop),
                     daemon=True).start()
    return jsonify(ok=True), 202


def _execute_restore(job, items, target, version, policy, verify, stop):
    with DB_LOCK, get_db() as c:
        run_id = c.execute(
            "INSERT INTO runs(job_id,job_name,trigger,started_at,status) VALUES(?,?,?,?,'running')",
            (job["id"], f"Restore: {job['name']}", "restore", now())).lastrowid
    status, message, st = "failed", "", {}
    try:
        st = restore_engine.run_restore(job, items, target, version, policy, verify, stop_cb=stop.is_set)
        status = "warning" if st["errors"] else "success"
        message = f"{st['errors']} file(s) failed" if st["errors"] else ""
    except engine.BackupError as e:
        status, message = ("stopped" if "Stopped" in str(e) else "failed"), str(e)
    except Exception as e:
        status, message = "failed", f"Unexpected error: {e}"
    finally:
        with RUNNING_LOCK:
            RUNNING.pop(job["id"], None)
    with DB_LOCK, get_db() as c:
        c.execute(
            "UPDATE runs SET finished_at=?,status=?,files_copied=?,files_skipped=?,files_deleted=0,"
            "bytes_copied=?,errors=?,message=?,log=? WHERE id=?",
            (now(), status, st.get("copied", 0), st.get("skipped", 0), st.get("bytes", 0),
             st.get("errors", 0), message, "\n".join(st.get("log", [])), run_id))
    log.info("RESTORE #%s job='%s' %s: restored=%s skipped=%s errors=%s %s", run_id, _clean_log(job["name"]),
             status, st.get("copied", 0), st.get("skipped", 0), st.get("errors", 0), _clean_log(message, 200))


# ---- retention (run history)
HISTORY_DEFAULT_DAYS = 90


def get_history_days():
    raw = _get_setting("retention")
    try:
        return int(json.loads(raw)["history_days"]) if raw else HISTORY_DEFAULT_DAYS
    except (ValueError, KeyError, TypeError):
        return HISTORY_DEFAULT_DAYS


def prune_history():
    """Delete old run records, but always keep each job's 5 most recent runs."""
    days = get_history_days()
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    with DB_LOCK, get_db() as c:
        cur = c.execute(
            "DELETE FROM runs WHERE started_at < ? AND status != 'running' AND id NOT IN "
            "(SELECT id FROM runs r2 WHERE r2.job_id = runs.job_id ORDER BY id DESC LIMIT 5)", (cutoff,))
    if cur.rowcount:
        log.info("Pruned %d run record(s) older than %d days", cur.rowcount, days)
    return cur.rowcount


@app.get("/api/settings/retention")
@role_required("admin")
def api_retention_get():
    return jsonify(history_days=get_history_days())


@app.put("/api/settings/retention")
@role_required("admin")
def api_retention_put():
    try:
        days = int((request.get_json(silent=True) or {}).get("history_days"))
    except (TypeError, ValueError):
        return jsonify(error="Enter a number of days"), 400
    if days != 0 and not 7 <= days <= 3650:
        return jsonify(error="Choose 7 to 3650 days, or 0 to keep history forever"), 400
    _set_setting("retention", json.dumps({"history_days": days}))
    audit(f"history retention set to {days} days")
    return jsonify(history_days=days)


# ---- application log (admin troubleshooting)
@app.get("/api/logs")
@role_required("admin")
def api_logs():
    n = min(max(request.args.get("lines", 300, type=int), 10), 2000)
    try:
        with open(LOG_PATH, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 512 * 1024))
            data = f.read().decode("utf-8", "replace")
            partial = size > 512 * 1024
    except OSError:
        return jsonify(lines=[])
    lines = data.splitlines()
    if partial and lines:
        lines = lines[1:]  # first line may be cut in half
    return jsonify(lines=lines[-n:])


@app.get("/api/logs/download")
@role_required("admin")
def api_logs_download():
    if not os.path.exists(LOG_PATH):
        return jsonify(error="No log file yet"), 404
    audit("log file downloaded")
    return send_file(LOG_PATH, as_attachment=True, download_name="itvr.log", mimetype="text/plain")


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/login")
def login_page():
    return send_from_directory(STATIC_DIR, "login.html")


# ---- certificate expiry monitoring
CERT_BUCKETS = (0, 1, 3, 7, 14, 30)   # days-left thresholds that trigger an email
CERT_CHECK_SECONDS = int(os.environ.get("ITVR_CERT_CHECK_SECONDS", "1800"))


def cert_bucket(days_left):
    """Which alert threshold applies: -1 = expired, None = nothing to report."""
    if days_left < 0:
        return -1
    for t in CERT_BUCKETS:
        if days_left <= t:
            return t
    return None


def cert_status():
    """Expiry state of the certificate the running server is presenting (None if not on HTTPS)."""
    info = NET_RUNNING.get("cert_info")
    if not NET_RUNNING["https"] or not info:
        return None
    expires = datetime.fromisoformat(info["expires_iso"])  # UTC, naive
    secs = (expires - datetime.utcnow()).total_seconds()
    days_left = int(secs // 86400)  # floor: -0.2 days -> -1
    level = "expired" if secs <= 0 else "critical" if days_left <= 7 else "warning" if days_left <= 30 else "ok"
    cfg = netconfig.load(CONFIG_PATH)
    pending_path = cfg["cert_file"] or os.path.join(TLS_DIR, "server.crt")
    return dict(subject=info["subject"], expires=info["expires"], days_left=days_left, level=level,
                restart_pending=netconfig.cert_fingerprint(pending_path) != NET_RUNNING.get("cert_fp"))


def _get_setting(key):
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _set_setting(key, value):
    with DB_LOCK, get_db() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def check_cert_alert():
    """Email once per threshold (30/14/7/3/1/0 days) and daily once expired."""
    st = cert_status()
    if not st:
        return
    bucket = cert_bucket(st["days_left"])
    if bucket is None:
        return
    cfg = load_email_cfg()
    if not cfg["enabled"] or not cfg.get("notify_cert"):
        return
    marker = f"{NET_RUNNING.get('cert_fp')}|{bucket}|{datetime.now():%Y-%m-%d}" if bucket == -1 \
        else f"{NET_RUNNING.get('cert_fp')}|{bucket}"
    if _get_setting("cert_alert") == marker:
        return
    if bucket == -1:
        subject = f"[ITVR Backups] HTTPS certificate EXPIRED ({st['subject']})"
        lead = f"The HTTPS certificate for ITVR Backups expired on {st['expires']}. Browsers will block access."
    else:
        subject = f"[ITVR Backups] HTTPS certificate expires in {st['days_left']} day(s) ({st['subject']})"
        lead = f"The HTTPS certificate for ITVR Backups expires on {st['expires']} ({st['days_left']} day(s) left)."
    body = (f"{lead}\n\nCertificate: {st['subject']}\n\nTo renew: sign in, open Settings > Remote access, "
            "upload the new certificate and key, then restart ITVR Backups.")
    if st["restart_pending"]:
        body += "\n\nNote: a newer certificate has already been uploaded. Restart the app to start using it."
    mailer.send_email(cfg, subject, body)
    _set_setting("cert_alert", marker)  # only after a successful send, so failures retry


def cert_watch_loop():
    time.sleep(5)
    while True:
        try:
            check_cert_alert()
        except Exception as e:
            log.warning("certificate alert check failed: %s", e)
        time.sleep(CERT_CHECK_SECONDS)


# ---- network / remote access settings
def _access_urls(scheme, port):
    names = []
    host = socket.gethostname()
    if host:
        names.append(host)
    names += sorted(netconfig._local_ips())
    return [f"{scheme}://{n}:{port}" for n in names]


def _net_status():
    cfg = netconfig.load(CONFIG_PATH)
    run = dict(NET_RUNNING)
    wants_https = cfg["https"] or cfg["allow_remote"]
    want_host = "0.0.0.0" if cfg["allow_remote"] else "127.0.0.1"
    cert_path = cfg["cert_file"] or os.path.join(TLS_DIR, "server.crt")
    restart = (want_host != run["host"] or cfg["port"] != run["port"] or wants_https != run["https"])
    if wants_https and run["https"]:
        restart = restart or netconfig.cert_fingerprint(cert_path) != run.get("cert_fp")
    scheme = "https" if run["https"] else "http"
    urls = _access_urls(scheme, run["port"]) if run["host"] == "0.0.0.0" \
        else [f"{scheme}://localhost:{run['port']}"]
    public_run = {k: v for k, v in run.items() if k not in ("cert_fp", "cert_info")}
    public_cfg = {k: v for k, v in cfg.items() if k not in ("cert_file", "key_file")}
    return dict(config=public_cfg, running=public_run, restart_required=restart, urls=urls,
                certificate=dict(custom=bool(cfg["cert_file"]), info=netconfig.inspect_cert(cert_path)))


@app.get("/api/settings/network")
@role_required("admin")
def api_net_get():
    return jsonify(_net_status())


@app.put("/api/settings/network")
@role_required("admin")
def api_net_put():
    data = dict(request.get_json(silent=True) or {})
    existing = netconfig.load(CONFIG_PATH)
    # certificate paths are only ever set by the upload endpoint, never by the browser
    data["cert_file"], data["key_file"] = existing["cert_file"], existing["key_file"]
    try:
        cfg = netconfig.validate(data)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    netconfig.save(CONFIG_PATH, cfg)
    audit(f"remote access settings saved (allow_remote={cfg['allow_remote']}, port={cfg['port']}, https={cfg['https']})")
    return jsonify(_net_status())


@app.post("/api/settings/network/certificate")
@role_required("admin")
def api_cert_upload():
    """Upload a PEM certificate (+ private key, or one bundle containing both)."""
    cert_f, key_f = request.files.get("cert"), request.files.get("key")
    if not cert_f:
        return jsonify(error="Choose a certificate file"), 400
    cert_bytes = cert_f.read(netconfig.MAX_PEM_BYTES + 1)
    key_bytes = key_f.read(netconfig.MAX_PEM_BYTES + 1) if key_f else None
    passphrase = request.form.get("passphrase", "")[:256] or None
    try:
        cert_path, key_path = netconfig.install_custom_cert(TLS_DIR, cert_bytes, key_bytes or None, passphrase)
    except netconfig.PassphraseRequired as e:
        return jsonify(error=str(e), need_passphrase=True), 400
    except ValueError as e:
        return jsonify(error=str(e)), 400
    cfg = netconfig.load(CONFIG_PATH)
    cfg["cert_file"], cfg["key_file"] = cert_path, key_path
    netconfig.save(CONFIG_PATH, cfg)
    audit("HTTPS certificate uploaded")
    return jsonify(_net_status())


@app.delete("/api/settings/network/certificate")
@role_required("admin")
def api_cert_remove():
    """Go back to the auto-generated self-signed certificate."""
    cfg = netconfig.load(CONFIG_PATH)
    cfg["cert_file"], cfg["key_file"] = "", ""
    netconfig.save(CONFIG_PATH, cfg)
    netconfig.remove_custom_cert(TLS_DIR)  # the running server already holds its cert in memory
    audit("uploaded HTTPS certificate removed")
    return jsonify(_net_status())


@app.get("/static/<path:name>")
def static_files(name):
    return send_from_directory(STATIC_DIR, name)


def cli_reset_password(args):
    """`python app.py reset-password USERNAME`: recover access without the web UI (run on the server)."""
    init_db()
    username = args[0].strip() if args else input("Username to reset: ").strip()
    with DB_LOCK, get_db() as c:
        row = c.execute("SELECT id, username FROM users WHERE username=?", (username,)).fetchone()
        if not row:
            names = [r["username"] for r in c.execute("SELECT username FROM users ORDER BY username")]
            # catch the usual slips: different letter case, or punctuation/quotes copied along with the name
            loose = username.strip(" .,;:'\"`").lower()
            close = [n for n in names if n.lower() == loose]
            print(f"No user named '{username}'." + (
                f" Did you mean '{close[0]}'? Run: reset-password {close[0]}  (usernames are case-sensitive)"
                if close else f" Existing users: {', '.join(names) or '(none)'}"))
            return 1
    password = getpass.getpass(f"New password for {row['username']}: ")
    if password != getpass.getpass("Confirm new password: "):
        print("The passwords do not match. Nothing was changed.")
        return 1
    err = _credential_error(row["username"], password)
    if err:
        print(err + ". Nothing was changed.")
        return 1
    with DB_LOCK, get_db() as c:
        c.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_pw(password), row["id"]))
    log.info("AUDIT CLI password reset for user '%s'", _clean_log(row["username"], 64))
    print(f"Password updated for {row['username']}. You can sign in now.")
    return 0


def _is_loopback(host):
    return host in ("127.0.0.1", "localhost", "::1")


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "reset-password":
        sys.exit(cli_reset_password(sys.argv[2:]))
    log.info("ITVR Backups %s starting (data folder: %s)", APP_VERSION, DATA_DIR)
    init_db()
    migrate_plaintext_secrets()

    cfg = netconfig.load(CONFIG_PATH)
    host = os.environ.get("ITVR_HOST") or ("0.0.0.0" if cfg["allow_remote"] else "127.0.0.1")
    port = int(os.environ.get("ITVR_PORT") or cfg["port"])
    https = bool(cfg["https"]) or os.environ.get("ITVR_HTTPS") == "1"
    note = ""
    if not _is_loopback(host):
        https = True  # never serve logins over plain HTTP to the network

    adapter = cert = key = None
    if https:
        try:
            if cfg["cert_file"] and cfg["key_file"]:
                cert, key = cfg["cert_file"], cfg["key_file"]
            else:
                cert, key = netconfig.ensure_self_signed(TLS_DIR)
            from cheroot.ssl.builtin import BuiltinSSLAdapter
            adapter = BuiltinSSLAdapter(cert, key)
            adapter.context.minimum_version = ssl.TLSVersion.TLSv1_2
        except Exception as e:
            # Never fall back to plain HTTP on the network: go local-only instead.
            note = f"TLS setup failed ({e}). Running local-only over HTTP."
            log.warning("%s", note)
            host, https, adapter = "127.0.0.1", False, None

    app.config["SESSION_COOKIE_SECURE"] = https
    NET_RUNNING.update(host=host, port=port, https=https, note=note,
                       cert_fp=netconfig.cert_fingerprint(cert) if adapter else None,
                       cert_info=netconfig.inspect_cert(cert) if adapter else None)

    from cheroot.wsgi import Server
    server = Server((host, port), app, numthreads=20, server_name="ITVR")
    if adapter:
        server.ssl_adapter = adapter

    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=cert_watch_loop, daemon=True).start()
    scheme = "https" if https else "http"
    shown = "localhost" if _is_loopback(host) else (socket.gethostname() or host)
    log.info("ITVR Backups running on %s://%s:%s%s", scheme, shown, port,
             "  (reachable from the network)" if not _is_loopback(host) else "")
    with DB_LOCK, get_db() as c:
        if c.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            log.info("No administrator exists yet: open %s://localhost:%s on this computer to finish setup",
                     scheme, port)
    try:
        server.start()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


if __name__ == "__main__":
    main()

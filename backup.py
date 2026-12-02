"""Backups: consistent snapshots, downloadable bundles, validated restore, automatic safety copies."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime

import db
from richtext import html_to_text

SQLITE_MAGIC = b"SQLite format 3\x00"
KEEP_AUTO = int(os.getenv("BACKUP_KEEP", "20"))
REQUIRED_COLUMNS = {"ref", "issue", "recommendations", "status"}


# ---------------------------------------------------------------- snapshots
def snapshot_to(dest: str) -> None:
    """Write a transactionally consistent copy of the live database (safe while others are editing)."""
    src = db.connect()
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode=DELETE")   # one self-contained file, no -wal/-shm
    finally:
        dst.close()
        src.close()


def snapshot_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "snapshot.db")
        snapshot_to(p)
        with open(p, "rb") as f:
            return f.read()


def backup_filename(ext: str = "db") -> str:
    import config
    return f"{config.EXPORT_PREFIX}_backup_{db.now().strftime('%Y%m%d_%H%M%S')}.{ext}"


def bundle_bytes() -> bytes:
    """ZIP with the .db snapshot + readable exports + restore instructions."""
    import config
    df = db.load_items()
    logs = db.get_logs(limit=100000)
    plain = df.copy()
    for c in plain.columns:
        if c in db.RICH_FIELDS or c.startswith("cf_"):
            plain[c] = plain[c].map(html_to_text)
    manifest = {
        "app": config.APP_NAME, "created": db.stamp(), "schema_version": db.SCHEMA_VERSION,
        "items": int(len(df)), "log_entries": int(len(logs)), "custom_columns": db.custom_columns(),
    }
    readme = (
        f"{config.APP_NAME} - backup bundle\n\nCreated: {manifest['created']}\nItems: {manifest['items']}\n\n"
        "To restore: open the app > Backup & Restore tab > upload the .db file in this zip (or the zip itself).\n"
        "items.csv / items.json / activity_log.csv are for reading and archiving; only the .db file can be restored.\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(backup_filename("db"), snapshot_bytes())
        z.writestr("items.csv", plain.to_csv(index=False).encode("utf-8-sig"))
        z.writestr("items.json", json.dumps(df.to_dict("records"), ensure_ascii=False, indent=1))
        z.writestr("activity_log.csv", logs.to_csv(index=False).encode("utf-8-sig"))
        z.writestr("MANIFEST.json", json.dumps(manifest, indent=1))
        z.writestr("README.txt", readme)
    return buf.getvalue()


# ---------------------------------------------------------------- local safety copies
def list_backups() -> list[dict]:
    if not os.path.isdir(db.BACKUP_DIR):
        return []
    out = []
    for n in os.listdir(db.BACKUP_DIR):
        p = os.path.join(db.BACKUP_DIR, n)
        if n.endswith(".db") and os.path.isfile(p):
            st = os.stat(p)
            out.append({"name": n, "path": p, "size": st.st_size, "mtime": st.st_mtime})
    return sorted(out, key=lambda x: x["mtime"], reverse=True)


def auto_backup(reason: str = "auto", force: bool = False) -> str | None:
    """Save a safety copy in BACKUP_DIR and prune old ones. Skipped for an empty database unless forced."""
    try:
        if not force and db.count_items() == 0:
            return None
        os.makedirs(db.BACKUP_DIR, exist_ok=True)
        safe = "".join(ch for ch in reason if ch.isalnum() or ch in "-_")[:30] or "auto"
        path = os.path.join(db.BACKUP_DIR, f"auto_{db.now().strftime('%Y%m%d_%H%M%S')}_{safe}.db")
        snapshot_to(path)
        autos = [b for b in list_backups() if b["name"].startswith("auto_")]
        for old in autos[KEEP_AUTO:]:
            try:
                os.remove(old["path"])
            except OSError:
                pass
        return path
    except Exception:           # a failed safety copy must never block the user's action
        return None


_last_check = 0.0


def maybe_daily_backup(max_age_hours: float = 24) -> str | None:
    """Cheap to call on every page load: looks at the folder at most every 10 minutes."""
    global _last_check
    if time.time() - _last_check < 600:
        return None
    _last_check = time.time()
    autos = [b for b in list_backups() if b["name"].startswith("auto_")]
    if autos and (time.time() - autos[0]["mtime"]) < max_age_hours * 3600:
        return None
    return auto_backup("daily")


def read_backup_file(name: str) -> bytes | None:
    """Only files that are in the backup folder listing can be read (no path tricks)."""
    for b in list_backups():
        if b["name"] == name:
            with open(b["path"], "rb") as f:
                return f.read()
    return None


# ---------------------------------------------------------------- validate + restore
def extract_db_from_upload(data: bytes, workdir: str) -> tuple[str | None, str]:
    """Accepts a raw .db or a .zip containing one. Returns (path, error)."""
    if data[:16] == SQLITE_MAGIC:
        p = os.path.join(workdir, "upload.db")
        with open(p, "wb") as f:
            f.write(data)
        return p, ""
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            dbs = [n for n in z.namelist() if n.lower().endswith(".db") and not n.startswith("__MACOSX")]
            if not dbs:
                return None, "The zip file does not contain a .db backup."
            info = z.getinfo(dbs[0])
            if info.file_size > 500 * 1024 * 1024:
                return None, "The database inside the zip is unreasonably large."
            p = os.path.join(workdir, "upload.db")
            with z.open(dbs[0]) as src, open(p, "wb") as dst:
                shutil.copyfileobj(src, dst)
        return p, ""
    return None, "That file is not a SQLite database (.db) or a backup bundle (.zip)."


def validate_backup(path: str) -> dict:
    """Open read-only, check integrity and structure. Never touches the live database."""
    info = {"ok": False, "error": "", "items": 0, "logs": 0, "last_change": "", "size": os.path.getsize(path)}
    try:
        with open(path, "rb") as f:
            if f.read(16) != SQLITE_MAGIC:
                info["error"] = "Not a SQLite database file."
                return info
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            res = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if res != "ok":
                info["error"] = f"Database failed the integrity check: {res}"
                return info
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "audit_items" not in tables:
                info["error"] = "This database has no 'audit_items' table - it is not a backup of this tracker."
                return info
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(audit_items)")}
            missing = REQUIRED_COLUMNS - cols
            if missing:
                info["error"] = "Backup is from an incompatible version (missing columns: " + ", ".join(sorted(missing)) + ")."
                return info
            info["items"] = conn.execute("SELECT COUNT(*) FROM audit_items").fetchone()[0]
            if "logs" in tables:
                info["logs"] = conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
                lcols = {r["name"] for r in conn.execute("PRAGMA table_info(logs)")}
                tcol = "ts" if "ts" in lcols else ("timestamp" if "timestamp" in lcols else None)
                if tcol:
                    r = conn.execute(f"SELECT MAX({tcol}) FROM logs").fetchone()
                    info["last_change"] = r[0] or ""
            info["ok"] = True
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        info["error"] = f"Could not read the database: {e}"
    return info


def restore_from(path: str, user: str = "Anonymous") -> dict:
    """Replace the live data with the backup at `path` (after validating it and saving a safety copy)."""
    info = validate_backup(path)
    if not info["ok"]:
        raise ValueError(info["error"])
    safety = auto_backup("before-restore")
    src = sqlite3.connect(path)
    dst = db.connect()
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    db.reset_ready()
    db.init_db()                       # upgrade older backups (adds any missing columns/tables)
    conn = db.connect()
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    db.log_action(f"♻️ Database restored from a backup file ({info['items']} items). "
                  f"Previous data saved as {os.path.basename(safety) if safety else 'n/a'}.", user, "restore-db")
    info["safety_copy"] = safety
    return info

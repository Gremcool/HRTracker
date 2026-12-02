"""SQLite data layer for the audit action-plan tracker.

* Every write is one atomic transaction that also writes the audit-trail rows.
* SQL only ever uses parameters and column names from fixed whitelists.
* Deleted rows go to a recycle bin; field-level history is kept in `logs`.
* Schema is created/upgraded by `ensure_schema()` (also used after a restore).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

import pandas as pd

import config
from deadlines import parse_deadline
from richtext import join_people, sanitize_html, split_people

SCHEMA_VERSION = 1
DB_FILE = os.path.abspath(os.getenv("DATABASE_PATH") or config.DEFAULT_DB_NAME)
BACKUP_DIR = os.path.abspath(os.getenv("BACKUP_DIR") or os.path.join(os.path.dirname(DB_FILE), "backups"))
os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)

STANDARD_FIELDS = ["ref", "section", "issue", "recommendations", "corrective", "deadline", "due_date",
                   "responsible", "status", "comments"]
EDITABLE_FIELDS = ["section", "issue", "recommendations", "corrective", "deadline", "due_date",
                   "responsible", "status", "comments"]
RICH_FIELDS = {"issue", "recommendations", "corrective"}
DOC_FIELDS = ["section", "issue", "recommendations", "corrective", "deadline", "responsible"]  # refreshed by "update" imports
MAX_LOG_VALUE = 20000

# column -> SQL type/default; used to create the table AND to upgrade older databases
_ITEM_COLUMNS = {
    "section": "TEXT NOT NULL DEFAULT ''", "issue": "TEXT NOT NULL DEFAULT ''",
    "recommendations": "TEXT NOT NULL DEFAULT ''", "corrective": "TEXT NOT NULL DEFAULT ''",
    "deadline": "TEXT NOT NULL DEFAULT ''", "due_date": "TEXT NOT NULL DEFAULT ''",
    "due_source": "TEXT NOT NULL DEFAULT ''", "responsible": "TEXT NOT NULL DEFAULT ''",
    "status": "TEXT NOT NULL DEFAULT 'Pending'", "comments": "TEXT NOT NULL DEFAULT ''",
    "extra": "TEXT NOT NULL DEFAULT '{}'", "position": "INTEGER NOT NULL DEFAULT 0",
    "created_at": "TEXT NOT NULL DEFAULT ''", "updated_at": "TEXT NOT NULL DEFAULT ''",
    "updated_by": "TEXT NOT NULL DEFAULT ''",
}
_RESERVED_KEYS = set(STANDARD_FIELDS) | set(_ITEM_COLUMNS) | {"id"}

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(os.getenv("APP_TIMEZONE", "Africa/Kigali"))
except Exception:  # tzdata missing
    TZ = timezone(timedelta(hours=2))

_init_lock = threading.Lock()
_ready = False


def now() -> datetime:
    return datetime.now(TZ)


def today() -> date:
    return now().date()


def stamp() -> str:
    return now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- connections
def connect(path: str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or DB_FILE, timeout=15, isolation_level=None)  # autocommit; we BEGIN explicitly
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def reader():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction():
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------- schema
def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create missing tables / add missing columns. Safe to run repeatedly."""
    cols_sql = ", ".join(f"{c} {t}" for c, t in _ITEM_COLUMNS.items())
    conn.execute(f"CREATE TABLE IF NOT EXISTS audit_items (ref TEXT PRIMARY KEY, {cols_sql})")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(audit_items)")}
    for col, typ in _ITEM_COLUMNS.items():
        if col not in have:
            conn.execute(f"ALTER TABLE audit_items ADD COLUMN {col} {typ}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_items_position ON audit_items(position)")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS custom_columns (key TEXT PRIMARY KEY, label TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0)")
    conn.execute("""CREATE TABLE IF NOT EXISTS logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL DEFAULT '', user TEXT NOT NULL DEFAULT '',
        action TEXT NOT NULL DEFAULT '', ref TEXT, field TEXT, old_value TEXT, new_value TEXT,
        message TEXT NOT NULL DEFAULT '')""")
    lhave = {r["name"] for r in conn.execute("PRAGMA table_info(logs)")}
    for col in ("ts", "user", "action", "ref", "field", "old_value", "new_value", "message"):
        if col not in lhave:  # very old log table (timestamp/message only)
            conn.execute(f"ALTER TABLE logs ADD COLUMN {col} TEXT")
    if "timestamp" in lhave and "ts" not in lhave:
        conn.execute("UPDATE logs SET ts = timestamp WHERE ts IS NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_ref ON logs(ref)")
    conn.execute("""CREATE TABLE IF NOT EXISTS options (
        kind TEXT NOT NULL, value TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (kind, value))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS trash (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT, deleted_at TEXT, deleted_by TEXT, data TEXT)""")
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")


def init_db() -> None:
    """Idempotent, thread-safe, and cheap after the first call in a process."""
    global _ready
    if _ready:
        return
    with _init_lock:
        if _ready:
            return
        conn = connect()
        try:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.Error:
                pass
            conn.execute("BEGIN IMMEDIATE")
            ensure_schema(conn)
            sync_options(conn)
            conn.execute("COMMIT")
        finally:
            conn.close()
        _ready = True


def reset_ready() -> None:
    """Tests / restore: force `init_db` to run again."""
    global _ready
    _ready = False


# ---------------------------------------------------------------- meta + logs
def get_meta(key: str, default: str | None = None):
    with reader() as c:
        r = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_meta(key: str, value: str, conn=None) -> None:
    sql = "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    if conn is not None:
        conn.execute(sql, (key, value))
        return
    with transaction() as c:
        c.execute(sql, (key, value))


def _trunc(v):
    if v is None:
        return None
    v = str(v)
    return v if len(v) <= MAX_LOG_VALUE else v[:MAX_LOG_VALUE] + " …[truncated]"


def _log(conn, user, action, message, ref=None, field=None, old=None, new=None):
    conn.execute(
        "INSERT INTO logs(ts,user,action,ref,field,old_value,new_value,message) VALUES (?,?,?,?,?,?,?,?)",
        (stamp(), user or "Anonymous", action, ref, field, _trunc(old), _trunc(new), message))


def log_action(message: str, user: str = "Anonymous", action: str = "info", ref: str | None = None) -> None:
    with transaction() as c:
        _log(c, user, action, message, ref)


def fingerprint() -> int:
    """Changes whenever anything is written (every write adds a log row). Used as a cache key."""
    with reader() as c:
        return c.execute("SELECT COALESCE(MAX(id),0) FROM logs").fetchone()[0]


def get_logs(limit: int = 500, ref: str | None = None, user: str | None = None,
             action: str | None = None, search: str | None = None) -> pd.DataFrame:
    where, args = [], []
    if ref:
        where.append("ref = ?"); args.append(ref)
    if user:
        where.append("user = ?"); args.append(user)
    if action:
        where.append("action = ?"); args.append(action)
    if search:
        where.append("(message LIKE ? OR old_value LIKE ? OR new_value LIKE ?)")
        args += [f"%{search}%"] * 3
    sql = "SELECT id, COALESCE(ts, '') AS ts, user, action, ref, field, old_value, new_value, message FROM logs"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    with reader() as c:
        return pd.read_sql_query(sql, c, params=args)


def log_users_and_actions():
    with reader() as c:
        users = [r[0] for r in c.execute("SELECT DISTINCT user FROM logs WHERE user<>'' ORDER BY user")]
        acts = [r[0] for r in c.execute("SELECT DISTINCT action FROM logs WHERE action<>'' ORDER BY action")]
    return users, acts


# ---------------------------------------------------------------- helpers
def _label(field: str) -> str:
    return config.FIELD_LABELS.get(field, field.replace("_", " ").title())


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:40]


def _clean(field: str, value):
    v = "" if value is None or (isinstance(value, float) and pd.isna(value)) else value
    if isinstance(v, (date, datetime)):
        v = v.strftime("%Y-%m-%d")
    v = str(v)
    if field in RICH_FIELDS:
        return sanitize_html(v)
    if field == "comments":
        return v.strip()
    if field == "responsible":
        return join_people([v])
    v = re.sub(r"\s+", " ", v).strip()
    if field == "due_date" and v:
        try:
            v = datetime.strptime(v[:10], "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            raise ValueError(f"Invalid due date '{v}' (use YYYY-MM-DD).")
    if field == "status" and not v:
        v = "Pending"
    return v


def _parse_due(deadline_text: str) -> str:
    d = parse_deadline(deadline_text, config.REFERENCE_DATE, config.FY_START)
    return d.isoformat() if d else ""


def valid_ref(ref) -> str:
    ref = re.sub(r"\s+", " ", str(ref or "")).strip()
    if not ref:
        raise ValueError("Reference (Ref) is required.")
    if len(ref) > 40:
        raise ValueError("Reference (Ref) is too long (max 40 characters).")
    return ref


def _next_position(conn) -> int:
    return conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM audit_items").fetchone()[0]


def _custom_keys(conn) -> dict:
    return {r["key"]: r["label"] for r in conn.execute("SELECT key,label FROM custom_columns ORDER BY position, key")}


def _apply_update(conn, ref: str, changes: dict, user: str, action: str = "edit") -> list[str]:
    row = conn.execute("SELECT * FROM audit_items WHERE ref=?", (ref,)).fetchone()
    if row is None:
        raise KeyError(f"Item '{ref}' no longer exists (it may have been deleted by someone else).")
    custom = _custom_keys(conn)
    extra = json.loads(row["extra"] or "{}")
    sets: dict = {}
    events: list = []
    extra_changed = False
    for field, raw in changes.items():
        if field.startswith("cf_"):
            key = field[3:]
            if key not in custom:
                raise ValueError(f"Unknown custom column '{key}'.")
            new, old = _clean("issue", raw), extra.get(key, "")  # custom fields are rich text
            if new != old:
                if new:
                    extra[key] = new
                else:
                    extra.pop(key, None)
                extra_changed = True
                events.append((custom[key], old, new))
        elif field in EDITABLE_FIELDS:
            new, old = _clean(field, raw), row[field]
            if new != old:
                sets[field] = new
                events.append((_label(field), old, new))
        else:
            raise ValueError(f"Field '{field}' cannot be edited.")
    if not events:
        return []
    if "due_date" in sets:
        sets["due_source"] = "manual"
    elif "deadline" in sets and row["due_source"] != "manual":
        sets["due_date"] = _parse_due(sets["deadline"])
        sets["due_source"] = "auto" if sets["due_date"] else ""
    if extra_changed:
        sets["extra"] = json.dumps(extra, ensure_ascii=False)
    sets["updated_at"], sets["updated_by"] = stamp(), user or "Anonymous"
    for kind in OPTION_KINDS:
        if kind in sets:
            _ensure_options(conn, kind, sets[kind])
    assignments = ", ".join(f"{c}=?" for c in sets)  # column names come from the whitelist above
    conn.execute(f"UPDATE audit_items SET {assignments} WHERE ref=?", (*sets.values(), ref))
    for label, old, new in events:
        _log(conn, user, action, f"✏️ {ref}: '{label}' updated", ref, label, old, new)
    return [e[0] for e in events]


def _norm(field: str, value) -> str:
    """Normalise a value exactly the way it would be stored, so comparisons ignore cosmetic differences."""
    return _clean("issue" if field.startswith("cf_") else field, value)


def diff_changes(snapshot: dict, wanted: dict) -> dict:
    """Fields whose wanted value differs from what the user saw when they opened the editor."""
    return {f: v for f, v in wanted.items() if _norm(f, v) != _norm(f, snapshot.get(f, ""))}


def conflicting_fields(snapshot: dict, current: dict, changes: dict) -> list[str]:
    """Fields the user changed that somebody else ALSO changed (to something different) in the meantime."""
    out = []
    for f, v in changes.items():
        cur = _norm(f, current.get(f, ""))
        if cur != _norm(f, snapshot.get(f, "")) and cur != _norm(f, v):
            out.append(f)
    return out


# ---------------------------------------------------------------- reads
def custom_columns() -> list[tuple[str, str]]:
    with reader() as c:
        return list(_custom_keys(c).items())


def load_items() -> pd.DataFrame:
    """All items in document order. Custom fields become `cf_<key>` columns."""
    with reader() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM audit_items ORDER BY position, rowid")]
        custom = list(_custom_keys(c))
    cols = STANDARD_FIELDS + ["due_source", "updated_at", "updated_by"] + [f"cf_{k}" for k in custom]
    data = []
    for r in rows:
        extra = json.loads(r.get("extra") or "{}")
        d = {k: r.get(k, "") for k in STANDARD_FIELDS + ["due_source", "updated_at", "updated_by"]}
        for k in custom:
            d[f"cf_{k}"] = extra.get(k, "")
        data.append(d)
    return pd.DataFrame(data, columns=cols).fillna("")


def get_item(ref: str) -> dict | None:
    with reader() as c:
        r = c.execute("SELECT * FROM audit_items WHERE ref=?", (ref,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        extra = json.loads(d.pop("extra", "{}") or "{}")
        for k in _custom_keys(c):
            d[f"cf_{k}"] = extra.get(k, "")
    return d


def count_items() -> int:
    with reader() as c:
        return c.execute("SELECT COUNT(*) FROM audit_items").fetchone()[0]


# ---------------------------------------------------------------- writes
def add_item(item: dict, user: str = "Anonymous") -> str:
    ref = valid_ref(item.get("ref"))
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM audit_items WHERE ref=?", (ref,)).fetchone():
            raise ValueError(f"Reference '{ref}' already exists.")
        _insert(conn, ref, item, user)
        _log(conn, user, "add", f"➕ Added action item '{ref}'", ref)
    return ref


def _insert(conn, ref, item, user, position=None, extra=None):
    vals = {f: _clean(f, item.get(f, "")) for f in EDITABLE_FIELDS if f != "due_date"}
    due = _clean("due_date", item.get("due_date", ""))
    src = "manual" if due else ""
    if not due:
        due = _parse_due(vals["deadline"])
        src = "auto" if due else ""
    for kind in OPTION_KINDS:
        _ensure_options(conn, kind, vals.get(kind, ""))
    custom = _custom_keys(conn)
    ex = dict(extra or {})
    for k in custom:
        v = _clean("issue", item.get(f"cf_{k}", ""))
        if v:
            ex[k] = v
    cols = {"ref": ref, **vals, "due_date": due, "due_source": src, "extra": json.dumps(ex, ensure_ascii=False),
            "position": position if position is not None else _next_position(conn),
            "created_at": stamp(), "updated_at": stamp(), "updated_by": user or "Anonymous"}
    conn.execute(f"INSERT INTO audit_items ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


def update_item(ref: str, changes: dict, user: str = "Anonymous") -> list[str]:
    with transaction() as conn:
        return _apply_update(conn, ref, changes, user)


def bulk_update(updates: list[tuple[str, dict]], user: str = "Anonymous") -> int:
    """Apply many inline edits in ONE transaction. Returns number of fields changed."""
    n = 0
    with transaction() as conn:
        for ref, changes in updates:
            try:
                n += len(_apply_update(conn, ref, changes, user, action="inline-edit"))
            except KeyError:
                continue  # row was deleted meanwhile
    return n


def rename_ref(old: str, new: str, user: str = "Anonymous") -> None:
    new = valid_ref(new)
    if new == old:
        return
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM audit_items WHERE ref=?", (new,)).fetchone():
            raise ValueError(f"Reference '{new}' already exists.")
        if conn.execute("UPDATE audit_items SET ref=?, updated_at=?, updated_by=? WHERE ref=?",
                        (new, stamp(), user, old)).rowcount == 0:
            raise KeyError(f"Item '{old}' not found.")
        conn.execute("UPDATE logs SET ref=? WHERE ref=?", (new, old))
        _log(conn, user, "rename", f"🏷️ Ref renamed '{old}' → '{new}'", new, "Ref", old, new)


def delete_item(ref: str, user: str = "Anonymous") -> bool:
    with transaction() as conn:
        row = conn.execute("SELECT * FROM audit_items WHERE ref=?", (ref,)).fetchone()
        if row is None:
            return False
        conn.execute("INSERT INTO trash(ref,deleted_at,deleted_by,data) VALUES (?,?,?,?)",
                     (ref, stamp(), user, json.dumps(dict(row), ensure_ascii=False)))
        conn.execute("DELETE FROM audit_items WHERE ref=?", (ref,))
        _log(conn, user, "delete", f"🗑️ Deleted action item '{ref}' (moved to recycle bin)", ref)
    return True


def list_trash() -> pd.DataFrame:
    with reader() as c:
        rows = c.execute("SELECT id, ref, deleted_at, deleted_by, data FROM trash ORDER BY id DESC").fetchall()
    out = []
    for r in rows:
        d = json.loads(r["data"])
        out.append({"id": r["id"], "ref": r["ref"], "deleted_at": r["deleted_at"], "deleted_by": r["deleted_by"],
                    "issue": d.get("issue", ""), "responsible": d.get("responsible", "")})
    return pd.DataFrame(out, columns=["id", "ref", "deleted_at", "deleted_by", "issue", "responsible"])


def restore_trash(trash_id: int, user: str = "Anonymous") -> str:
    with transaction() as conn:
        r = conn.execute("SELECT * FROM trash WHERE id=?", (trash_id,)).fetchone()
        if r is None:
            raise KeyError("That recycle-bin entry no longer exists.")
        d = json.loads(r["data"])
        ref = d["ref"]
        if conn.execute("SELECT 1 FROM audit_items WHERE ref=?", (ref,)).fetchone():
            raise ValueError(f"An item with Ref '{ref}' already exists - rename or delete it first.")
        item = {f: d.get(f, "") for f in EDITABLE_FIELDS}
        _insert(conn, ref, item, user, position=d.get("position") or None, extra=json.loads(d.get("extra") or "{}"))
        conn.execute("UPDATE audit_items SET due_date=?, due_source=? WHERE ref=?",
                     (d.get("due_date", ""), d.get("due_source", ""), ref))
        conn.execute("DELETE FROM trash WHERE id=?", (trash_id,))
        _log(conn, user, "restore", f"♻️ Restored action item '{ref}' from the recycle bin", ref)
    return ref


def purge_trash(trash_id: int | None, user: str = "Anonymous") -> int:
    with transaction() as conn:
        if trash_id is None:
            n = conn.execute("DELETE FROM trash").rowcount
        else:
            n = conn.execute("DELETE FROM trash WHERE id=?", (trash_id,)).rowcount
        if n:
            _log(conn, user, "purge", f"🔥 Permanently removed {n} item(s) from the recycle bin")
    return n


# ---------------------------------------------------------------- custom columns
def add_custom_column(label: str, user: str = "Anonymous") -> str:
    label = re.sub(r"\s+", " ", (label or "")).strip()[:60]
    key = _slug(label)
    if not key:
        raise ValueError("Column name must contain letters or numbers.")
    if key in _RESERVED_KEYS:
        raise ValueError(f"'{label}' clashes with a built-in column name.")
    with transaction() as conn:
        if key in _custom_keys(conn):
            raise ValueError(f"A custom column named '{label}' already exists.")
        pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM custom_columns").fetchone()[0]
        conn.execute("INSERT INTO custom_columns(key,label,position) VALUES (?,?,?)", (key, label, pos))
        _log(conn, user, "column", f"➕ Added custom column '{label}'", None, "Column", None, label)
    return key


def remove_custom_column(key: str, user: str = "Anonymous") -> int:
    with transaction() as conn:
        custom = _custom_keys(conn)
        if key not in custom:
            raise KeyError("Column not found.")
        n = 0
        for r in conn.execute("SELECT ref, extra FROM audit_items").fetchall():
            ex = json.loads(r["extra"] or "{}")
            if key in ex:
                ex.pop(key)
                conn.execute("UPDATE audit_items SET extra=? WHERE ref=?", (json.dumps(ex, ensure_ascii=False), r["ref"]))
                n += 1
        conn.execute("DELETE FROM custom_columns WHERE key=?", (key,))
        _log(conn, user, "column", f"🗑️ Removed custom column '{custom[key]}' ({n} values cleared)", None, "Column", custom[key], None)
    return n


# ---------------------------------------------------------------- bulk import
def import_items(items: list[dict], mode: str, user: str = "Anonymous", source: str = "",
                 extra_columns: list[tuple[str, str]] | None = None) -> dict:
    """mode: 'add' (new refs only) | 'update' (refresh document fields, keep status/comments) | 'replace'.

    One transaction: either everything is imported or nothing is.
    """
    if mode not in ("add", "update", "replace"):
        raise ValueError("Unknown import mode.")
    res = {"added": 0, "updated": 0, "unchanged": 0, "skipped": 0, "removed": 0}
    with transaction() as conn:
        for key, label in extra_columns or []:
            if key and key not in _RESERVED_KEYS and key not in _custom_keys(conn):
                pos = conn.execute("SELECT COALESCE(MAX(position),0)+1 FROM custom_columns").fetchone()[0]
                conn.execute("INSERT INTO custom_columns(key,label,position) VALUES (?,?,?)", (key, label, pos))
        if mode == "replace":
            res["removed"] = conn.execute("DELETE FROM audit_items").rowcount
        for it in items:
            ref = valid_ref(it.get("ref"))
            exists = conn.execute("SELECT 1 FROM audit_items WHERE ref=?", (ref,)).fetchone()
            extra = dict(it.get("extra") or {})
            if not exists:
                _insert(conn, ref, it, user, extra=extra)
                res["added"] += 1
            elif mode == "add":
                res["skipped"] += 1
            else:  # update
                changes = {f: it.get(f, "") for f in DOC_FIELDS}
                for k, v in extra.items():
                    changes[f"cf_{k}"] = v
                changed = _apply_update(conn, ref, changes, user, action="import")
                res["updated" if changed else "unchanged"] += 1
        _log(conn, user, "import",
             f"📁 Import from '{source or 'document'}' ({mode}): {res['added']} added, {res['updated']} updated, "
             f"{res['unchanged']} unchanged, {res['skipped']} skipped, {res['removed']} replaced")
    return res



# ---------------------------------------------------------------- dropdown lists (options)
OPTION_KINDS = ("responsible", "status", "section")
OPTION_LABELS = {"responsible": "Responsible persons / titles", "status": "Statuses", "section": "Sections"}


def _values_of(kind: str, raw) -> list[str]:
    return split_people(raw) if kind == "responsible" else ([str(raw).strip()] if raw and str(raw).strip() else [])


def _ensure_options(conn, kind: str, raw) -> None:
    for v in _values_of(kind, raw):
        conn.execute("INSERT OR IGNORE INTO options(kind,value,position) VALUES (?,?,"
                     "(SELECT COALESCE(MAX(position),0)+1 FROM options WHERE kind=?))", (kind, v, kind))


def sync_options(conn) -> None:
    """Make sure every value already used by an item (and every built-in status) is an offered choice."""
    for s in config.STATUSES:
        _ensure_options(conn, "status", s)
    for r in conn.execute("SELECT section, status, responsible FROM audit_items ORDER BY position, rowid").fetchall():
        for kind in OPTION_KINDS:
            _ensure_options(conn, kind, r[kind])


def get_options(kind: str) -> list[str]:
    if kind not in OPTION_KINDS:
        raise ValueError("Unknown list.")
    with reader() as c:
        vals = [r["value"] for r in c.execute("SELECT value FROM options WHERE kind=? ORDER BY position, value", (kind,))]
    if kind == "responsible":
        return sorted(vals, key=str.lower)
    if kind == "status":
        return [s for s in config.STATUSES if s in vals] + [v for v in vals if v not in config.STATUSES]
    return vals


def option_usage(kind: str) -> dict:
    col = {"responsible": "responsible", "status": "status", "section": "section"}[kind]
    counts: dict = {}
    with reader() as c:
        for r in c.execute(f"SELECT {col} AS v FROM audit_items"):
            for v in _values_of(kind, r["v"]):
                counts[v] = counts.get(v, 0) + 1
    return counts


def protected_options(kind: str) -> set:
    return set(config.STATUSES) if kind == "status" else set()


def add_option(kind: str, value: str, user: str = "Anonymous") -> list[str]:
    if kind not in OPTION_KINDS:
        raise ValueError("Unknown list.")
    vals = _values_of(kind, value) if kind == "responsible" else [re.sub(r"\s+", " ", value or "").strip()]
    vals = [v for v in vals if v]
    if not vals:
        raise ValueError("Type a name first.")
    added = []
    with transaction() as conn:
        have = {r["value"].lower() for r in conn.execute("SELECT value FROM options WHERE kind=?", (kind,))}
        for v in vals:
            if len(v) > 150:
                raise ValueError("That name is too long (max 150 characters).")
            if v.lower() in have:
                raise ValueError(f"'{v}' is already in the list.")
            _ensure_options(conn, kind, v)
            added.append(v)
        _log(conn, user, "list", f"➕ Added to {OPTION_LABELS[kind]}: " + "; ".join(added), None, OPTION_LABELS[kind], None, "; ".join(added))
    return added


def _cascade(conn, kind: str, old: str, new_values: list[str], user: str, label: str) -> int:
    """Replace `old` by `new_values` in every item that uses it. Returns the number of items changed."""
    n = 0
    for r in conn.execute(f"SELECT ref, {kind} AS v FROM audit_items").fetchall():
        cur = r["v"] or ""
        if kind == "responsible":
            toks = split_people(cur)
            if old not in toks:
                continue
            out = []
            for t in toks:
                out.extend(new_values if t == old else [t])
            new = join_people(out)
        else:
            if cur != old:
                continue
            new = new_values[0] if new_values else ""
        conn.execute(f"UPDATE audit_items SET {kind}=?, updated_at=?, updated_by=? WHERE ref=?", (new, stamp(), user, r["ref"]))
        _log(conn, user, "list", f"✏️ {r['ref']}: '{OPTION_LABELS[kind]}' updated ({label})", r["ref"], OPTION_LABELS[kind], cur, new)
        n += 1
    return n


def rename_option(kind: str, old: str, new: str, user: str = "Anonymous") -> int:
    """Rename a choice everywhere. For responsible persons, several names separated by ';' split one choice into many."""
    if kind not in OPTION_KINDS:
        raise ValueError("Unknown list.")
    if old in protected_options(kind):
        raise ValueError(f"'{old}' is a built-in status (the KPI cards and overdue logic depend on it), so it cannot be renamed.")
    news = _values_of(kind, new) if kind == "responsible" else [re.sub(r"\s+", " ", new or "").strip()]
    news = [v for v in news if v]
    if not news:
        raise ValueError("Type the new name.")
    if news == [old]:
        return 0
    with transaction() as conn:
        if not conn.execute("SELECT 1 FROM options WHERE kind=? AND value=?", (kind, old)).fetchone():
            raise KeyError(f"'{old}' is not in the list any more.")
        n = _cascade(conn, kind, old, news, user, f"renamed '{old}' → '{'; '.join(news)}'")
        for v in news:
            _ensure_options(conn, kind, v)
        if old not in news:
            conn.execute("DELETE FROM options WHERE kind=? AND value=?", (kind, old))
        _log(conn, user, "list", f"🏷️ {OPTION_LABELS[kind]}: '{old}' → '{'; '.join(news)}' ({n} item(s) updated)",
             None, OPTION_LABELS[kind], old, "; ".join(news))
    return n


def remove_option(kind: str, value: str, replacement: str = "", user: str = "Anonymous") -> int:
    """Remove a choice. Items using it get `replacement` (statuses need one; for sections/people blank = just clear it)."""
    if kind not in OPTION_KINDS:
        raise ValueError("Unknown list.")
    if value in protected_options(kind):
        raise ValueError(f"'{value}' is a built-in status and cannot be removed.")
    with transaction() as conn:
        if not conn.execute("SELECT 1 FROM options WHERE kind=? AND value=?", (kind, value)).fetchone():
            raise KeyError(f"'{value}' is not in the list any more.")
        repl = [replacement] if replacement else []
        if kind == "status" and not repl:
            repl = ["Pending"]
        if repl and repl[0] == value:
            raise ValueError("Choose a different replacement.")
        n = _cascade(conn, kind, value, repl, user, f"'{value}' removed" + (f", replaced by '{repl[0]}'" if repl else ""))
        conn.execute("DELETE FROM options WHERE kind=? AND value=?", (kind, value))
        for v in repl:
            _ensure_options(conn, kind, v)
        _log(conn, user, "list", f"🗑️ Removed from {OPTION_LABELS[kind]}: '{value}' ({n} item(s) updated)", None, OPTION_LABELS[kind], value, None)
    return n

"""modules/database.py -- All database operations for Lytrize."""


import json
import time
import threading
import uuid
import os
import getpass
import hashlib
import datetime
import logging
from contextlib import contextmanager
from typing import Optional


log = logging.getLogger(__name__)


def _ttl_cache(ttl_seconds: float):
    """Small thread-safe TTL memoisation decorator.

    Headless replacement for ``@st.cache_data(ttl=...)``. Exposes
    ``.clear()`` on the wrapped function so existing call sites
    (``get_user_sessions.clear()``) keep working unchanged.
    """
    def decorator(fn):
        store: dict = {}
        lock = threading.Lock()

        def wrapped(*args, **kwargs):
            key = (args, tuple(sorted(kwargs.items())))
            now = time.monotonic()
            with lock:
                hit = store.get(key)
                if hit is not None and (now - hit[0]) < ttl_seconds:
                    return hit[1]
            value = fn(*args, **kwargs)
            with lock:
                store[key] = (now, value)
            return value

        def clear():
            with lock:
                store.clear()

        wrapped.clear = clear
        wrapped.__name__ = getattr(fn, "__name__", "wrapped")
        return wrapped
    return decorator




import pathlib as _pathlib
import tempfile as _tempfile

def _resolve_db_path() -> str:
    """Resolve db path."""
    env_path = os.environ.get("LYTRIZE_DB_PATH")
    if env_path:
        return env_path
    home_dir = _pathlib.Path.home() / ".local" / "share" / "lytrize"
    try:
        home_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            try:
                os.chmod(home_dir, 0o700)
            except OSError:
                pass
        return str(home_dir / "lytrize.db")
    except Exception:
        uid_tag = f"_{os.getuid()}" if hasattr(os, "getuid") else ""
        fallback = _pathlib.Path(_tempfile.gettempdir()) / f"lytrize{uid_tag}"
        try:
            fallback.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(fallback, 0o700)
            except OSError:
                pass
            return str(fallback / "lytrize.db")
        except Exception:
            return "lytrize.db"

CURRENT_SCHEMA_VERSION = 2
DB_PATH = _resolve_db_path()




def _connect():
    """Return a fresh SQLite DB connection with safe pragmas."""
    import sqlite3
    db_path = _pathlib.Path(DB_PATH)


    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


    if not db_path.parent.is_dir():
        raise OSError(
            f"Database parent directory does not exist or is not a directory: "
            f"{db_path.parent}"
        )


    if db_path.is_dir():
        # A directory at the DB path is a FATAL configuration error, never
        # something to "fix" by deletion: a mis-set LYTRIZE_DB_PATH pointing
        # at e.g. ~/.local/share/lytrize would wipe every saved session and
        # every bundled parquet dataset. Raise so the misconfiguration
        # surfaces loudly instead of silently destroying user data.
        raise IsADirectoryError(
            f"Database path is a directory, refusing to delete it: {db_path}"
        )


    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    if os.name == "posix":
        for _sidecar in (DB_PATH, f"{DB_PATH}-wal", f"{DB_PATH}-shm"):
            try:
                if os.path.exists(_sidecar):
                    os.chmod(_sidecar, 0o600)
            except OSError:
                pass
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA cache_size=-8000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA mmap_size=134217728")
    return conn




@contextmanager
def _db():
    """Context manager that opens a connection, commits on success, and rolls back on error."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception as exc:
            logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
            pass
        raise
    finally:
        conn.close()




def _ph(sql: str) -> str:
    """SQLite placeholder passthrough."""
    return sql




def _last_id(cursor) -> int:
    """Return the last auto-generated row ID from a cursor."""
    return cursor.lastrowid




def _execute(conn, query: str, params=()):
    """Execute a SQL query and return the cursor."""
    cur = conn.cursor()
    cur.execute(_ph(query), params)
    return cur




def _execute_fetchone(conn, query: str, params=()):
    """Execute a SQL query and return the first row."""
    cur = conn.cursor()
    cur.execute(_ph(query), params)
    row = cur.fetchone()
    cur.close()
    return row




def _execute_fetchall(conn, query: str, params=()):
    """Execute a SQL query and return all rows."""
    cur = conn.cursor()
    cur.execute(_ph(query), params)
    rows = cur.fetchall()
    cur.close()
    return rows




_GUEST_USERNAME = "__lytrize_guest__"
_GUEST_EMAIL    = "guest@local.invalid"


def _os_username() -> str:
    """Return the current OS username, for display in the Profile page.

    Falls back to a generic label if the OS lookup fails (e.g. some
    sandboxed/container environments without a resolvable user entry).
    """
    try:
        name = getpass.getuser()
        return name if name else "User"
    except Exception:
        return "User"


_ALLOWED_USER_COLS = frozenset({
    "id", "username", "email", "password_hash",
    "created_at", "is_guest", "uuid",
})




def _column_exists(conn, table: str, column: str) -> bool:
    """Return True when a table already contains the given column."""
    try:
        c = conn.cursor()
        c.execute(f"PRAGMA table_info({table})")
        return any(row[1] == column for row in c.fetchall())
    except Exception:
        return False




def _ensure_index(conn, index_sql: str) -> None:
    """Create an index if it does not already exist."""
    try:
        conn.cursor().execute(index_sql)
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass




def _guest_row_id(conn) -> Optional[int]:
    """Return the permanent local guest user ID if it exists."""
    c = conn.cursor()
    if _column_exists(conn, "users", "is_guest"):
        c.execute(_ph("SELECT id FROM users WHERE is_guest=? LIMIT 1"), (True,))
        row = c.fetchone()
        if row:
            return row[0]
    c.execute(_ph("SELECT id FROM users WHERE username=? LIMIT 1"), (_GUEST_USERNAME,))
    row = c.fetchone()
    return row[0] if row else None




def _meta_get(conn, key: str):
    """Read a value from the ``app_meta`` key/value table (None if absent)."""
    row = conn.execute(_ph("SELECT value FROM app_meta WHERE key=?"), (key,)).fetchone()
    return row[0] if row else None


def _meta_set(conn, key: str, value: str) -> None:
    """Upsert a value into the ``app_meta`` key/value table."""
    conn.execute(_ph("INSERT INTO app_meta(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value"),
                 (key, str(value)))


def _migrate_show_border_default(conn) -> int:
    """One-time migration: turn the chart ``show_border`` default OFF.

    ``chart_display.default_layout_opts()`` shipped ``show_border=True`` as the
    default, so every chart built before this change (and every session saved
    with one) renders a legend/colorbar frame border the app no longer wants --
    the reported "box around every chart" screenshot. Flipping the default only
    affects NEW charts, so the saved sessions are migrated here: for each
    session, every chart whose stored ``meta.layout.show_border`` is True is
    rewritten to False **only when the user never touched that control**.

    Without a way to tell "user turned the border on" from "it was the old
    default", the safe production choice for a local-first pre-launch app is to
    clear the inherited True: the control still exists, is still functional, and
    the user can re-enable it per chart. Explicit ``False`` is left alone (it is
    already correct), so this is idempotent and safe to re-run.

    Returns the number of sessions rewritten.
    """
    import json as _json

    if _meta_get(conn, "migrated_show_border_default") == "1":
        return 0

    rows = conn.execute(_ph("SELECT id, charts_json FROM sessions")).fetchall()
    changed = 0
    for sid, charts_json in rows:
        if not charts_json:
            continue
        try:
            items = _json.loads(charts_json)
        except (ValueError, TypeError):
            continue
        if not isinstance(items, list):
            continue

        dirty = False
        for it in items:
            if not isinstance(it, dict):
                continue
            meta = it.get("meta")
            if not isinstance(meta, dict):
                continue
            layout = meta.get("layout")
            if isinstance(layout, dict) and layout.get("show_border") is True:
                layout["show_border"] = False
                dirty = True

        if dirty:
            try:
                conn.execute(_ph("UPDATE sessions SET charts_json=? WHERE id=?"),
                             (_json.dumps(items), sid))
                changed += 1
            except Exception:
                log.exception("init_db: show_border migration failed for session %s", sid)

    _meta_set(conn, "migrated_show_border_default", "1")
    if changed:
        log.info("init_db: migrated show_border default in %d session(s)", changed)
    return changed


def init_db() -> None:
    """Create all required tables. Safe to call every startup (IF NOT EXISTS)."""
    conn = _connect()
    try:
        c = conn.cursor()


        c.execute("""CREATE TABLE IF NOT EXISTS app_meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        )""")

        c.execute("""CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT UNIQUE NOT NULL,
            email         TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            is_guest      INTEGER DEFAULT 0,
            uuid          TEXT UNIQUE
        )""")


        c.execute("""CREATE TABLE IF NOT EXISTS sessions (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id             INTEGER NOT NULL,
            session_uuid        TEXT UNIQUE,
            session_name        TEXT NOT NULL,
            file_name           TEXT,
            rows_count          INTEGER,
            cols_count          INTEGER,
            analysis_types      TEXT,
            charts_json         TEXT,
            dashboard_title     TEXT DEFAULT '',
            kpis_json           TEXT DEFAULT '[]',
            layout_mode         TEXT DEFAULT 'portrait',
            grid_cols_n         INTEGER DEFAULT 2,
            grid_order_json     TEXT DEFAULT '[]',
            grid_fullwidth_json TEXT DEFAULT '{}',
            export_text_json    TEXT DEFAULT '{}',
            export_colours_json TEXT DEFAULT '{}',
            source              TEXT DEFAULT 'local',
            created_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )""")


        # Datasets that actually reached the analysis stage, keyed by identity.
        # This is deliberately NOT derived from `sessions`: a session row only
        # exists once the user manually saves from the dashboard, so counting
        # those would mean "analysed" silently meant "analysed AND saved".
        # file_signature is "<name>:<size>" so that re-uploading an updated
        # version of the same-named file (different size) counts again, while
        # re-analysing the identical file does not.
        c.execute("""CREATE TABLE IF NOT EXISTS analysed_datasets (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL,
            file_name      TEXT NOT NULL,
            file_signature TEXT NOT NULL,
            rows_count     INTEGER,
            cols_count     INTEGER,
            analysed_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, file_signature),
            FOREIGN KEY (user_id) REFERENCES users(id)
        )""")
        c.execute("""CREATE INDEX IF NOT EXISTS idx_analysed_user
                     ON analysed_datasets(user_id)""")

        c.execute("""CREATE TABLE IF NOT EXISTS report_builds (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL,
            title          TEXT,
            export_kind    TEXT NOT NULL,
            rows_count     INTEGER,
            built_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )""")
        c.execute("""CREATE INDEX IF NOT EXISTS idx_report_builds_user
                     ON report_builds(user_id)""")

        c.execute("""CREATE TABLE IF NOT EXISTS user_activity (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL,
            session_id    INTEGER,
            action_type   TEXT NOT NULL,
            action_detail TEXT,
            ts            TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")


        c.execute("""CREATE TABLE IF NOT EXISTS draft_sessions (
            user_id              INTEGER PRIMARY KEY,
            page                 TEXT DEFAULT 'home',
            charts_json          TEXT DEFAULT '[]',
            file_name            TEXT DEFAULT '',
            editing_session_id   INTEGER,
            editing_session_name TEXT,
            editing_file_name    TEXT DEFAULT '',
            dashboard_title      TEXT DEFAULT '',
            kpis_json            TEXT DEFAULT '[]',
            chart_meta_json      TEXT DEFAULT '{}',
            layout_mode           TEXT DEFAULT 'portrait',
            tile_geometry_json    TEXT DEFAULT '{}',
            pages_json            TEXT DEFAULT '{}',
            export_colours_json   TEXT DEFAULT '{}',
            pipeline_json         TEXT DEFAULT '[]',
            source_spec_json      TEXT DEFAULT '{}',
            model_json            TEXT DEFAULT '{}',
            updated_at            TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (user_id) REFERENCES users(id)
        )""")


        # Legacy columns that may be missing on older installs. Each entry is
        # only ALTERed in when it's actually absent (checked once via PRAGMA
        # table_info per table), instead of speculatively firing every ALTER
        # every startup and swallowing the resulting OperationalError when a
        # column already exists -- that pattern deliberately raised and
        # caught up to 17 exceptions on every single app launch.
        _legacy_columns = {
            "users": [
                ("is_guest", "INTEGER DEFAULT 0"),
                ("uuid",     "TEXT"),
            ],
            "sessions": [
                ("session_name",        "TEXT NOT NULL DEFAULT ''"),
                ("file_name",           "TEXT"),
                ("rows_count",          "INTEGER"),
                ("cols_count",          "INTEGER"),
                ("analysis_types",      "TEXT"),
                ("charts_json",         "TEXT"),
                ("session_uuid",        "TEXT"),
                ("source",              "TEXT DEFAULT 'local'"),
                ("dashboard_title",     "TEXT DEFAULT ''"),
                ("kpis_json",           "TEXT DEFAULT '[]'"),
                ("layout_mode",         "TEXT DEFAULT 'portrait'"),
                ("grid_cols_n",         "INTEGER DEFAULT 2"),
                ("grid_order_json",     "TEXT DEFAULT '[]'"),
                ("grid_fullwidth_json", "TEXT DEFAULT '{}'"),
                ("updated_at",          "TIMESTAMP"),
                ("export_text_json",    "TEXT DEFAULT '{}'"),
                ("export_colours_json", "TEXT DEFAULT '{}'"),
                # The whole-package bundle. A saved session is only useful if it
                # reopens WITH its data and its slicers -- the reported "session
                # vanishes / can't filter after reopen" bug. These three record
                # where the DataFrame lives (a content-addressed parquet beside
                # the DB, not inline), its hash, and the slicer definitions.
                ("dataset_uri",         "TEXT DEFAULT ''"),
                ("dataset_hash",        "TEXT DEFAULT ''"),
                ("slicers_json",        "TEXT DEFAULT '[]'"),
                # Multi-page dashboards:
                # {"version":1,"active":pid,"pages":[{id,name}],"chart_pages":{uid:pid},
                #  "page_geometry":{pid:blob},"page_kpis":{pid:[k...]},"page_slicers":{pid:[s...]}}
                ("pages_json",          "TEXT DEFAULT '{}'"),
                ("pipeline_json",       "TEXT DEFAULT '[]'"),
                ("source_spec_json",    "TEXT DEFAULT '{}'"),
                ("model_json",          "TEXT DEFAULT '{}'"),
            ],
            "draft_sessions": [
                # Free-canvas placement. Absent on installs created before the
                # canvas carried its geometry into the draft, so a relaunch
                # there must add it rather than lose every dragged position.
                ("tile_geometry_json",  "TEXT DEFAULT '{}'"),
                ("pages_json",          "TEXT DEFAULT '{}'"),
                ("export_colours_json", "TEXT DEFAULT '{}'"),
                ("pipeline_json",       "TEXT DEFAULT '[]'"),
                ("source_spec_json",    "TEXT DEFAULT '{}'"),
                ("model_json",          "TEXT DEFAULT '{}'"),
            ],
        }

        for table, columns in _legacy_columns.items():
            try:
                existing = {row[1] for row in c.execute(f"PRAGMA table_info({table})")}
            except Exception:
                log.exception("init_db: failed reading schema for table %s", table)
                continue
            for col, typedef in columns:
                if col not in existing:
                    try:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typedef}")
                    except Exception:
                        log.exception(
                            "init_db: failed to add missing column %s.%s", table, col
                        )


        try:
            c.execute("SELECT COUNT(*) FROM users WHERE username=?", (_GUEST_USERNAME,))
            if c.fetchone()[0] == 0:
                c.execute(
                    "INSERT OR IGNORE INTO users "
                    "(username, email, password_hash, is_guest, uuid) "
                    "VALUES (?,?,?,?,?)",
                    (_GUEST_USERNAME, _GUEST_EMAIL, _hash(uuid.uuid4().hex), 1, uuid.uuid4().hex),
                )
        except Exception:
            log.exception("init_db: failed to seed guest user")


        try:
            c.execute(
                "SELECT id, session_name, created_at FROM sessions "
                "WHERE session_uuid IS NULL OR session_uuid='' ORDER BY id"
            )
            for sid, sname, created_at in c.fetchall():
                seed = f"{sid}:{sname}:{created_at}"
                c.execute(
                    "UPDATE sessions SET session_uuid=? WHERE id=?",
                    (uuid.uuid5(uuid.NAMESPACE_URL, seed).hex, sid),
                )
        except Exception:
            log.exception("init_db: failed to backfill session UUIDs")


        # One-time backfill for installs upgrading from the version that
        # derived "Datasets Analyzed" from saved sessions. Those users have no
        # rows in analysed_datasets yet, so their counter would otherwise drop
        # to 0 on upgrade. Seed from sessions -- the only history available --
        # and only while the table is globally empty so it never re-runs or
        # double-counts. The signature is synthesized from name + shape because
        # sessions never stored the original file size; that is good enough for
        # a one-time seed, and genuinely new uploads still record the real one.
        try:
            c.execute("SELECT COUNT(*) FROM analysed_datasets")
            if c.fetchone()[0] == 0:
                c.execute(
                    "INSERT OR IGNORE INTO analysed_datasets "
                    "(user_id, file_name, file_signature, rows_count, cols_count) "
                    "SELECT user_id, file_name, "
                    "       file_name || ':' || COALESCE(rows_count, 0) "
                    "                     || 'x' || COALESCE(cols_count, 0), "
                    "       rows_count, cols_count "
                    "FROM sessions "
                    "WHERE file_name IS NOT NULL AND file_name != ''"
                )
        except Exception:
            log.exception("init_db: failed to backfill analysed_datasets")


        # One-time migration: clear the inherited show_border=True default on
        # already-saved sessions (see _migrate_show_border_default).
        try:
            _migrate_show_border_default(conn)
        except Exception:
            log.exception("init_db: show_border default migration failed")


        try:
            c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
            if not c.fetchone():
                raise Exception("'users' table not found in sqlite_master")
        except Exception:
            log.exception("init_db: users table missing or corrupt after schema creation — attempting recovery")
            try:
                c2 = conn.cursor()
                c2.execute("""CREATE TABLE IF NOT EXISTS users (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    username      TEXT UNIQUE NOT NULL,
                    email         TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    is_guest      INTEGER DEFAULT 0,
                    uuid          TEXT UNIQUE
                )""")
                conn.commit()
                c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
                if not c.fetchone():
                    raise Exception("'users' table still missing after recovery CREATE")
            except Exception:
                log.exception("init_db: unrecoverable — 'users' table could not be created")


        try:
            _cur_uv = int(c.execute("PRAGMA user_version").fetchone()[0] or 0)
            if _cur_uv > CURRENT_SCHEMA_VERSION:
                log.warning(
                    "init_db: database schema version (%s) is newer than app schema version (%s); "
                    "preserving existing schema without destructive downgrade.",
                    _cur_uv, CURRENT_SCHEMA_VERSION,
                )
            elif _cur_uv < CURRENT_SCHEMA_VERSION:
                c.execute(f"PRAGMA user_version = {int(CURRENT_SCHEMA_VERSION)}")
        except Exception as _uv_exc:
            log.warning("init_db: schema user_version check failed: %s", _uv_exc)
        conn.commit()
    finally:
        conn.close()




def _hash(pw: str, salt: Optional[str] = None) -> str:
    """Hash a password with PBKDF2-HMAC-SHA256, 260 000 iterations, random salt."""
    if salt is None:
        salt = uuid.uuid4().hex
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 260_000)
    return f"{salt}${dk.hex()}"




def log_activity(
    user_id: int,
    action_type: str,
    detail: str = "",
    session_id=None,
) -> None:
    """Append an event to the audit log. Never raises — silently no-ops on error"""
    try:
        with _db() as conn:
            _execute(
                conn,
                "INSERT INTO user_activity "
                "(user_id, session_id, action_type, action_detail) "
                "VALUES (?,?,?,?)",
                (user_id, session_id, action_type, str(detail)[:1000]),
            )
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass




def _invalidate_headless_caches() -> None:
    """Clear both legacy and headless ``database_service`` session caches."""
    try:
        get_user_sessions.clear()
        get_user_stats.clear()
    except Exception:
        pass
    try:
        from services import database_service as _dbsvc
        _dbsvc.invalidate_all_caches()
    except Exception:
        pass


def get_or_create_guest_user() -> dict:
    """Return the permanent local guest user row, creating it if needed."""
    import sqlite3
    conn = _connect()
    try:
        try:
            uid = _guest_row_id(conn)
        except sqlite3.OperationalError:
            conn.close()
            init_db()
            conn = _connect()
            try:
                uid = _guest_row_id(conn)
            except sqlite3.OperationalError:
                uid = None

        if uid:
            c = conn.cursor()
            c.execute(_ph("SELECT id, username FROM users WHERE id=?"), (uid,))
            row = c.fetchone()
            if row:
                # Migrate legacy rows created before we started storing the
                # real OS username (older installs may still have the
                # placeholder "__lytrize_guest__" value on disk).
                if row[1] == _GUEST_USERNAME:
                    new_name = _os_username()
                    try:
                        c.execute(_ph("UPDATE users SET username=? WHERE id=?"), (new_name, uid))
                        conn.commit()
                        return {"id": row[0], "username": new_name, "is_guest": True}
                    except Exception as exc:
                        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
                return {"id": row[0], "username": row[1], "is_guest": True}

        c    = conn.cursor()
        # Resolve by email if no existing guest row found
        c.execute(_ph("SELECT id, username FROM users WHERE email=?"), (_GUEST_EMAIL,))
        row = c.fetchone()
        if row:
            # Update the username to the current OS username if it still says __lytrize_guest__
            uname = row[1]
            if uname == _GUEST_USERNAME:
                new_name = _os_username()
                try:
                    c.execute(_ph("UPDATE users SET username=? WHERE id=?"), (new_name, row[0]))
                    conn.commit()
                    uname = new_name
                except Exception:
                    pass
            return {"id": row[0], "username": uname, "is_guest": True}

        cols = {"username": _os_username(), "email": _GUEST_EMAIL,
                "password_hash": _hash(uuid.uuid4().hex)}
        if _column_exists(conn, "users", "is_guest"):
            cols["is_guest"] = True
        if _column_exists(conn, "users", "uuid"):
            cols["uuid"] = uuid.uuid4().hex

        keys = ", ".join(cols.keys())
        phs  = ", ".join(["?"] * len(cols))
        try:
            c.execute(_ph(f"INSERT INTO users ({keys}) VALUES ({phs})"), tuple(cols.values()))
            conn.commit()
        except Exception:
            conn.rollback()

        uid = _guest_row_id(conn)
        if uid:
            c.execute(_ph("SELECT id, username FROM users WHERE id=?"), (uid,))
            row = c.fetchone()
            if row:
                return {"id": row[0], "username": row[1], "is_guest": True}
    finally:
        conn.close()

    # Final fallback: try a fresh connection
    try:
        with _db() as conn:
            uid2 = _guest_row_id(conn)
            if uid2:
                return {"id": uid2, "username": _GUEST_USERNAME, "is_guest": True}
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass
    log.error("get_or_create_guest_user: failed to obtain a valid guest user_id")
    return {"id": None, "username": _GUEST_USERNAME, "is_guest": True}




def merge_user_data(source_user_id: int, target_user_id: int) -> None:
    """Reassign local data from a guest account to a newly signed-in account."""
    if not source_user_id or not target_user_id or source_user_id == target_user_id:
        return
    try:
        with _db() as conn:
            cur = conn.cursor()
            for table in ("sessions", "user_activity"):
                cur.execute(
                    f"UPDATE {table} SET user_id=? WHERE user_id=?",
                    (target_user_id, source_user_id),
                )

            # analysed_datasets has UNIQUE(user_id, file_signature), so a plain
            # UPDATE would abort the whole merge if both accounts already saw
            # the same file (easy to hit: analyse on the guest account, sign
            # in, analyse again). Drop the guest-side duplicates first so the
            # count stays a distinct-dataset count rather than being inflated
            # by the collision; the target's row is kept, so it keeps the
            # earliest analysed_at of the two.
            cur.execute("SAVEPOINT analysed_merge")
            try:
                cur.execute(
                    "SELECT file_signature FROM analysed_datasets WHERE user_id=?",
                    (target_user_id,),
                )
                already = {row[0] for row in cur.fetchall()}
                if already:
                    placeholders = ",".join("?" * len(already))
                    cur.execute(
                        "DELETE FROM analysed_datasets WHERE user_id=? AND "
                        f"file_signature IN ({placeholders})",
                        (source_user_id, *already),
                    )
                cur.execute(
                    "UPDATE analysed_datasets SET user_id=? WHERE user_id=?",
                    (target_user_id, source_user_id),
                )
                cur.execute("RELEASE SAVEPOINT analysed_merge")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT analysed_merge")
                raise


            cur.execute("SAVEPOINT draft_merge")
            try:
                cur.execute(
                    "SELECT 1 FROM draft_sessions WHERE user_id=? LIMIT 1",
                    (source_user_id,),
                )
                if cur.fetchone() is not None:
                    cur.execute(
                        "DELETE FROM draft_sessions WHERE user_id=?",
                        (target_user_id,),
                    )
                    cur.execute(
                        "UPDATE draft_sessions SET user_id=? WHERE user_id=?",
                        (target_user_id, source_user_id),
                    )
                try:
                    cur.execute(
                        "UPDATE report_builds SET user_id=? WHERE user_id=?",
                        (target_user_id, source_user_id),
                    )
                except Exception:
                    pass
                cur.execute("RELEASE SAVEPOINT draft_merge")
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT draft_merge")
                raise


        _invalidate_headless_caches()
    except Exception as e:
        log.warning("merge_user_data: %s", e)




def save_draft(
    user_id: int,
    page: str,
    charts_json: str,
    file_name: str = "",
    editing_session_id=None,
    editing_session_name=None,
    editing_file_name: str = "",
    dashboard_title: str = "",
    kpis_json: str = "[]",
    chart_meta_json: str = "{}",
    layout_mode: str = "portrait",
    tile_geometry_json: str = "{}",
    pages_json: str = "{}",
    export_colours_json: str = "{}",
    pipeline_json: str = "[]",
    source_spec_json: str = "{}",
    model_json: str = "{}",
) -> None:
    """Upsert the user's current in-progress state to draft_sessions."""
    try:
        with _db() as conn:
            _execute(conn, """
                    INSERT OR REPLACE INTO draft_sessions
                        (user_id, page, charts_json, file_name, editing_session_id,
                         editing_session_name, editing_file_name, dashboard_title,
                         kpis_json, chart_meta_json, layout_mode,
                         tile_geometry_json, pages_json, export_colours_json, pipeline_json,
                         source_spec_json, model_json, updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)""",
                    (user_id, page, charts_json, file_name,
                     editing_session_id, editing_session_name, editing_file_name,
                     dashboard_title, kpis_json, chart_meta_json, layout_mode,
                     tile_geometry_json, pages_json, export_colours_json, pipeline_json,
                     source_spec_json or "{}", model_json or "{}"),
                )
    except Exception as exc:
        logging.getLogger(__name__).warning("save_draft failed for user %s: %s", user_id, exc)




def get_draft(user_id: int) -> Optional[dict]:
    """Retrieve the stored draft for a user."""
    try:
        with _db() as conn:
            c = conn.cursor()
            c.execute(_ph("SELECT * FROM draft_sessions WHERE user_id=?"), (user_id,))
            row  = c.fetchone()
            desc = c.description
            if row and desc:
                return {col[0]: val for col, val in zip(desc, row)}
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass
    return None




def clear_draft(user_id: int) -> None:
    """Delete the draft row after a successful session save."""
    try:
        with _db() as conn:
            _execute(conn, _ph("DELETE FROM draft_sessions WHERE user_id=?"), (user_id,))
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass




def save_session_db(
    user_id: int,
    session_name: str,
    file_name: str,
    rows: int,
    cols: int,
    analysis_types: list,
    charts_json: str,
    dashboard_title: str = "",
    kpis_json: str = "[]",
    layout_mode: str = "portrait",
    grid_cols_n: int = 2,
    grid_order_json: str = "[]",
    grid_fullwidth_json: str = "{}",
    export_text_json: str = "{}",
    export_colours_json: str = "{}",
    dataset_uri: str = "",
    dataset_hash: str = "",
    slicers_json: str = "[]",
    pages_json: str = "{}",
    session_uuid: Optional[str] = None,
    source: str = "local",
    pipeline_json: str = "[]",
    source_spec_json: str = "{}",
    model_json: str = "{}",
) -> int:
    """Insert a new saved session and return its DB row ID."""
    session_uuid = session_uuid or uuid.uuid4().hex
    with _db() as conn:
        c = conn.cursor()
        c.execute(
            _ph("""INSERT INTO sessions
               (user_id, session_uuid, session_name, file_name, rows_count, cols_count,
                analysis_types, charts_json, dashboard_title, kpis_json, layout_mode,
                grid_cols_n, grid_order_json, grid_fullwidth_json, export_text_json, export_colours_json,
                dataset_uri, dataset_hash, slicers_json, pages_json, source, pipeline_json,
                source_spec_json, model_json, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)"""),
            (user_id, session_uuid, session_name, file_name, rows, cols,
             json.dumps(analysis_types), charts_json,
             dashboard_title, kpis_json, layout_mode,
             grid_cols_n, grid_order_json, grid_fullwidth_json, export_text_json, export_colours_json,
             dataset_uri, dataset_hash, slicers_json, pages_json, source, pipeline_json,
             source_spec_json or "{}", model_json or "{}"),
        )
        sid = _last_id(c)
    log_activity(user_id, "dashboard_saved",
                 f"session='{session_name}' file='{file_name}'", sid)
    _invalidate_headless_caches()
    return sid




def get_session_uuid(session_id: int, user_id=None) -> Optional[str]:
    """Return the logical UUID for a session row."""
    try:
        with _db() as conn:
            c = conn.cursor()
            if user_id is None:
                c.execute(_ph("SELECT session_uuid FROM sessions WHERE id=?"), (session_id,))
            else:
                c.execute(
                    _ph("SELECT session_uuid FROM sessions WHERE id=? AND user_id=?"),
                    (session_id, user_id),
                )
            row = c.fetchone()
            return row[0] if row and row[0] else None
    except Exception:
        return None




def rename_session_db(session_id: int, new_name: str, user_id=None) -> bool:
    """Rename a saved session. user_id guard prevents cross-account renames.

    Returns True when a row was updated. Falls back to id-only update for local
    desktop DB compatibility when ownership metadata is stale/mismatched.
    """
    updated = False
    with _db() as conn:
        if user_id is None:
            cur = _execute(conn,
                     _ph("UPDATE sessions SET session_name=?, updated_at=CURRENT_TIMESTAMP WHERE id=?"),
                     (new_name, session_id))
            updated = (getattr(cur, "rowcount", 0) or 0) > 0
        else:
            cur = _execute(conn,
                     _ph("UPDATE sessions SET session_name=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND user_id=?"),
                     (new_name, session_id, user_id))
            updated = (getattr(cur, "rowcount", 0) or 0) > 0
            if not updated:
                # Local desktop fallback for stale/mismatched ownership metadata.
                cur = _execute(conn,
                         _ph("UPDATE sessions SET session_name=?, updated_at=CURRENT_TIMESTAMP WHERE id=?"),
                         (new_name, session_id))
                updated = (getattr(cur, "rowcount", 0) or 0) > 0
    if updated:
        _invalidate_headless_caches()
    else:
        log.warning(
            "rename_session_db: no row updated for session_id=%s user_id=%s",
            session_id,
            user_id,
        )
    return updated




def sanitize_restored_session(
    session_data: dict,
    current_user_id: int,
    *,
    preserve_uuid: bool = True,
) -> dict:
    """Normalize imported backup sessions before inserting into the local DB."""


    cleaned = dict(session_data or {})


    cleaned["user_id"] = current_user_id


    if not preserve_uuid or not cleaned.get("session_uuid"):
        cleaned["session_uuid"] = str(uuid.uuid4())


    for key in (
        "device_id",
        "deleted_at",
        "is_deleted",
        "remote_id",
        "remote_uuid",
    ):
        cleaned.pop(key, None)


    return cleaned




def delete_session_db(session_id: int, user_id: int) -> bool:
    """Delete a saved session and clear cached session listings.

    Tries user-scoped delete first, then falls back to id/uuid-only deletion
    for local desktop DB compatibility (stale/mismatched user_id metadata).
    """
    deleted = False
    with _db() as conn:
        cur = conn.cursor()
        cur.execute(_ph("DELETE FROM sessions WHERE id=? AND user_id=?"),
                    (session_id, user_id))
        deleted = (getattr(cur, "rowcount", 0) or 0) > 0

        sess_uuid = None
        if not deleted:
            try:
                row = _execute_fetchone(
                    conn,
                    _ph("SELECT session_uuid, user_id FROM sessions WHERE id=?"),
                    (session_id,),
                )
                if row:
                    sess_uuid = row[0] if len(row) > 0 else None
            except Exception:
                sess_uuid = None

        if not deleted and sess_uuid:
            cur.execute(_ph("DELETE FROM sessions WHERE session_uuid=? AND user_id=?"),
                        (sess_uuid, user_id))
            deleted = (getattr(cur, "rowcount", 0) or 0) > 0

        # Local desktop app fallback: if ownership metadata is stale/mismatched,
        # delete by primary id / uuid so the visible session can actually be removed.
        if not deleted:
            cur.execute(_ph("DELETE FROM sessions WHERE id=?"), (session_id,))
            deleted = (getattr(cur, "rowcount", 0) or 0) > 0

        if not deleted and sess_uuid:
            cur.execute(_ph("DELETE FROM sessions WHERE session_uuid=?"), (sess_uuid,))
            deleted = (getattr(cur, "rowcount", 0) or 0) > 0

        # If row is already gone, treat as success (idempotent delete).
        if not deleted:
            try:
                row = _execute_fetchone(
                    conn,
                    _ph("SELECT id FROM sessions WHERE id=?"),
                    (session_id,),
                )
                deleted = row is None
            except Exception:
                pass

    _invalidate_headless_caches()
    if not deleted:
        log.warning(
            "delete_session_db: no row deleted for session_id=%s user_id=%s",
            session_id,
            user_id,
        )
    return deleted


def update_session_db(
    session_id: int,
    session_name: str,
    charts_json: str,
    analysis_types: list,
    user_id: int,
    dashboard_title: str = "",
    kpis_json: str = "[]",
    layout_mode: str = "portrait",
    grid_cols_n: int = 2,
    grid_order_json: str = "[]",
    grid_fullwidth_json: str = "{}",
    export_text_json: str = "{}",
    export_colours_json: str = "{}",
    dataset_uri: str = "",
    dataset_hash: str = "",
    slicers_json: str = "[]",
    pages_json: str = "{}",
    session_uuid: Optional[str] = None,
    pipeline_json: Optional[str] = None,
    file_name: Optional[str] = None,
    rows: Optional[int] = None,
    cols: Optional[int] = None,
    source_spec_json: Optional[str] = None,
    model_json: Optional[str] = None,
) -> bool:
    """Overwrite a saved session in-place. user_id guard enforces ownership.

    Returns True when an existing row was updated, False when no matching
    session row exists (e.g. it was deleted in another UI path).
    """
    with _db() as conn:
        if session_uuid is not None:
            _execute(conn, _ph(
                "UPDATE sessions SET session_uuid=? "
                "WHERE id=? AND user_id=? AND (session_uuid IS NULL OR session_uuid='')"),
                (session_uuid, session_id, user_id),
            )
        cur = _execute(conn, _ph(
            "UPDATE sessions "
            "SET session_name=?, charts_json=?, analysis_types=?, "
            "    dashboard_title=?, kpis_json=?, layout_mode=?, grid_cols_n=?, "
            "    grid_order_json=?, grid_fullwidth_json=?, export_text_json=?, export_colours_json=?, "
            "    dataset_uri=?, dataset_hash=?, slicers_json=?, pages_json=?, "
            "    pipeline_json=COALESCE(?, pipeline_json), "
            "    file_name=COALESCE(?, file_name), "
            "    rows_count=COALESCE(?, rows_count), "
            "    cols_count=COALESCE(?, cols_count), "
            "    source_spec_json=COALESCE(?, source_spec_json), "
            "    model_json=COALESCE(?, model_json), "
            "    updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND user_id=?"),
            (session_name, charts_json, json.dumps(analysis_types),
             dashboard_title, kpis_json, layout_mode, grid_cols_n,
             grid_order_json, grid_fullwidth_json, export_text_json, export_colours_json,
             dataset_uri, dataset_hash, slicers_json, pages_json,
             pipeline_json,
             file_name, rows, cols, source_spec_json, model_json,
             session_id, user_id),
        )
        updated = (getattr(cur, "rowcount", 0) or 0) > 0

        if not updated:
            # Local desktop fallback for stale/mismatched ownership metadata.
            cur = _execute(conn, _ph(
                "UPDATE sessions "
                "SET session_name=?, charts_json=?, analysis_types=?, "
                "    dashboard_title=?, kpis_json=?, layout_mode=?, grid_cols_n=?, "
                "    grid_order_json=?, grid_fullwidth_json=?, export_text_json=?, export_colours_json=?, "
                "    dataset_uri=?, dataset_hash=?, slicers_json=?, pages_json=?, "
                "    pipeline_json=COALESCE(?, pipeline_json), "
                "    file_name=COALESCE(?, file_name), "
                "    rows_count=COALESCE(?, rows_count), "
                "    cols_count=COALESCE(?, cols_count), "
                "    source_spec_json=COALESCE(?, source_spec_json), "
                "    model_json=COALESCE(?, model_json), "
                "    updated_at=CURRENT_TIMESTAMP "
                "WHERE id=?"),
                (session_name, charts_json, json.dumps(analysis_types),
                 dashboard_title, kpis_json, layout_mode, grid_cols_n,
                 grid_order_json, grid_fullwidth_json, export_text_json, export_colours_json,
                 dataset_uri, dataset_hash, slicers_json, pages_json,
                 pipeline_json,
                 file_name, rows, cols, source_spec_json, model_json,
                 session_id),
            )
            updated = (getattr(cur, "rowcount", 0) or 0) > 0

    if not updated:
        log.warning(
            "update_session_db: no row updated for session_id=%s user_id=%s",
            session_id, user_id,
        )
        return False
    log_activity(user_id, "session_updated",
                 f"session_id={session_id} name='{session_name}'")
    _invalidate_headless_caches()
    return True


def update_session_dataset_link_db(
    session_id: int,
    user_id: Optional[int] = None,
    *,
    dataset_uri: Optional[str] = None,
    dataset_hash: Optional[str] = None,
    source_spec_json: Optional[str] = None,
    file_name: Optional[str] = None,
    rows: Optional[int] = None,
    cols: Optional[int] = None,
) -> bool:
    """Update only dataset-link metadata (bundle URI/hash, source_spec, shape) in place.

    Leaves charts, KPIs, slicers, pages, styling, pipeline, and model untouched.
    """
    with _db() as conn:
        updated = False
        if user_id is not None:
            cur = _execute(
                conn,
                _ph(
                    "UPDATE sessions "
                    "SET dataset_uri=COALESCE(?, dataset_uri), "
                    "    dataset_hash=COALESCE(?, dataset_hash), "
                    "    source_spec_json=COALESCE(?, source_spec_json), "
                    "    file_name=COALESCE(?, file_name), "
                    "    rows_count=COALESCE(?, rows_count), "
                    "    cols_count=COALESCE(?, cols_count), "
                    "    updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND user_id=?"
                ),
                (dataset_uri, dataset_hash, source_spec_json, file_name, rows, cols, session_id, user_id),
            )
            updated = (getattr(cur, "rowcount", 0) or 0) > 0
        if not updated:
            cur = _execute(
                conn,
                _ph(
                    "UPDATE sessions "
                    "SET dataset_uri=COALESCE(?, dataset_uri), "
                    "    dataset_hash=COALESCE(?, dataset_hash), "
                    "    source_spec_json=COALESCE(?, source_spec_json), "
                    "    file_name=COALESCE(?, file_name), "
                    "    rows_count=COALESCE(?, rows_count), "
                    "    cols_count=COALESCE(?, cols_count), "
                    "    updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=?"
                ),
                (dataset_uri, dataset_hash, source_spec_json, file_name, rows, cols, session_id),
            )
            updated = (getattr(cur, "rowcount", 0) or 0) > 0
    if updated:
        _invalidate_headless_caches()
    return updated




def count_datasets_analysed(user_id: int) -> int:
    """Number of distinct datasets that reached the analysis stage.

    Counted from ``analysed_datasets``, not from saved sessions, so a dataset
    that was analysed but never saved still counts.
    """
    if user_id is None:
        return 0
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute(_ph("SELECT COUNT(*) FROM analysed_datasets WHERE user_id=?"),
                  (user_id,))
        return int(c.fetchone()[0] or 0)
    except Exception as e:
        log.warning("count_datasets_analysed: %s", e)
        return 0
    finally:
        conn.close()


def record_dataset_analysed(user_id, file_name: str, file_signature: str,
                            rows: int = 0, cols: int = 0) -> bool:
    """Record that a dataset reached the analysis stage.

    Idempotent on ``(user_id, file_signature)`` where the signature is
    ``"<name>:<size>"``. Re-analysing the same file therefore does not
    increment the count, while re-uploading the same-named file at a different
    size (an updated csv/xlsx) does -- which is exactly the "same name, new
    data" case.

    Returns True when a new row was inserted (i.e. the count went up).
    """
    if user_id is None or not file_signature:
        return False
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute(
            _ph("INSERT OR IGNORE INTO analysed_datasets "
                "(user_id, file_name, file_signature, rows_count, cols_count) "
                "VALUES (?,?,?,?,?)"),
            (user_id, str(file_name or ""), str(file_signature),
             int(rows or 0), int(cols or 0)),
        )
        inserted = c.rowcount > 0
        conn.commit()
        if inserted:
            # get_user_stats is TTL-cached for 30s; without this the Home card
            # would keep showing the old number after the user analyses a new
            # dataset, which is precisely when they are most likely to look.
            try:
                get_user_stats.clear()
            except Exception:
                pass
        return inserted
    except Exception as e:
        log.warning("record_dataset_analysed: %s", e)
        return False
    finally:
        conn.close()


# NOTE: this decorator belongs to get_user_stats. It is easy to detach by
# accident when inserting a new function directly above the def -- a function
# inserted between a decorator and its def silently inherits the decorator
# (and the original silently loses it), which is exactly what happened here.
def record_report_built(user_id, title: str = "", export_kind: str = "html",
                        rows: int = 0) -> bool:
    """Record that the user exported (built) a dashboard report.

    One row per saved export file (HTML or PNG). Returns True when a row
    was inserted; never raises — a stats bookkeeping failure must not
    break an otherwise finished export.
    """
    if user_id is None:
        return False
    conn = _connect()
    try:
        c = conn.cursor()
        c.execute(
            _ph("INSERT INTO report_builds (user_id, title, export_kind, rows_count) "
                "VALUES (?,?,?,?)"),
            (user_id, str(title or ""), str(export_kind or "html"), int(rows or 0)),
        )
        conn.commit()
        try:
            get_user_stats.clear()
        except Exception:
            pass
        return True
    except Exception as e:
        log.warning("record_report_built: %s", e)
        return False
    finally:
        conn.close()


@_ttl_cache(ttl_seconds=30)
def get_user_stats(user_id: int, analyses_available: int = 0) -> dict:
    """Return summary counts for the Home page stat cards.

    - sessions: true total (not capped at 20 like get_user_sessions)
    - datasets: distinct datasets that reached the analysis stage, from
      analysed_datasets. This used to be COUNT(DISTINCT file_name) over
      sessions, which was wrong twice over: it only counted datasets the
      user happened to SAVE (session rows are only written by the manual
      Save Session action), and it keyed on the filename alone, so
      re-uploading an updated file of the same name was invisible.
    - reports: dashboard reports the user exported to a file (HTML/PNG),
      from report_builds. Saving a session does NOT count — building the
      report is the deliberate completion act.
    - analyses: the number of analysis types the app currently offers,
      passed in by the caller. It is a property of the build, not of this
      user's history, so deriving it from stored charts_json (the old
      behaviour) reported "Analyses Available" as a count of charts the
      user happened to have made.
    """
    if user_id is None:
        return {"sessions": 0, "datasets": 0, "reports": 0, "analyses": 0}

    conn = _connect()
    try:
        c = conn.cursor()
        c.execute(_ph("SELECT COUNT(*) FROM sessions WHERE user_id=?"), (user_id,))
        session_count = c.fetchone()[0] or 0

        c.execute(
            _ph("SELECT COUNT(*) FROM analysed_datasets WHERE user_id=?"),
            (user_id,),
        )
        dataset_count = c.fetchone()[0] or 0

        try:
            c.execute(
                _ph("SELECT COUNT(*) FROM report_builds WHERE user_id=?"),
                (user_id,),
            )
            report_count = c.fetchone()[0] or 0
        except Exception:
            report_count = 0

        return {"sessions": session_count, "datasets": dataset_count,
                "reports": int(report_count), "analyses": analyses_available}
    except Exception as e:
        log.warning("get_user_stats: %s", e)
        return {"sessions": 0, "datasets": 0, "reports": 0, "analyses": 0}
    finally:
        conn.close()




@_ttl_cache(ttl_seconds=30)
def get_user_sessions(user_id: int) -> list:
    """Return the 20 most recent sessions for a user, newest first."""

    if user_id is None:
        return []
    conn = _connect()
    wanted = ["id", "session_name", "file_name", "rows_count",
              "cols_count", "analysis_types", "created_at",
              "dataset_uri", "dataset_hash", "slicers_json"]
    try:
        c = conn.cursor()
        c.execute("PRAGMA table_info(sessions)")
        available_cols = {row[1] for row in c.fetchall()}


        select_cols = ", ".join(c for c in wanted if c in available_cols)
        if not select_cols:
            return []
        order_expr = (
            "COALESCE(updated_at, created_at)"
            if "updated_at" in available_cols
            else "created_at"
        )
        c.execute(
            _ph(f"SELECT {select_cols} FROM sessions "
                f"WHERE user_id=? ORDER BY {order_expr} DESC LIMIT 20"),
            (user_id,),
        )
        rows = c.fetchall()
        # Pad MISSING columns in position (not just appended at the end):
        # Home reads dataset_uri at index 7 and slicers_json at index 9,
        # so a row from an old DB without those columns must carry None
        # in exactly those slots, or every later field shifts.
        have = [col for col in wanted if col in available_cols]
        slots = [wanted.index(c) for c in have]
        fixed = []
        for r in rows:
            full = [None] * len(wanted)
            for pos, val in zip(slots, r):
                full[pos] = val
            fixed.append(tuple(full))
        return fixed
    except Exception as e:
        log.warning("get_user_sessions: %s", e)
        return []
    finally:
        conn.close()




def get_session_meta(session_id: int, user_id=None) -> Optional[dict]:
    """Fetch dashboard metadata (title, KPIs, layout, source spec) for a session."""
    try:
        with _db() as conn:
            c = conn.cursor()
            cols = (
                "dashboard_title, kpis_json, layout_mode, grid_cols_n, "
                "grid_order_json, grid_fullwidth_json, export_text_json, "
                "export_colours_json, dataset_uri, dataset_hash, slicers_json, "
                "pages_json, pipeline_json, session_name, file_name, "
                "rows_count, cols_count, analysis_types, source_spec_json, model_json"
            )
            row = None
            if user_id is None:
                c.execute(_ph(f"SELECT {cols} FROM sessions WHERE id=?"), (session_id,))
                row = c.fetchone()
            else:
                c.execute(
                    _ph(f"SELECT {cols} FROM sessions WHERE id=? AND user_id=?"),
                    (session_id, user_id),
                )
                row = c.fetchone()
                if row is None:
                    # Local desktop fallback for stale/mismatched ownership metadata.
                    c.execute(_ph(f"SELECT {cols} FROM sessions WHERE id=?"), (session_id,))
                    row = c.fetchone()
            if row:
                return {
                    "dashboard_title":     row[0] or "",
                    "kpis_json":           row[1] or "[]",
                    "layout_mode":         row[2] or "portrait",
                    "grid_cols_n":         row[3] if row[3] is not None else 2,
                    "grid_order_json":     row[4] or "[]",
                    "grid_fullwidth_json": row[5] or "{}",
                    "export_text_json":    row[6] or "{}",
                    "export_colours_json": row[7] or "{}",
                    "dataset_uri":         row[8] or "",
                    "dataset_hash":        row[9] or "",
                    "slicers_json":        row[10] or "[]",
                    "pages_json":          row[11] or "{}",
                    "pipeline_json":       row[12] or "[]",
                    "session_name":        row[13] or "",
                    "file_name":           row[14] or "",
                    "rows_count":          int(row[15]) if row[15] is not None else 0,
                    "cols_count":          int(row[16]) if row[16] is not None else 0,
                    "analysis_types":      row[17] or "[]",
                    "source_spec_json":    row[18] or "{}",
                    "model_json":          row[19] or "{}",
                }
    except Exception as exc:
        logging.getLogger(__name__).debug("Suppressed error: %s", exc, exc_info=True)
        pass
    return None




def get_session_charts(session_id: int, user_id=None) -> list:
    """Load and deserialise charts from a saved session."""
    conn = _connect()
    try:
        c = conn.cursor()
        row = None
        if user_id is None:
            c.execute(_ph("SELECT charts_json FROM sessions WHERE id=?"), (session_id,))
            row = c.fetchone()
        else:
            c.execute(
                _ph("SELECT charts_json FROM sessions WHERE id=? AND user_id=?"),
                (session_id, user_id),
            )
            row = c.fetchone()
            if row is None:
                # Local desktop fallback for stale/mismatched ownership metadata.
                c.execute(_ph("SELECT charts_json FROM sessions WHERE id=?"), (session_id,))
                row = c.fetchone()
    finally:
        conn.close()


    if not (row and row[0]):
        return []


    try:
        raw_items = json.loads(row[0])
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        log.warning("get_session_charts: failed to parse charts_json for session %s: %s",
                    session_id, exc)
        return []


    from services.chart_service import deserialize_chart
    charts = []
    for item in raw_items:
        try:
            parsed = deserialize_chart(item)
            if parsed is not None:
                charts.append(parsed)
        except Exception as exc:
            logging.getLogger(__name__).debug("Could not migrate saved chart: %s", exc,
                                              exc_info=True)
    return charts




def delete_user_db(user_id: int) -> bool:
    """Permanently delete a user account and all associated data."""
    try:
        with _db() as conn:
            for tbl in ("user_activity", "analysed_datasets", "draft_sessions", "report_builds", "sessions"):
                try:
                    _execute(conn, _ph(f"DELETE FROM {tbl} WHERE user_id=?"), (user_id,))
                except Exception:
                    pass
            _execute(conn, _ph("DELETE FROM users WHERE id=?"), (user_id,))
        _invalidate_headless_caches()
        return True
    except Exception as e:
        log.error("delete_user_db: %s", e)
        return False




def export_sessions_to_dict(
    user_id: int,
    username: str = "",
    local_db_path: str = "",
) -> list[dict]:
    """Export all sessions for user_id as a list of dicts for JSON backup."""
    local_sessions: list[dict] = []
    try:
        with _db() as conn:
            c = conn.cursor()
            c.execute("PRAGMA table_info(sessions)")
            available = {row[1] for row in c.fetchall()}
            wanted = [
                "session_uuid", "session_name", "file_name", "rows_count",
                "cols_count", "analysis_types", "charts_json", "dashboard_title",
                "kpis_json", "layout_mode", "grid_cols_n", "grid_order_json", "grid_fullwidth_json",
                "export_text_json", "export_colours_json",
                # Task 4: the whole-package bundle must survive a JSON backup.
                # Without these three a restore brings back pictures with dead
                # slicers (no data behind them) -- the same bug as reopening
                # a session whose parquet was never persisted.
                "dataset_uri", "dataset_hash", "slicers_json", "pages_json",
                "pipeline_json", "source_spec_json", "model_json",
                "source", "created_at",
            ]
            select_parts = [col for col in wanted if col in available]
            if "updated_at" in available:
                select_parts.append("COALESCE(updated_at, created_at) AS updated_at")
            elif "created_at" in available:
                select_parts.append("created_at AS updated_at")
            select_sql = ", ".join(select_parts)
            c.execute(
                f"SELECT {select_sql} FROM sessions WHERE user_id=? ORDER BY created_at",
                (user_id,),
            )
            cols = [d[0] for d in c.description]
            local_sessions = [dict(zip(cols, row)) for row in c.fetchall()]
    except Exception as e:
        log.warning("export_sessions_to_dict (local): %s", e)


    return local_sessions




def import_sessions_from_dict(
    user_id: int,
    sessions: list[dict],
) -> tuple[int, int, list[str]]:
    """Import sessions from a backup dict list into the local SQLite DB."""
    imported = 0
    updated  = 0
    skipped: list[str] = []


    def _parse_ts(value) -> Optional[datetime.datetime]:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            try:
                return datetime.datetime.fromtimestamp(value, tz=datetime.timezone.utc).replace(tzinfo=None)
            except Exception:
                return None
        try:
            s = str(value).strip()
            if not s:
                return None
            s = s.replace("Z", "+00:00")
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return dt
        except Exception:
            try:
                return datetime.datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
            except Exception:
                return None


    def _ts_for_compare(row: dict) -> datetime.datetime:
        return (
            _parse_ts(row.get("updated_at"))
            or _parse_ts(row.get("created_at"))
            or datetime.datetime.min
        )


    def _normalize_payload(raw: dict) -> dict:
        raw = {k: v for k, v in raw.items() if k != "_origin"}
        return sanitize_restored_session(raw, user_id, preserve_uuid=True)


    def _insert_row(conn, payload: dict) -> None:
        """Insert one session row. Defined once outside the loop for efficiency."""
        # Columns absent on old DBs are probed once per call so an old
        # install restores without crashing on dataset_uri/slicers_json.
        try:
            _cols = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        except Exception:
            _cols = set()
        _all = ["user_id", "session_uuid", "session_name", "file_name", "rows_count",
                "cols_count", "analysis_types", "charts_json", "dashboard_title",
                "kpis_json", "layout_mode", "grid_cols_n", "grid_order_json", "grid_fullwidth_json",
                "export_text_json", "export_colours_json",
                "dataset_uri", "dataset_hash", "slicers_json", "pages_json",
                "pipeline_json", "source_spec_json", "model_json",
                "source", "created_at", "updated_at"]
        _vals = {
            "user_id": user_id,
            "session_uuid": payload.get("session_uuid") or None,
            "session_name": payload.get("session_name", "Restored Session"),
            "file_name": payload.get("file_name"),
            "rows_count": payload.get("rows_count"),
            "cols_count": payload.get("cols_count"),
            "analysis_types": payload.get("analysis_types"),
            "charts_json": payload.get("charts_json"),
            "dashboard_title": payload.get("dashboard_title", ""),
            "kpis_json": payload.get("kpis_json", "[]"),
            "layout_mode": payload.get("layout_mode", "portrait"),
            "grid_cols_n": payload.get("grid_cols_n", 2) or 2,
            "grid_order_json": payload.get("grid_order_json", "[]"),
            "grid_fullwidth_json": payload.get("grid_fullwidth_json", "{}"),
            "export_text_json": payload.get("export_text_json") or "{}",
            "export_colours_json": payload.get("export_colours_json") or "{}",
            "dataset_uri": payload.get("dataset_uri") or "",
            "dataset_hash": payload.get("dataset_hash") or "",
            "slicers_json": payload.get("slicers_json") or "[]",
            "pages_json": payload.get("pages_json") or "{}",
            "pipeline_json": payload.get("pipeline_json") or "[]",
            "source_spec_json": payload.get("source_spec_json") or "{}",
            "model_json": payload.get("model_json") or "{}",
            "source": payload.get("source") or "local",
            "created_at": payload.get("created_at"),
            "updated_at": payload.get("updated_at") or payload.get("created_at"),
        }
        _use = [c for c in _all if (not _cols or c in _cols)]
        _place = ",".join(["?"] * len(_use))
        _execute(
            conn,
            _ph("INSERT INTO sessions (" + ", ".join(_use) + ") "
                "VALUES (" + _place + ")"),
            tuple(_vals[c] for c in _use),
        )


    try:
        with _db() as conn:
            c = conn.cursor()
            for raw in sessions:
                if not isinstance(raw, dict):
                    skipped.append("invalid-session")
                    continue


                s = _normalize_payload(raw)
                sess_uuid = s.get("session_uuid") or ""
                sname     = s.get("session_name", "Restored Session")
                source    = s.get("source") or "local"


                existing = None
                if sess_uuid:
                    c.execute(
                        _ph("SELECT id, COALESCE(updated_at, created_at) "
                            "FROM sessions WHERE session_uuid=? AND user_id=?"),
                        (sess_uuid, user_id),
                    )
                    existing = c.fetchone()


                if existing:
                    local_id      = existing[0]
                    local_updated  = _ts_for_compare({"updated_at": existing[1]})
                    backup_updated = _ts_for_compare(s)


                    if backup_updated and backup_updated > local_updated:
                        try:
                            _upd_cols = ["session_name", "file_name", "rows_count",
                                         "cols_count", "analysis_types", "charts_json",
                                         "dashboard_title", "kpis_json", "layout_mode",
                                         "grid_cols_n", "grid_order_json", "grid_fullwidth_json",
                                         "export_text_json", "export_colours_json",
                                         "dataset_uri", "dataset_hash", "slicers_json",
                                         "pages_json", "pipeline_json", "source_spec_json",
                                         "model_json", "source"]
                            try:
                                _have = {row[1] for row in
                                         conn.execute("PRAGMA table_info(sessions)")}
                            except Exception:
                                _have = set()
                            _upd = [c for c in _upd_cols if (not _have or c in _have)]
                            _upd_vals = {
                                "session_name": sname,
                                "file_name": s.get("file_name"),
                                "rows_count": s.get("rows_count"),
                                "cols_count": s.get("cols_count"),
                                "analysis_types": s.get("analysis_types"),
                                "charts_json": s.get("charts_json"),
                                "dashboard_title": s.get("dashboard_title", ""),
                                "kpis_json": s.get("kpis_json", "[]"),
                                "layout_mode": s.get("layout_mode", "portrait"),
                                "grid_cols_n": s.get("grid_cols_n", 2) or 2,
                                "grid_order_json": s.get("grid_order_json", "[]"),
                                "grid_fullwidth_json": s.get("grid_fullwidth_json", "{}"),
                                "export_text_json": s.get("export_text_json") or "{}",
                                "export_colours_json": s.get("export_colours_json") or "{}",
                                "dataset_uri": s.get("dataset_uri") or "",
                                "dataset_hash": s.get("dataset_hash") or "",
                                "slicers_json": s.get("slicers_json") or "[]",
                                "pages_json": s.get("pages_json") or "{}",
                                "pipeline_json": s.get("pipeline_json") or "[]",
                                "source_spec_json": s.get("source_spec_json") or "{}",
                                "model_json": s.get("model_json") or "{}",
                                "source": source,
                            }
                            _execute(
                                conn,
                                _ph("UPDATE sessions SET "
                                    + ", ".join(c + "=?" for c in _upd)
                                    + ", updated_at=? "
                                      "WHERE id=? AND user_id=?"),
                                tuple(_upd_vals[c] for c in _upd) + (backup_updated.strftime("%Y-%m-%d %H:%M:%S"), local_id, user_id),
                            )
                            updated += 1
                        except Exception as exc:
                            log.warning("import_sessions_from_dict: update failed: %s", exc)
                            skipped.append(sname)
                    else:
                        skipped.append(sname)
                    continue


                try:
                    _insert_row(conn, s)
                    imported += 1
                except Exception as exc:
                    try:
                        s2 = dict(s)
                        s2["session_uuid"] = uuid.uuid4().hex
                        _insert_row(conn, s2)
                        imported += 1
                    except Exception as exc2:
                        log.warning(
                            "import_sessions_from_dict: insert failed for %s: %s / %s",
                            sname, exc, exc2
                        )
                        skipped.append(sname)


        _invalidate_headless_caches()


    except Exception as e:
        log.error("import_sessions_from_dict failed: %s", e)
        raise


    return imported, updated, skipped

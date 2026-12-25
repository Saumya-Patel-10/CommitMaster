"""
CommitMaster — Database layer.
Manages database operations with dual-mode support:
  1. Central Cloud Backend Server (REST API via server_url for multi-device sync)
  2. Local SQLite fallback (commitmaster.db)
"""
import sqlite3
import hashlib
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, List, Any, Tuple, Iterator
try:
    import requests
except ImportError:
    requests = None

from commitmaster import paths
from commitmaster.logger import get

log = get("database")

# Database file path (always persistent, never in temporary _MEIPASS).
# DB_PATH follows the active product unless a caller assigns another file.
APP_DIR = paths.get_data_dir()
DB_PATH = paths.get_db_path()
_synced_db_path = DB_PATH

_local = threading.local()
_active_token_cache: Optional[str] = None


def set_active_session_token(token: str) -> None:
    """Set the active session token in memory for backend requests."""
    global _active_token_cache
    _active_token_cache = token
    if hasattr(_local, "session_token"):
        _local.session_token = token


def get_active_session_token() -> str:
    """Return the active session token from memory, file, or accounts cache."""
    global _active_token_cache
    if _active_token_cache:
        return _active_token_cache
    if hasattr(_local, "session_token") and _local.session_token:
        return _local.session_token

    # Check .session_token
    tok_file = paths.get_token_path()
    if os.path.exists(tok_file):
        try:
            import json
            with open(tok_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                tok = data.get("token", "")
                if tok:
                    _active_token_cache = tok
                    return tok
        except Exception:
            pass

    # Check .commitmaster_accounts.json
    accs_file = paths.get_accounts_path()
    if os.path.exists(accs_file):
        try:
            import json
            with open(accs_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                active_id = data.get("active_user_id")
                for a in data.get("accounts", []):
                    if a.get("id") == active_id and a.get("token"):
                        _active_token_cache = a["token"]
                        return a["token"]
        except Exception:
            pass

    # Deliberately no fallback to "the newest row in the sessions table": that row can
    # belong to any account on this PC (including an administrator), so guessing it
    # would send another person's credentials with this person's requests.
    return ""


def _get_api_headers(token: Optional[str] = None) -> Dict[str, str]:
    """Build request headers with Bearer token authentication."""
    tok = token or get_active_session_token()
    headers = {"Content-Type": "application/json"}
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
        headers["X-Session-Token"] = tok
    return headers


def get_server_url() -> str:
    """Return configured CommitMaster Cloud Backend Server URL or empty string."""
    if requests is None:
        return ""
    env_url = os.getenv("COMMITMASTER_SERVER_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    try:
        from commitmaster.config import load_config
        cfg = load_config()
        url = (cfg.get("server_url") or "").strip()
        if url:
            return url.rstrip("/")
    except Exception:
        pass
    return ""


def set_server_url(url: str) -> None:
    """Save the server URL into config.json and reload."""
    clean_url = (url or "").strip().rstrip("/")
    try:
        from commitmaster.config import load_config, save_config, get_manager
        cfg = load_config()
        cfg["server_url"] = clean_url
        save_config(cfg)
        try:
            get_manager().reload()
        except Exception:
            pass
    except Exception:
        pass


def test_server_connection(url: Optional[str] = None) -> Tuple[bool, str]:
    """Test connectivity to the backend server."""
    if requests is None:
        return False, "HTTP client module 'requests' is not available."
    target_url = (url if url is not None else get_server_url()).strip().rstrip("/")
    if not target_url:
        return False, "No server URL provided (Local Mode)"
    try:
        resp = requests.get(f"{target_url}/api/health", timeout=6)
        if resp.status_code == 200:
            data = resp.json()
            ver = data.get("version", "3.0")
            count = data.get("users_count", 0)
            return True, f"Connected to {data.get('service', 'CommitMaster Server')} (v{ver}, {count} users)"
        return False, f"Server responded with status {resp.status_code}"
    except requests.exceptions.Timeout:
        return False, "Connection timed out (server took too long to respond)"
    except requests.exceptions.ConnectionError:
        return False, f"Cannot connect to {target_url}. Check if the server is running."
    except Exception as exc:
        return False, f"Connection error: {exc}"


def _cache_user_locally(user: Dict, password: Optional[str] = None) -> None:
    """Cache user in local SQLite database for offline resiliency and cross-device account sync."""
    try:
        conn = get_conn()
        pw_hash = _hash_password(password) if password else user.get("password_hash", "")
        
        # Check if user has remote avatar data (Base64) to restore onto this device
        remote_avatar = user.get("avatar_image", "")
        local_avatar_path = ""
        if remote_avatar:
            if os.path.exists(remote_avatar):
                local_avatar_path = remote_avatar
            else:
                try:
                    from commitmaster import avatar_utils
                    restored = avatar_utils.restore_remote_avatar(user["id"], remote_avatar)
                    if restored:
                        local_avatar_path = restored
                except Exception:
                    pass

        conn.execute("DELETE FROM users WHERE id != ? AND LOWER(username) = LOWER(?)", (user["id"], user["username"].strip()))
        conn.execute("""
            INSERT INTO users (id, username, email, full_name, password_hash, role, avatar_color, avatar_image, bio, is_active)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                username = excluded.username,
                email = excluded.email,
                full_name = excluded.full_name,
                password_hash = CASE WHEN excluded.password_hash != 'remote_auth' AND excluded.password_hash != '' THEN excluded.password_hash ELSE users.password_hash END,
                role = excluded.role,
                avatar_color = excluded.avatar_color,
                avatar_image = CASE WHEN excluded.avatar_image != '' THEN excluded.avatar_image ELSE users.avatar_image END,
                bio = excluded.bio,
                is_active = excluded.is_active
        """, (
            user["id"], user["username"].strip(), user["email"].strip().lower(),
            user.get("full_name", "").strip(), pw_hash or "remote_auth",
            user.get("role", "user"), user.get("avatar_color", "#3fb950"),
            local_avatar_path, user.get("bio", ""),
            user.get("is_active", 1)
        ))
        conn.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (user["id"],))
        conn.commit()
    except Exception as exc:
        log.debug("User cache write error: %s", exc)


def get_conn() -> sqlite3.Connection:
    """Get a thread-local database connection for this product's data directory.

    The connection follows paths.get_db_path() when the product directory
    changes. Assigning DB_PATH to another file keeps that file until it is
    assigned back; the unit tests use that for an isolated database.
    """
    global DB_PATH, _synced_db_path
    if DB_PATH != _synced_db_path:
        db_path = DB_PATH
    else:
        db_path = paths.get_db_path()
        DB_PATH = db_path
        _synced_db_path = db_path
    if getattr(_local, "conn", None) is not None and getattr(_local, "db_path", None) != db_path:
        close_conn()
    if getattr(_local, "conn", None) is None:
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        _local.conn = sqlite3.connect(db_path, check_same_thread=False)
        _local.db_path = db_path
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def close_conn() -> None:
    """Close and clear the thread-local database connection."""
    if hasattr(_local, "conn") and _local.conn is not None:
        try:
            _local.conn.close()
        except Exception:
            pass
        _local.conn = None


def fetch_rows_iter(query: str, params: tuple = ()) -> Iterator[sqlite3.Row]:
    """
    Execute a parameterized SQL query and yield rows row-by-row.
    Avoids loading full query result sets into memory (Requirement 6).
    """
    conn = get_conn()
    cur = conn.execute(query, params)
    for row in cur:
        yield row


def _m3_no_local_admin(cur) -> None:
    """Older builds could mark a local account as administrator. It becomes a standard account
    with the same password and data, and has to sign in again."""
    cur.execute("DELETE FROM sessions WHERE user_id IN (SELECT id FROM users WHERE role = 'admin')")
    cur.execute("UPDATE users SET role = 'user' WHERE role = 'admin'")
    cur.execute("DELETE FROM system_settings WHERE key = 'admin_username'")


def init_db() -> None:
    """Initialize all database tables."""
    conn = get_conn()
    cur = conn.cursor()

    # ── Users table ────────────────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            username    TEXT    NOT NULL UNIQUE,
            email       TEXT    NOT NULL,
            full_name   TEXT    NOT NULL DEFAULT '',
            password_hash TEXT  NOT NULL,
            role        TEXT    NOT NULL DEFAULT 'user',
            avatar_color TEXT   NOT NULL DEFAULT '#3fb950',
            avatar_image TEXT   DEFAULT '',
            is_active   INTEGER NOT NULL DEFAULT 1,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
            last_login  TEXT,
            bio         TEXT    DEFAULT '',
            is_verified INTEGER NOT NULL DEFAULT 0,
            google_id   TEXT    DEFAULT '',
            deleted_at  TEXT    DEFAULT NULL,
            deletion_scheduled_until TEXT DEFAULT NULL
        )
    """)

    # ── User preferences table ─────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id             INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            watched_apps        TEXT    DEFAULT '["Code.exe","Cursor.exe","Antigravity.exe"]',
            projects_dirs       TEXT    DEFAULT '[]',
            auto_commit         INTEGER DEFAULT 0,
            skip_sensitive      INTEGER DEFAULT 1,
            session_end_grace   INTEGER DEFAULT 120,
            ai_base_url         TEXT    DEFAULT 'http://localhost:1234/v1',
            ai_model            TEXT    DEFAULT '',
            theme               TEXT    DEFAULT 'dark',
            notifications       INTEGER DEFAULT 1,
            reminder_interval_enabled    INTEGER DEFAULT 0,
            reminder_interval_hours      INTEGER DEFAULT 0,
            reminder_interval_minutes    INTEGER DEFAULT 0,
            reminder_app_monitor_enabled INTEGER DEFAULT 1,
            reminder_only_if_dirty       INTEGER DEFAULT 1
        )
    """)

    # ── Commit activity log ────────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS commit_activity (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            repo_path   TEXT    NOT NULL,
            repo_name   TEXT    NOT NULL,
            commit_hash TEXT    DEFAULT '',
            commit_msg  TEXT    NOT NULL,
            files_count INTEGER DEFAULT 0,
            status      TEXT    NOT NULL DEFAULT 'committed',
            committed_at TEXT   NOT NULL DEFAULT (datetime('now'))
        )
    """)

    # ── App usage log (daily) ──────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_usage (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            date        TEXT    NOT NULL,
            sessions    INTEGER NOT NULL DEFAULT 1,
            commits_made INTEGER NOT NULL DEFAULT 0,
            repos_scanned INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, date)
        )
    """)

    # ── Session tokens ─────────────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token       TEXT    PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
            expires_at  TEXT    NOT NULL
        )
    """)

    # ── System settings (admin-controlled global defaults) ─────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key         TEXT    PRIMARY KEY,
            value       TEXT    NOT NULL,
            updated_at  TEXT    NOT NULL DEFAULT (datetime('now')),
            updated_by  INTEGER REFERENCES users(id)
        )
    """)

    # ── Linked GitHub accounts ────────────────────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS github_accounts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            account_name    TEXT    NOT NULL,
            github_username TEXT    NOT NULL,
            github_token    TEXT    NOT NULL,
            author_name     TEXT    DEFAULT '',
            author_email    TEXT    DEFAULT '',
            avatar_url      TEXT    DEFAULT '',
            is_default      INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT    NOT NULL DEFAULT (datetime('now'))
        )
    """)

    # ── Repository to GitHub account bindings ──────────────────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS repo_github_accounts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            repo_path   TEXT    NOT NULL,
            account_id  INTEGER NOT NULL REFERENCES github_accounts(id) ON DELETE CASCADE,
            UNIQUE(user_id, repo_path)
        )
    """)

    # ── Watched repositories (GitHub repositories selected to keep an eye on) ─
    cur.execute("""
        CREATE TABLE IF NOT EXISTS watched_repositories (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            github_account_id INTEGER REFERENCES github_accounts(id) ON DELETE SET NULL,
            repo_name         TEXT    NOT NULL,
            repo_full_name    TEXT    NOT NULL,
            clone_url         TEXT    DEFAULT '',
            ssh_url           TEXT    DEFAULT '',
            default_branch    TEXT    DEFAULT 'main',
            local_path        TEXT    DEFAULT '',
            is_private        INTEGER NOT NULL DEFAULT 0,
            description       TEXT    DEFAULT '',
            is_active_watch   INTEGER NOT NULL DEFAULT 1,
            last_scanned      TEXT,
            created_at        TEXT    NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user_id, repo_full_name)
        )
    """)

    # ── Application events (scans, failures, pushes, AI usage) for analytics ──
    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
            kind        TEXT    NOT NULL,
            repo_name   TEXT    NOT NULL DEFAULT '',
            files       INTEGER NOT NULL DEFAULT 0,
            errors      INTEGER NOT NULL DEFAULT 0,
            security    INTEGER NOT NULL DEFAULT 0,
            warnings    INTEGER NOT NULL DEFAULT 0,
            detail      TEXT    NOT NULL DEFAULT '',
            created_at  TEXT    NOT NULL DEFAULT (datetime('now'))
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_events_kind_time ON app_events(kind, created_at)")

    # ── Verification OTPs (for Google and account verification) ────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS verification_otps (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            email       TEXT    NOT NULL,
            otp_code    TEXT    NOT NULL,
            purpose     TEXT    NOT NULL DEFAULT 'verify_account',
            created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
            expires_at  TEXT    NOT NULL,
            is_used     INTEGER NOT NULL DEFAULT 0
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_verification_otps_email ON verification_otps(email, purpose, is_used)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_verification_otps_email_only ON verification_otps(email)")

    # ── Foreign Key & Email Indexes (Requirement 5) ──────────────────────────
    cur.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_commit_activity_user_id ON commit_activity(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_commit_activity_repo ON commit_activity(user_id, repo_name)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_usage_user_id ON app_usage(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sessions_user_id ON sessions(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_system_settings_updated_by ON system_settings(updated_by)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_github_accounts_user_id ON github_accounts(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_repo_github_accounts_user_id ON repo_github_accounts(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_repo_github_accounts_account_id ON repo_github_accounts(account_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_watched_repositories_user_id ON watched_repositories(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_watched_repositories_github_account_id ON watched_repositories(github_account_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_events_user_id ON app_events(user_id)")

    # ── Login Rate Limiting Table (Security Checklist Item 11) ───────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS login_rate_limit (
            identifier  TEXT PRIMARY KEY,
            fail_count  INTEGER NOT NULL DEFAULT 1,
            last_failed TEXT NOT NULL,
            locked_until TEXT DEFAULT NULL
        )
    """)

    # ── User Security Questions Table (Password Recovery) ─────────────────────
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_security_questions (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            question_1    TEXT    NOT NULL,
            answer_hash_1 TEXT    NOT NULL,
            question_2    TEXT    NOT NULL,
            answer_hash_2 TEXT    NOT NULL,
            created_at    TEXT    NOT NULL DEFAULT (datetime('now')),
            updated_at    TEXT    NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user_id)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_security_questions_user_id ON user_security_questions(user_id)")

    # ── View alias for analytics_events pointing to app_events ─────────────────
    try:
        cur.execute("""
            CREATE VIEW IF NOT EXISTS analytics_events AS
            SELECT id, user_id, kind, repo_name, detail, created_at FROM app_events
        """)
    except Exception:
        pass

    # ── Migrations for existing user_preferences ──────────────────────────────
    try:
        existing_cols = {row[1] for row in cur.execute("PRAGMA table_info(user_preferences)")}
        migration_ddls = {
            "accent_color": "ALTER TABLE user_preferences ADD COLUMN accent_color TEXT DEFAULT '#3fb950'",
            "font_family": "ALTER TABLE user_preferences ADD COLUMN font_family TEXT DEFAULT 'Segoe UI'",
            "font_scale": "ALTER TABLE user_preferences ADD COLUMN font_scale TEXT DEFAULT 'standard'",
            "ui_density": "ALTER TABLE user_preferences ADD COLUMN ui_density TEXT DEFAULT 'comfortable'",
            "auto_push": "ALTER TABLE user_preferences ADD COLUMN auto_push INTEGER DEFAULT 0",
            "ask_before_push": "ALTER TABLE user_preferences ADD COLUMN ask_before_push INTEGER DEFAULT 1",
            "ai_provider": "ALTER TABLE user_preferences ADD COLUMN ai_provider TEXT DEFAULT 'bionic'",
            "openai_api_key": "ALTER TABLE user_preferences ADD COLUMN openai_api_key TEXT DEFAULT ''",
            "claude_api_key": "ALTER TABLE user_preferences ADD COLUMN claude_api_key TEXT DEFAULT ''",
            "gemini_api_key": "ALTER TABLE user_preferences ADD COLUMN gemini_api_key TEXT DEFAULT ''",
            "openai_model": "ALTER TABLE user_preferences ADD COLUMN openai_model TEXT DEFAULT 'gpt-4o-mini'",
            "claude_model": "ALTER TABLE user_preferences ADD COLUMN claude_model TEXT DEFAULT 'claude-3-5-haiku-20241022'",
            "gemini_model": "ALTER TABLE user_preferences ADD COLUMN gemini_model TEXT DEFAULT 'gemini-1.5-flash'",
            "reminder_interval_enabled": "ALTER TABLE user_preferences ADD COLUMN reminder_interval_enabled INTEGER DEFAULT 0",
            "reminder_interval_hours": "ALTER TABLE user_preferences ADD COLUMN reminder_interval_hours INTEGER DEFAULT 0",
            "reminder_interval_minutes": "ALTER TABLE user_preferences ADD COLUMN reminder_interval_minutes INTEGER DEFAULT 0",
            "reminder_app_monitor_enabled": "ALTER TABLE user_preferences ADD COLUMN reminder_app_monitor_enabled INTEGER DEFAULT 1",
            "reminder_only_if_dirty": "ALTER TABLE user_preferences ADD COLUMN reminder_only_if_dirty INTEGER DEFAULT 1",
            "bg_pattern": "ALTER TABLE user_preferences ADD COLUMN bg_pattern TEXT DEFAULT 'clean_solid'",
            "track_log_files": "ALTER TABLE user_preferences ADD COLUMN track_log_files INTEGER DEFAULT 0",
            "auto_startup": "ALTER TABLE user_preferences ADD COLUMN auto_startup INTEGER DEFAULT 0",
            "minimize_to_tray": "ALTER TABLE user_preferences ADD COLUMN minimize_to_tray INTEGER DEFAULT 1",
        }
        for col_name, ddl in migration_ddls.items():
            if col_name not in existing_cols:
                cur.execute(ddl)
    except Exception:
        pass

    # ── Migrations for existing users table ────────────────────────────────────
    try:
        user_cols = {row[1] for row in cur.execute("PRAGMA table_info(users)")}
        if "is_verified" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN is_verified INTEGER NOT NULL DEFAULT 0")
        if "google_id" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN google_id TEXT DEFAULT ''")
        if "avatar_image" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN avatar_image TEXT DEFAULT ''")
        if "deleted_at" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN deleted_at TEXT DEFAULT NULL")
        if "deletion_scheduled_until" not in user_cols:
            cur.execute("ALTER TABLE users ADD COLUMN deletion_scheduled_until TEXT DEFAULT NULL")

        # Migrate users table if unique constraint exists on email
        sql_row = cur.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
        if sql_row and "email TEXT NOT NULL UNIQUE" in (sql_row[0] or ""):
            cur.execute("PRAGMA foreign_keys=OFF")
            cur.execute("""
                CREATE TABLE users_migrated (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    username    TEXT    NOT NULL UNIQUE,
                    email       TEXT    NOT NULL,
                    full_name   TEXT    NOT NULL DEFAULT '',
                    password_hash TEXT  NOT NULL,
                    role        TEXT    NOT NULL DEFAULT 'user',
                    avatar_color TEXT   NOT NULL DEFAULT '#3fb950',
                    avatar_image TEXT   DEFAULT '',
                    is_active   INTEGER NOT NULL DEFAULT 1,
                    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
                    last_login  TEXT,
                    bio         TEXT    DEFAULT '',
                    is_verified INTEGER NOT NULL DEFAULT 0,
                    google_id   TEXT    DEFAULT '',
                    deleted_at  TEXT    DEFAULT NULL,
                    deletion_scheduled_until TEXT DEFAULT NULL
                )
            """)
            cur.execute("""
                INSERT INTO users_migrated (id, username, email, full_name, password_hash, role, avatar_color, avatar_image, is_active, created_at, last_login, bio, is_verified, google_id)
                SELECT id, username, email, full_name, password_hash, role, avatar_color,
                       COALESCE(avatar_image, ''), is_active, created_at, last_login, bio,
                       COALESCE(is_verified, 0), COALESCE(google_id, '')
                FROM users
            """)
            cur.execute("DROP TABLE users")
            cur.execute("ALTER TABLE users_migrated RENAME TO users")
            cur.execute("PRAGMA foreign_keys=ON")
    except Exception:
        pass

    conn.commit()

    # Automatically purge any accounts whose 30-day recovery grace period has expired
    try:
        clean_expired_deleted_accounts()
    except Exception:
        pass

    # Upgrade any legacy XOR-obfuscated or plaintext secrets to AES-256-GCM
    try:
        migrate_encrypted_secrets(conn)
    except Exception as exc:
        log.warning("Secret re-encryption skipped: %s", type(exc).__name__)

    # One-time visual refresh: the busy dot-matrix texture was the old default for
    # everyone. Move saved defaults to the clean surface; people can pick it again
    # under Customize.
    try:
        done = conn.execute(
            "SELECT value FROM system_settings WHERE key = 'ui_refresh_2026_12'").fetchone()
        if not done:
            conn.execute("UPDATE user_preferences SET bg_pattern = 'clean_solid' "
                         "WHERE bg_pattern IS NULL OR bg_pattern = 'dot_matrix'")
            conn.execute("UPDATE system_settings SET value = 'clean_solid' "
                         "WHERE key = 'default_pattern' AND value = 'dot_matrix'")
            conn.execute("INSERT OR REPLACE INTO system_settings (key, value) VALUES ('ui_refresh_2026_12', '1')")
            conn.commit()
    except Exception as exc:
        log.debug("UI refresh migration skipped: %s", type(exc).__name__)

    # Numbered migrations after the baseline above (see commitmaster/migrations.py).
    from commitmaster import migrations, sync_client
    migrations.migrate(conn, [*sync_client.DESKTOP_MIGRATIONS,
                              migrations.Migration(3, "no administrator in the desktop app", _m3_no_local_admin)])


import re
from typing import Iterator

# ── Row-by-Row Fetching Generator (Requirement 6) ─────────────────────────────

def fetch_rows_iter(query: str, params: tuple = ()) -> Iterator[Dict[str, Any]]:
    """
    Fetch database records row by row using a generator cursor to minimize memory footprint.
    Eliminates allocating large list buffers when querying datasets.
    """
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(query, params)
    while True:
        row = cur.fetchone()
        if row is None:
            break
        yield dict(row)


# ── Input Validation (Security Checklist Item 14) ─────────────────────────────

def validate_username(username: str) -> Tuple[bool, str]:
    """Validate username length and characters against injection attacks."""
    if not username or len(username.strip()) < 3:
        return False, "Username must be at least 3 characters."
    if len(username.strip()) > 64:
        return False, "Username cannot exceed 64 characters."
    if not re.match(r"^[a-zA-Z0-9_@#\.\-]+$", username.strip()):
        return False, "Username contains forbidden characters (use alphanumeric, _, @, #, ., -)."
    return True, ""


def validate_email(email: str) -> Tuple[bool, str]:
    """Validate email address format strictly."""
    if not email or len(email.strip()) < 5:
        return False, "Email address cannot be empty."
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email.strip()):
        return False, "Invalid email address format."
    return True, ""


# ── Password Hashing & Verification (Security Checklist Item 10) ─────────────

def _hash_password(password: str) -> str:
    """Hash a password using bcrypt if installed, or PBKDF2-HMAC-SHA256 (600,000 iterations)."""
    try:
        import bcrypt
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    except ImportError:
        salt = secrets.token_hex(16)
        iterations = 600000
        key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
        return f"pbkdf2:sha256:{iterations}${salt}${key.hex()}"


def _verify_password(password: str, password_hash: str) -> bool:
    """Verify a password against bcrypt, PBKDF2, or legacy salted SHA-256."""
    if not password_hash:
        return False
    # Bcrypt
    if password_hash.startswith("$2b$") or password_hash.startswith("$2a$"):
        try:
            import bcrypt
            return bcrypt.checkpw(password.encode(), password_hash.encode())
        except Exception:
            return False
    # PBKDF2-HMAC-SHA256
    if password_hash.startswith("pbkdf2:sha256:"):
        try:
            parts = password_hash.split("$")
            iter_part = parts[0].split(":")[2]
            salt = parts[1]
            stored_hex = parts[2]
            iterations = int(iter_part)
            computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
            return secrets.compare_digest(computed.hex(), stored_hex)
        except Exception:
            return False
    # Legacy salted SHA-256 fallback
    if password_hash.startswith("sha256$"):
        try:
            parts = password_hash.split("$")
            salt, stored = parts[1], parts[2]
            computed = hashlib.sha256(f"{salt}{password}".encode()).hexdigest()
            return secrets.compare_digest(computed, stored)
        except Exception:
            return False
    return False


# ── Login Rate Limiting (Security Checklist Item 11) ──────────────────────────

def check_login_rate_limit(identifier: str) -> Tuple[bool, str]:
    """Check if identifier (username/email) has exceeded failed login attempts."""
    try:
        conn = get_conn()
        now = datetime.now()
        cur = conn.execute("SELECT fail_count, locked_until FROM login_rate_limit WHERE identifier = ?", (identifier.strip().lower(),))
        row = cur.fetchone()
        if not row:
            return True, ""
        if row["locked_until"]:
            locked_dt = datetime.strptime(row["locked_until"], "%Y-%m-%d %H:%M:%S")
            if now < locked_dt:
                wait_min = max(1, int((locked_dt - now).total_seconds() // 60) + 1)
                return False, f"Too many failed login attempts. Temporarily locked for {wait_min} more minute(s)."
            else:
                conn.execute("DELETE FROM login_rate_limit WHERE identifier = ?", (identifier.strip().lower(),))
                conn.commit()
                return True, ""
        return True, ""
    except Exception:
        return True, ""


def record_failed_login(identifier: str) -> None:
    """Increment failed login attempts and lock after 5 failures for 15 minutes."""
    try:
        conn = get_conn()
        now = datetime.now()
        now_str = now.strftime("%Y-%m-%d %H:%M:%S")
        cur = conn.execute("SELECT fail_count FROM login_rate_limit WHERE identifier = ?", (identifier.strip().lower(),))
        row = cur.fetchone()
        if row:
            fails = row["fail_count"] + 1
            locked_until = (now + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S") if fails >= 5 else None
            conn.execute("UPDATE login_rate_limit SET fail_count = ?, last_failed = ?, locked_until = ? WHERE identifier = ?",
                         (fails, now_str, locked_until, identifier.strip().lower()))
        else:
            conn.execute("INSERT INTO login_rate_limit (identifier, fail_count, last_failed) VALUES (?, 1, ?)",
                         (identifier.strip().lower(), now_str))
        conn.commit()
    except Exception:
        pass


def clear_failed_login(identifier: str) -> None:
    """Reset failed login count upon successful authentication."""
    try:
        conn = get_conn()
        conn.execute("DELETE FROM login_rate_limit WHERE identifier = ?", (identifier.strip().lower(),))
        conn.commit()
    except Exception:
        pass


# ── Response Trimming Helper (Security Checklist Item 17) ─────────────────────

def mask_admin_email(email: str, is_admin_viewer: bool = False) -> str:
    """Mask admin email address for privacy unless requester is an administrator."""
    if is_admin_viewer:
        return email
    if not email or "@" not in email:
        return "[Admin Protected]"
    parts = email.split("@", 1)
    local, domain = parts[0], parts[1]
    if len(local) <= 2:
        masked_local = local[0] + "***"
    else:
        masked_local = local[0] + "***" + local[-1]
    return f"{masked_local}@{domain}"


def _clean_user_dict(user: Optional[Dict]) -> Optional[Dict]:
    """Strip password_hash before returning user objects to callers."""
    if not user:
        return None
    d = dict(user)
    d.pop("password_hash", None)
    if d.get("role") == "admin":              # a server administrator using the standard workspace
        d["email"] = mask_admin_email(d.get("email", ""))
    return d



def mark_user_verified(user_id_or_email: Any, google_id: str = "") -> bool:
    """Mark a user account as email/Google verified."""
    conn = get_conn()
    if google_id:
        if isinstance(user_id_or_email, int):
            conn.execute("UPDATE users SET is_verified = 1, google_id = ? WHERE id = ?", (google_id, user_id_or_email))
        else:
            conn.execute("UPDATE users SET is_verified = 1, google_id = ? WHERE LOWER(email) = LOWER(?)", (google_id, str(user_id_or_email).strip()))
    else:
        if isinstance(user_id_or_email, int):
            conn.execute("UPDATE users SET is_verified = 1 WHERE id = ?", (user_id_or_email,))
        else:
            conn.execute("UPDATE users SET is_verified = 1 WHERE LOWER(email) = LOWER(?)", (str(user_id_or_email).strip(),))
    conn.commit()
    return True


def save_verification_otp(email: str, code: str, purpose: str = "verify_account", expiry_minutes: int = 10) -> bool:
    """Save a 6-digit verification OTP with expiration."""
    conn = get_conn()
    conn.execute("UPDATE verification_otps SET is_used = 1 WHERE LOWER(email) = LOWER(?) AND purpose = ?", (email.strip(), purpose))
    expires_at = (datetime.now() + timedelta(minutes=expiry_minutes)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("""
        INSERT INTO verification_otps (email, otp_code, purpose, expires_at, is_used)
        VALUES (?, ?, ?, ?, 0)
    """, (email.strip().lower(), code.strip(), purpose, expires_at))
    conn.commit()
    return True


def verify_stored_otp(email: str, code: str, purpose: str = "verify_account") -> Tuple[bool, str]:
    """Verify stored OTP code for email."""
    conn = get_conn()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute("""
        SELECT id, otp_code, expires_at, is_used FROM verification_otps
        WHERE LOWER(email) = LOWER(?) AND purpose = ? AND is_used = 0
        ORDER BY id DESC LIMIT 1
    """, (email.strip(), purpose))
    row = cur.fetchone()
    if not row:
        return False, "No active verification code found for this email. Please request a new code."
    if row["expires_at"] < now_str:
        return False, "Verification code has expired. Please request a new code."
    if row["otp_code"] != code.strip():
        return False, "Invalid verification code. Please check and try again."
    conn.execute("UPDATE verification_otps SET is_used = 1 WHERE id = ?", (row["id"],))
    conn.commit()
    mark_user_verified(email)
    return True, "Verification successful!"


def is_user_verified(user_id_or_email: Any) -> bool:
    """Check if a user is verified."""
    conn = get_conn()
    try:
        if isinstance(user_id_or_email, int):
            cur = conn.execute("SELECT is_verified FROM users WHERE id = ?", (user_id_or_email,))
        else:
            cur = conn.execute("SELECT is_verified FROM users WHERE LOWER(email) = LOWER(?)", (str(user_id_or_email).strip(),))
        row = cur.fetchone()
        return bool(row["is_verified"]) if row and "is_verified" in row.keys() else False
    except Exception:
        return False


# ── Security Questions & Account Recovery ─────────────────────────────────────

SECURITY_QUESTIONS: List[str] = [
    "What is your mother's maiden name?",
    "In what city or town was your birthplace?",
    "What was the name of your first elementary school?",
    "What was the make and model of your first car?",
    "What was your childhood nickname?",
    "What was the name of your favorite pet?",
    "What street did you grow up on?",
]


def normalize_security_answer(answer: str) -> str:
    """Normalize a security answer for case-insensitive, whitespace-agnostic comparison."""
    if not answer:
        return ""
    import re
    return re.sub(r"\s+", " ", str(answer).strip().lower())


def save_user_security_questions(user_id: int, q1: str, a1: str, q2: str, a2: str) -> bool:
    """Save or update two security questions and hashed answers for a user."""
    norm_a1 = normalize_security_answer(a1)
    norm_a2 = normalize_security_answer(a2)
    q1 = (q1 or "").strip()
    q2 = (q2 or "").strip()
    if not q1 or not norm_a1 or not q2 or not norm_a2:
        return False
    h1 = _hash_password(norm_a1)
    h2 = _hash_password(norm_a2)

    url = get_server_url()
    if url:
        try:
            requests.post(f"{url}/api/auth/save-security-questions", json={
                "user_id": user_id,
                "question_1": q1,
                "answer_hash_1": h1,
                "question_2": q2,
                "answer_hash_2": h2,
            }, headers=_get_api_headers(), timeout=6)
        except Exception:
            pass

    conn = get_conn()
    conn.execute("""
        INSERT INTO user_security_questions (user_id, question_1, answer_hash_1, question_2, answer_hash_2, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(user_id) DO UPDATE SET
            question_1 = excluded.question_1,
            answer_hash_1 = excluded.answer_hash_1,
            question_2 = excluded.question_2,
            answer_hash_2 = excluded.answer_hash_2,
            updated_at = datetime('now')
    """, (user_id, q1, h1, q2, h2))
    conn.commit()
    return True


def get_user_security_questions(username_or_email: str) -> Optional[Dict[str, Any]]:
    """
    Look up user ID, username, question_1 and question_2 for an account (omits answer hashes).
    Checks cloud server if configured, falling back to local database.
    """
    ident = (username_or_email or "").strip()
    if not ident:
        return None

    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/security-questions", json={
                "username_or_email": ident
            }, timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("found"):
                    return {
                        "user_id": data.get("user_id"),
                        "username": data.get("username"),
                        "question_1": data.get("question_1"),
                        "question_2": data.get("question_2"),
                    }
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("""
        SELECT u.id, u.username, sq.question_1, sq.question_2
        FROM users u
        JOIN user_security_questions sq ON u.id = sq.user_id
        WHERE LOWER(u.username) = LOWER(?) OR LOWER(u.email) = LOWER(?)
        LIMIT 1
    """, (ident, ident))
    row = cur.fetchone()
    if row:
        return {
            "user_id": row["id"],
            "username": row["username"],
            "question_1": row["question_1"],
            "question_2": row["question_2"],
        }
    return None


def verify_user_security_answers(user_id: int, a1: str, a2: str) -> bool:
    """Verify security answers against stored hashes for a user."""
    conn = get_conn()
    cur = conn.execute("""
        SELECT answer_hash_1, answer_hash_2
        FROM user_security_questions
        WHERE user_id = ?
    """, (user_id,))
    row = cur.fetchone()
    if not row:
        return False
    norm_a1 = normalize_security_answer(a1)
    norm_a2 = normalize_security_answer(a2)
    if not _verify_password(norm_a1, row["answer_hash_1"]):
        return False
    if not _verify_password(norm_a2, row["answer_hash_2"]):
        return False
    return True


def update_user_password(user_id: int, new_password: str) -> Tuple[bool, str]:
    """Update a user's password hash in the local database only.

    Callers must already have verified the user (security answers, or a server-side
    /api/auth/reset-password that succeeded). The server is never updated from here:
    a server password change always requires re-authentication via change_password_ex.
    """
    if not new_password or len(new_password) < 6:
        return False, "Password must be at least 6 characters long."

    conn = get_conn()
    pw_hash = _hash_password(new_password)
    cur = conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.commit()
    if cur.rowcount > 0:
        return True, "Password reset successfully! You can now sign in with your new password."
    return False, "User account not found."


def reset_password_with_security_questions(user_id: int, a1: str, a2: str, new_password: str) -> Tuple[bool, str]:
    """Verify security answers and immediately reset user password."""
    if not new_password or len(new_password) < 6:
        return False, "New password must be at least 6 characters long."

    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/reset-password", json={
                "user_id": user_id,
                "answer_1": a1,
                "answer_2": a2,
                "new_password": new_password,
            }, timeout=8)
            if resp.status_code == 200:
                # Also update locally
                update_user_password(user_id, new_password)
                return True, "Password reset successfully! You can now sign in."
            elif resp.status_code in (400, 401, 403):
                err = resp.json().get("error", "Security answers do not match.")
                return False, err
        except Exception:
            pass

    if not verify_user_security_answers(user_id, a1, a2):
        return False, "Security question answers do not match. Please check your answers."

    return update_user_password(user_id, new_password)


# The desktop app has no administrator: every local account is a standard one, and only its
# owner's data is reachable. Administration is a separate program with its own credentials
# (admin_terminal.py); the cloud server keeps its own administrator.


# ── User CRUD ──────────────────────────────────────────────────────────────────

def check_user_exists(username: str, email: str = "") -> Optional[str]:
    """
    Check if a username or email is already taken.
    Returns 'username' if username exists, 'email' if email exists, or None.
    """
    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/check", json={
                "username": username.strip(),
                "email": email.strip().lower()
            }, timeout=6)
            if resp.status_code == 200:
                conflict = resp.json().get("conflict")
                if conflict:
                    return conflict
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("""
        SELECT username, email FROM users
        WHERE LOWER(username) = LOWER(?) OR (LOWER(email) = LOWER(?) AND ? != '')
    """, (username.strip(), email.strip().lower(), email.strip()))
    rows = cur.fetchall()
    for row in rows:
        if row["username"].lower() == username.strip().lower():
            return "username"
        if email.strip() and row["email"] and row["email"].lower() == email.strip().lower():
            return "email"
    return None


def create_user(username: str, email: str, full_name: str, password: str,
                role: str = "user", avatar_color: str = "#3fb950", avatar_image: str = "",
                security_q1: str = "", security_a1: str = "",
                security_q2: str = "", security_a2: str = "") -> Optional[int]:
    """Create a new user. Returns user ID or None on failure."""
    role = "user"                             # sign-up never creates an administrator
    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/register", json={
                "username": username.strip(),
                "email": email.strip().lower(),
                "full_name": full_name.strip(),
                "password": password,
                "role": role,
                "avatar_color": avatar_color,
                "avatar_image": avatar_image,
                "security_q1": security_q1.strip(),
                "security_a1": security_a1.strip(),
                "security_q2": security_q2.strip(),
                "security_a2": security_a2.strip(),
            }, timeout=8)
            if resp.status_code in (200, 201):
                data = resp.json()
                u = data.get("user")
                tok = data.get("token")
                if u:
                    _cache_user_locally(u, password=password)
                    if tok:
                        u["token"] = tok
                        set_active_session_token(tok)
                        _save_local_session(tok, u["id"])
                    if security_q1 and security_a1 and security_q2 and security_a2:
                        save_user_security_questions(u["id"], security_q1, security_a1, security_q2, security_a2)
                    return u["id"]
            elif resp.status_code == 409:
                return None
        except Exception:
            pass

    conn = get_conn()
    try:
        pw_hash = _hash_password(password)
        cur = conn.execute("""
            INSERT INTO users (username, email, full_name, password_hash, role, avatar_color, avatar_image, is_verified)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        """, (username.strip(), email.strip().lower(), full_name.strip(), pw_hash, role, avatar_color, avatar_image))
        uid = cur.lastrowid
        conn.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (uid,))
        conn.commit()
        if security_q1 and security_a1 and security_q2 and security_a2:
            save_user_security_questions(uid, security_q1, security_a1, security_q2, security_a2)
        return uid
    except sqlite3.IntegrityError:
        return None


def authenticate(username_or_email: str, password: str) -> Optional[Dict]:
    """
    Authenticate user by username or email.
    Supports accounts sharing an email by checking candidates against the password.
    If an account was scheduled for deletion within the last 30 days, it is automatically recovered.
    If the 30-day recovery period has elapsed, the account is permanently deleted.
    """
    clean_id = (username_or_email or "").strip().lower()
    allowed, lock_msg = check_login_rate_limit(clean_id)
    if not allowed:
        raise ValueError(lock_msg)

    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/login", json={
                "username_or_email": username_or_email.strip(),
                "password": password,
            }, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                user = data.get("user")
                tok = data.get("token")
                if user:
                    clear_failed_login(clean_id)
                    _cache_user_locally(user, password=password)
                    if tok:
                        user["token"] = tok
                        set_active_session_token(tok)
                        _save_local_session(tok, user["id"])
                    _record_daily_session(user["id"])
                    # Sync preferences, commit history, and avatar across devices
                    try:
                        sync_account_from_server(user["id"])
                    except Exception:
                        pass
                    # Return latest synced user dict from local cache
                    synced_u = get_user(user["id"])
                    return _clean_user_dict(dict(synced_u) if synced_u else user)
            elif resp.status_code == 401:
                record_failed_login(clean_id)
                return None
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("""
        SELECT * FROM users
        WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)
    """, (username_or_email.strip(), username_or_email.strip()))
    candidates = cur.fetchall()
    now_dt = datetime.now()

    for row in candidates:
        if _verify_password(password, row["password_hash"]):
            clear_failed_login(clean_id)
            # Check 30-day deletion recovery
            if row["deleted_at"] is not None:
                until_str = row["deletion_scheduled_until"]
                is_expired = False
                if until_str:
                    try:
                        until_dt = datetime.strptime(until_str, "%Y-%m-%d %H:%M:%S")
                        if now_dt > until_dt:
                            is_expired = True
                    except Exception:
                        pass

                if is_expired:
                    # Grace period expired: permanently delete
                    hard_delete_user(row["id"])
                    return None
                else:
                    # Inside 30 days: restore account!
                    recover_deleted_user(row["id"])
                    user_dict = dict(get_user(row["id"]))
                    user_dict["account_recovered"] = True
                    conn.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (row["id"],))
                    conn.commit()
                    _record_daily_session(row["id"])
                    return _clean_user_dict(user_dict)

            if row["is_active"] != 1:
                continue

            conn.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (row["id"],))
            conn.commit()
            _record_daily_session(row["id"])
            return _clean_user_dict(dict(row))

    record_failed_login(clean_id)
    return None


def _explicit_owner_id() -> Optional[int]:
    """Owner of the in-memory or token-file session. Does not guess the latest row."""
    token = _active_token_cache or ""
    if not token:
        tok_file = paths.get_token_path()
        if os.path.exists(tok_file):
            try:
                import json
                with open(tok_file, "r", encoding="utf-8") as handle:
                    token = json.load(handle).get("token", "") or ""
            except Exception:
                token = ""
    if not token:
        return None
    try:
        row = get_conn().execute(
            "SELECT user_id FROM sessions WHERE token = ? AND expires_at > datetime('now')",
            (token,),
        ).fetchone()
    except Exception:
        return None
    return int(row["user_id"]) if row else None


def _owner_may_read(user_id: int) -> bool:
    owner = _explicit_owner_id()
    if owner is None:
        return True
    return owner == int(user_id)


def get_user(user_id: int) -> Optional[Dict]:
    """Get user by ID. A signed-in user product session cannot read another owner."""
    if not _owner_may_read(user_id):
        return None
    url = get_server_url()
    if url:
        try:
            resp = requests.get(f"{url}/api/users/{user_id}", headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                u = resp.json().get("user")
                if u:
                    return _clean_user_dict(u)
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
    row = cur.fetchone()
    return _clean_user_dict(dict(row)) if row else None


def sync_account_from_server(user_id: int) -> bool:
    """
    Sync complete user account details, avatar, preferences, and commit activity
    from cloud server to local database for seamless cross-device login.
    """
    url = get_server_url()
    if not url:
        return False
    try:
        # 0. Upload anything queued while offline, then pull newer synced changes.
        from commitmaster import sync_client
        result = sync_client.sync_now(get_conn(), user_id, url, get_active_session_token())
        if result["error"]:
            log.info("Incremental sync incomplete: %s", result["error"])
    except Exception as exc:
        log.debug("Incremental sync skipped: %s", type(exc).__name__)
    try:
        # 1. Sync User Profile & Avatar
        resp_u = requests.get(f"{url}/api/users/{user_id}", headers=_get_api_headers(), timeout=8)
        if resp_u.status_code == 200:
            u_data = resp_u.json().get("user")
            if u_data:
                _cache_user_locally(u_data)

        # 2. Sync Avatar specifically if user has uploaded one
        try:
            from commitmaster import avatar_utils
            avatar_utils.sync_avatar_from_server(user_id)
        except Exception:
            pass

        # 3. Sync User Preferences
        resp_p = requests.get(f"{url}/api/users/{user_id}/preferences", headers=_get_api_headers(), timeout=8)
        if resp_p.status_code == 200:
            prefs = resp_p.json().get("preferences")
            if prefs:
                conn = get_conn()
                pref_cols = [
                    "watched_apps", "projects_dirs", "auto_commit", "skip_sensitive",
                    "session_end_grace", "ai_base_url", "ai_model", "theme", "notifications",
                    "accent_color", "font_family", "font_scale", "ui_density", "auto_push",
                    "ask_before_push", "ai_provider", "openai_model", "claude_model", "gemini_model",
                    "reminder_interval_enabled", "reminder_interval_hours", "reminder_interval_minutes",
                    "reminder_app_monitor_enabled", "reminder_only_if_dirty"
                ]
                valid_updates = {k: prefs[k] for k in pref_cols if k in prefs and prefs[k] is not None}
                if valid_updates:
                    set_str = ", ".join(f"{k} = ?" for k in valid_updates.keys())
                    conn.execute(f"UPDATE user_preferences SET {set_str} WHERE user_id = ?",
                                 (*valid_updates.values(), user_id))
                    conn.commit()

        # 4. Sync Commit Activity Log & Usage
        resp_c = requests.get(f"{url}/api/activity/commits?user_id={user_id}&limit=500", headers=_get_api_headers(), timeout=8)
        if resp_c.status_code == 200:
            commits = resp_c.json().get("activity") or resp_c.json().get("commits") or []
            if commits:
                conn = get_conn()
                for c in commits:
                    conn.execute("""
                        INSERT OR IGNORE INTO commit_activity (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status, committed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        c.get("user_id", user_id), c.get("repo_path", ""), c.get("repo_name", ""),
                        c.get("commit_hash", ""), c.get("commit_msg", ""), c.get("files_count", 0),
                        c.get("status", "committed"), c.get("committed_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
                    ))
                    # Also record app usage dates so active days in overview match
                    c_date = (c.get("committed_at") or "")[:10]
                    if c_date and c.get("status") == "committed":
                        conn.execute("""
                            INSERT INTO app_usage (user_id, date, sessions, commits_made)
                            VALUES (?, ?, 1, 1)
                            ON CONFLICT(user_id, date) DO UPDATE SET commits_made = commits_made + 1
                        """, (c.get("user_id", user_id), c_date))
                conn.commit()

        # 5. Sync Watched Repositories
        try:
            resp_w = requests.get(f"{url}/api/users/{user_id}/watched-repos", headers=_get_api_headers(), timeout=8)
            if resp_w.status_code == 200:
                repos = resp_w.json().get("watched_repos", [])
                if repos:
                    conn = get_conn()
                    for r in repos:
                        conn.execute("""
                            INSERT INTO watched_repositories (
                                user_id, repo_name, repo_full_name, clone_url, ssh_url,
                                default_branch, local_path, is_private, description, is_active_watch
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(user_id, repo_full_name) DO UPDATE SET
                                repo_name = excluded.repo_name,
                                clone_url = excluded.clone_url,
                                ssh_url = excluded.ssh_url,
                                default_branch = excluded.default_branch,
                                is_private = excluded.is_private,
                                description = excluded.description,
                                local_path = CASE WHEN excluded.local_path != '' THEN excluded.local_path ELSE watched_repositories.local_path END,
                                is_active_watch = excluded.is_active_watch
                        """, (
                            user_id, r.get("repo_name", ""), r.get("repo_full_name", ""),
                            r.get("clone_url", ""), r.get("ssh_url", ""), r.get("default_branch", "main"),
                            r.get("local_path", ""), 1 if r.get("is_private") else 0,
                            r.get("description", ""), int(r.get("is_active_watch", 1))
                        ))
                    conn.commit()
        except Exception:
            pass

        return True
    except Exception as exc:
        log.debug("sync_account_from_server error: %s", exc)
        return False


def get_user_by_username_or_email(identifier: str) -> Optional[Dict]:
    """Get user by username or email."""
    if not identifier:
        return None
    conn = get_conn()
    cur = conn.execute("""
        SELECT * FROM users
        WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)
    """, (identifier.strip(), identifier.strip()))
    row = cur.fetchone()
    return _clean_user_dict(dict(row)) if row else None


def update_user(user_id: int, **kwargs) -> bool:
    """Update profile fields: full_name, email, bio, avatar_color. Never the role or status."""
    allowed = {"full_name", "email", "bio", "avatar_color"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return False

    conn = get_conn()
    url = get_server_url()
    if url:
        try:
            requests.put(f"{url}/api/users/{user_id}", json=updates, headers=_get_api_headers(), timeout=6)
        except Exception:
            pass

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE users SET {set_clause} WHERE id = ?",
                 (*updates.values(), user_id))
    conn.commit()
    return True


def change_password_ex(user_id: int, new_password: str, current_password: str = "",
                       totp_code: str = "") -> Tuple[bool, str]:
    """Change a user's password. Returns (ok, message); nothing changes locally unless ok.

    Self-service changes must supply the current password (admin accounts also a TOTP code, which
    only the server can check). A server rejection is reported to the caller instead of being
    swallowed (SEC-03).
    """
    url = get_server_url()
    if url:
        response = None
        try:
            payload = {"new_password": new_password}
            if current_password:
                payload["current_password"] = current_password
            if totp_code:
                payload["totp_code"] = totp_code
            response = requests.post(f"{url}/api/users/{user_id}/password",
                                     json=payload, headers=_get_api_headers(), timeout=6)
        except Exception:
            response = None  # server unreachable: fall back to the local rules below
        if response is not None:
            if response.status_code >= 400:
                try:
                    message = (response.json() or {}).get("error") or ""
                except Exception:
                    message = ""
                return False, message or f"The server refused the password change (HTTP {response.status_code})."
            # The server verified it; mirror the change locally without re-checking.
            _apply_local_password(user_id, new_password)
            return True, ""

    if not current_password:
        return False, "Current password is required."
    row = get_conn().execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or not _verify_password(current_password, row["password_hash"]):
        return False, "Current password is incorrect."
    _apply_local_password(user_id, new_password)
    return True, ""


def _apply_local_password(user_id: int, new_password: str) -> None:
    conn = get_conn()
    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (_hash_password(new_password), user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.commit()


def change_username(user_id: int, new_username: str, current_password: str) -> Tuple[bool, str]:
    """Change the sign-in name of an account on this device. Returns (ok, message)."""
    if get_server_url():
        return False, "This account is on a cloud server, which does not allow changing the username."
    name = (new_username or "").strip()
    if len(name) < 3 or len(name) > 64 or any(ch.isspace() or not ch.isprintable() for ch in name):
        return False, "Use 3 to 64 characters without spaces."
    conn = get_conn()
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or not _verify_password(current_password or "", row["password_hash"]):
        return False, "Current password is incorrect."
    if conn.execute("SELECT 1 FROM users WHERE id != ? AND (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?))",
                    (user_id, name, name)).fetchone():
        return False, "Another account already uses that name."
    try:
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (name, user_id))
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        return False, "Another account already uses that name."
    return True, ""


def change_password(user_id: int, new_password: str, current_password: str = "",
                    totp_code: str = "") -> bool:
    """Boolean wrapper around change_password_ex."""
    return change_password_ex(user_id, new_password, current_password, totp_code)[0]


def soft_delete_user(user_id: int, password: str = "") -> Tuple[bool, str]:
    """
    With a cloud server, the server deletes the account first (it needs the password); if it
    refuses or cannot be reached, nothing changes here either.

    Schedule a user account for deletion with a 30-day recovery grace period.
    The user can log back in within 30 days to automatically restore and recover their account.
    """
    conn = get_conn()
    cur = conn.execute("SELECT id, username FROM users WHERE id = ?", (user_id,))
    target = cur.fetchone()
    if not target:
        return False, "User not found."

    url = get_server_url()
    if url:
        try:
            resp = requests.delete(f"{url}/api/account", json={"password": password},
                                   headers=_get_api_headers(), timeout=10)
        except requests.RequestException:
            return False, "The cloud server could not be reached, so nothing was deleted. Try again when you are online."
        if resp.status_code != 200:
            try:
                reason = (resp.json() or {}).get("error") or ""
            except ValueError:
                reason = ""
            return False, reason or f"The server refused to delete the account (HTTP {resp.status_code})."

    now = datetime.now()
    scheduled_until = now + timedelta(days=30)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    until_str = scheduled_until.strftime("%Y-%m-%d %H:%M:%S")

    conn.execute("""
        UPDATE users
        SET is_active = 0,
            deleted_at = ?,
            deletion_scheduled_until = ?
        WHERE id = ?
    """, (now_str, until_str, user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.commit()

    try:
        from commitmaster import account_manager
        account_manager.remove_saved_account(user_id)
    except Exception:
        pass

    return True, "Your account has been scheduled for deletion. You have 30 days to log back in to recover it."


def delete_user(user_id: int) -> bool:
    """Soft-delete a user with a 30-day recovery grace period."""
    ok, _ = soft_delete_user(user_id)
    return ok


def recover_deleted_user(user_id: int) -> bool:
    """Restore a soft-deleted user account upon login within the 30-day grace period."""
    conn = get_conn()
    conn.execute("""
        UPDATE users
        SET is_active = 1,
            deleted_at = NULL,
            deletion_scheduled_until = NULL
        WHERE id = ?
    """, (user_id,))
    conn.commit()
    return True


def clean_expired_deleted_accounts() -> int:
    """Permanently delete accounts whose 30-day recovery grace period has expired."""
    conn = get_conn()
    cur = conn.cursor()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        SELECT id, username FROM users
        WHERE deleted_at IS NOT NULL
          AND deletion_scheduled_until IS NOT NULL
          AND deletion_scheduled_until < ?
    """, (now_str,))
    expired = cur.fetchall()
    count = 0
    for u in expired:
        hard_delete_user(u["id"])
        count += 1
    return count


def hard_delete_user(user_id: int) -> bool:
    """Permanently delete a user and all their data from this computer."""
    conn = get_conn()
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    return True


# ── Preferences ────────────────────────────────────────────────────────────────

def get_preferences(user_id: int) -> Optional[Dict]:
    """Get user preferences."""
    if not _owner_may_read(user_id):
        return None
    url = get_server_url()
    if url:
        try:
            resp = requests.get(f"{url}/api/users/{user_id}/preferences", headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                p = resp.json().get("preferences")
                if p:
                    return p
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if not row:
        return None
    d = dict(row)
    for k in ("openai_api_key", "claude_api_key", "gemini_api_key"):
        if d.get(k):
            d[k] = _decrypt_token(d[k])
    return d


def update_preferences(user_id: int, **kwargs) -> bool:
    """Update user preferences."""
    allowed = {
        "watched_apps", "projects_dirs", "auto_commit", "skip_sensitive",
        "session_end_grace", "ai_base_url", "ai_model", "theme", "notifications",
        "accent_color", "font_family", "font_scale", "ui_density", "auto_push",
        "ask_before_push", "ai_provider", "openai_api_key", "claude_api_key",
        "gemini_api_key", "openai_model", "claude_model", "gemini_model",
        "reminder_interval_enabled", "reminder_interval_hours", "reminder_interval_minutes",
        "reminder_app_monitor_enabled", "reminder_only_if_dirty", "bg_pattern", "track_log_files",
        "auto_startup", "minimize_to_tray"
    }
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return False

    # API keys and local paths stay on this device; the rest syncs through the outbox,
    # so a change made offline is uploaded later instead of being lost.
    url = get_server_url()
    if url:
        from commitmaster import sync_client
        queued = False
        for key, value in updates.items():
            queued |= sync_client.enqueue(get_conn(), user_id, "preference", key, {"value": value})
        if queued:
            sync_client.sync_in_background(user_id)

    # Encrypt AI API keys before saving locally
    local_updates = dict(updates)
    for k in ("openai_api_key", "claude_api_key", "gemini_api_key"):
        if local_updates.get(k):
            val_str = str(local_updates[k]).strip()
            if not ("..." in val_str or val_str == "***"):
                local_updates[k] = _encrypt_token(val_str)
            else:
                del local_updates[k]

    conn = get_conn()
    if local_updates:
        set_clause = ", ".join(f"{k} = ?" for k in local_updates)
        conn.execute(f"UPDATE user_preferences SET {set_clause} WHERE user_id = ?",
                     (*local_updates.values(), user_id))
        conn.commit()
    return True


# ── Activity Logging ───────────────────────────────────────────────────────────

def log_commit(user_id: int, repo_path: str, commit_msg: str,
               files_count: int = 0, commit_hash: str = "",
               status: str = "committed") -> None:
    """Log a commit action."""
    log_commits(user_id, repo_path, [(commit_msg, files_count, commit_hash)], status)


def log_commits(user_id: int, repo_path: str, commits: List[tuple], status: str = "committed") -> None:
    """Log many commits, each (message, files_count, hash), in one transaction."""
    import uuid
    from commitmaster import sync_client
    if not commits:
        return
    repo_name = os.path.basename(repo_path.rstrip("/\\"))
    rows = [(uuid.uuid4().hex, message, count, sha) for message, count, sha in commits]
    conn = get_conn()
    conn.executemany("""
        INSERT INTO commit_activity (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status, sync_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, [(user_id, repo_path, repo_name, sha, message, count, status, sync_id)
          for sync_id, message, count, sha in rows])
    if status == "committed":
        conn.execute("""
            INSERT INTO app_usage (user_id, date, sessions, commits_made) VALUES (?, ?, 0, ?)
            ON CONFLICT(user_id, date) DO UPDATE SET commits_made = commits_made + excluded.commits_made
        """, (user_id, datetime.now().strftime("%Y-%m-%d"), len(rows)))
    # The server gets the repository name only, never the local path.
    queued = False
    if get_server_url():
        for sync_id, message, count, sha in rows:
            queued |= sync_client.enqueue(conn, user_id, "commit", sync_id, {
                "repo_name": repo_name, "commit_hash": sha, "message": message,
                "files_count": count, "status": status}, commit=False)
    conn.commit()
    if queued:
        sync_client.sync_in_background(user_id)
    if status != "committed":
        for _sync_id, message, _count, _sha in rows:
            log_event(user_id, "commit_failed", repo_name=repo_name, detail=message[:200])


# ── Analytics events ──────────────────────────────────────────────────────────

def log_event(user_id: Optional[int], kind: str, repo_name: str = "", files: int = 0,
              errors: int = 0, security: int = 0, warnings: int = 0, detail: str = "") -> None:
    """
    Record an analytics event.  kind is one of:
    'scan' (pre-commit inspection), 'commit_failed', 'push_ok', 'push_failed', 'ai_generate'.
    Never raises - analytics must not break the app.
    """
    try:
        conn = get_conn()
        conn.execute("""
            INSERT INTO app_events (user_id, kind, repo_name, files, errors, security, warnings, detail)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (user_id, kind, repo_name, files, errors, security, warnings, detail[:300]))
        conn.commit()
    except Exception:
        pass


def log_scan(user_id: Optional[int], repo_path: str, files: int, issues_summary: Dict[str, int]) -> None:
    """Record a pre-commit inspection result (vulnerability / error / warning counts)."""
    log_event(user_id, "scan", repo_name=os.path.basename(repo_path.rstrip("/\\")), files=files,
              errors=issues_summary.get("errors", 0), security=issues_summary.get("security", 0),
              warnings=issues_summary.get("warnings", 0))


def _day_range(days: int) -> List[str]:
    today = datetime.now().date()
    return [(today - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]


def get_metrics_timeseries(days: int = 30, user_id: Optional[int] = None) -> Dict[str, Any]:
    """
    Daily time series (zero-filled) for charts.  Returns:
    {"dates": [...], "series": {name: [int, ...]}} with series:
    sessions, active_users, commits, files_committed, pushes, scans,
    vulnerabilities, errors, warnings, commit_failures, push_failures, ai_generations
    """
    url = get_server_url()
    if url:
        try:
            params = {"days": days}
            if user_id:
                params["user_id"] = user_id
            resp = requests.get(f"{url}/api/metrics/timeseries", params=params, headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                if "dates" in data and "series" in data:
                    return data
        except Exception:
            pass

    dates = _day_range(days)
    idx = {d: i for i, d in enumerate(dates)}
    names = ["sessions", "active_users", "commits", "files_committed", "pushes", "scans",
             "vulnerabilities", "errors", "warnings", "commit_failures", "push_failures", "ai_generations"]
    series = {n: [0] * len(dates) for n in names}
    since = dates[0]
    conn = get_conn()

    if user_id:
        usage_query = """
            SELECT date, SUM(sessions) s, COUNT(DISTINCT user_id) u FROM app_usage
            WHERE date >= ? AND user_id = ? GROUP BY date"""
        commit_query = """
            SELECT date(committed_at, 'localtime') d, COUNT(*) c, SUM(files_count) f FROM commit_activity
            WHERE status = 'committed' AND date(committed_at, 'localtime') >= ? AND user_id = ? GROUP BY d"""
        event_query = """
            SELECT date(created_at, 'localtime') d, kind, COUNT(*) c,
                   SUM(errors) e, SUM(security) s, SUM(warnings) w
            FROM app_events WHERE date(created_at, 'localtime') >= ? AND user_id = ? GROUP BY d, kind"""
        query_args: tuple = (since, user_id)
    else:
        usage_query = """
            SELECT date, SUM(sessions) s, COUNT(DISTINCT user_id) u FROM app_usage
            WHERE date >= ? GROUP BY date"""
        commit_query = """
            SELECT date(committed_at, 'localtime') d, COUNT(*) c, SUM(files_count) f FROM commit_activity
            WHERE status = 'committed' AND date(committed_at, 'localtime') >= ? GROUP BY d"""
        event_query = """
            SELECT date(created_at, 'localtime') d, kind, COUNT(*) c,
                   SUM(errors) e, SUM(security) s, SUM(warnings) w
            FROM app_events WHERE date(created_at, 'localtime') >= ? GROUP BY d, kind"""
        query_args = (since,)

    for r in conn.execute(usage_query, query_args):
        if r["date"] in idx:
            series["sessions"][idx[r["date"]]] = r["s"] or 0
            series["active_users"][idx[r["date"]]] = r["u"] or 0

    for r in conn.execute(commit_query, query_args):
        if r["d"] in idx:
            series["commits"][idx[r["d"]]] = r["c"] or 0
            series["files_committed"][idx[r["d"]]] = r["f"] or 0

    kind_map = {"push_ok": "pushes", "scan": "scans", "commit_failed": "commit_failures",
                "push_failed": "push_failures", "ai_generate": "ai_generations"}
    for r in conn.execute(event_query, query_args):
        i = idx.get(r["d"])
        if i is None:
            continue
        key = kind_map.get(r["kind"])
        if key:
            series[key][i] += r["c"] or 0
        if r["kind"] == "scan":
            series["vulnerabilities"][i] += r["s"] or 0
            series["errors"][i] += r["e"] or 0
            series["warnings"][i] += r["w"] or 0
    return {"dates": dates, "series": series}


def get_recent_security_events(user_id: int, limit: int = 8) -> List[Dict]:
    """This account's latest scans that found security problems or errors."""
    cur = get_conn().execute("""
        SELECT * FROM app_events
        WHERE user_id = ? AND kind = 'scan' AND (security > 0 OR errors > 0)
        ORDER BY created_at DESC LIMIT ?""", (user_id, limit))
    return [dict(r) for r in cur.fetchall()]


def get_activity_log(user_id: Optional[int] = None, limit: int = 100) -> List[Dict]:
    """Get commit activity log, optionally filtered by user."""
    url = get_server_url()
    if url:
        try:
            params = {"limit": limit}
            if user_id:
                params["user_id"] = user_id
            resp = requests.get(f"{url}/api/activity/commits", params=params, headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                act = resp.json().get("activity")
                if act is not None:
                    return act
        except Exception:
            pass

    conn = get_conn()
    if user_id:
        cur = conn.execute("""
            SELECT ca.*, u.username, u.full_name, u.avatar_color
            FROM commit_activity ca
            JOIN users u ON ca.user_id = u.id
            WHERE ca.user_id = ?
            ORDER BY ca.committed_at DESC LIMIT ?
        """, (user_id, limit))
    else:
        cur = conn.execute("""
            SELECT ca.*, u.username, u.full_name, u.avatar_color
            FROM commit_activity ca
            JOIN users u ON ca.user_id = u.id
            ORDER BY ca.committed_at DESC LIMIT ?
        """, (limit,))
    return [dict(r) for r in cur.fetchall()]


def _record_daily_session(user_id: int) -> None:
    """Record a login session for daily usage tracking."""
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        conn = get_conn()
        conn.execute("""
            INSERT INTO app_usage (user_id, date, sessions)
            VALUES (?, ?, 1)
            ON CONFLICT(user_id, date) DO UPDATE SET sessions = sessions + 1
        """, (user_id, today))
        conn.commit()
    except Exception:
        pass


def get_usage_stats(user_id: Optional[int] = None, days: int = 30) -> List[Dict]:
    """Get daily usage stats for charts."""
    url = get_server_url()
    if url:
        try:
            params = {"days": days}
            if user_id:
                params["user_id"] = user_id
            resp = requests.get(f"{url}/api/usage/stats", params=params, headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                stats = resp.json().get("stats")
                if stats is not None:
                    return stats
        except Exception:
            pass

    conn = get_conn()
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    if user_id:
        cur = conn.execute("""
            SELECT date, SUM(sessions) as sessions, SUM(commits_made) as commits_made
            FROM app_usage WHERE user_id = ? AND date >= ?
            GROUP BY date ORDER BY date
        """, (user_id, since))
    else:
        cur = conn.execute("""
            SELECT date, SUM(sessions) as sessions, SUM(commits_made) as commits_made,
                   COUNT(DISTINCT user_id) as active_users
            FROM app_usage WHERE date >= ?
            GROUP BY date ORDER BY date
        """, (since,))
    return [dict(r) for r in cur.fetchall()]


# ── Session tokens ─────────────────────────────────────────────────────────────

def _save_local_session(token: str, user_id: int):
    try:
        # sessions.expires_at is compared against SQLite's UTC datetime('now'), so store UTC.
        expires = (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        conn = get_conn()
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        conn.execute(
            "INSERT INTO sessions (token, user_id, expires_at) VALUES (?, ?, ?)",
            (token, user_id, expires)
        )
        conn.commit()
    except Exception:
        pass


def create_session_token(user_id: int) -> str:
    """Create a session token for a user (for auto-login)."""
    # Only reuse the active token if it actually belongs to THIS user. Reusing another
    # user's token would let one account inherit another account's session.
    active_tok = get_active_session_token()
    if active_tok:
        try:
            owner = get_conn().execute(
                "SELECT user_id FROM sessions WHERE token = ? AND expires_at > datetime('now')",
                (active_tok,)
            ).fetchone()
            if owner and int(owner["user_id"]) == int(user_id):
                return active_tok
        except Exception:
            pass
        set_active_session_token("")

    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/session", json={"action": "create", "user_id": user_id}, headers=_get_api_headers(), timeout=6)
            if resp.status_code == 200:
                tok = resp.json().get("token")
                if tok:
                    _save_local_session(tok, user_id)
                    set_active_session_token(tok)
                    return tok
        except Exception:
            pass

    token = secrets.token_urlsafe(32)
    _save_local_session(token, user_id)
    set_active_session_token(token)
    return token


def validate_session_token(token: str) -> Optional[Dict]:
    """Validate a session token and return the user dict if valid."""
    url = get_server_url()
    if url:
        try:
            resp = requests.post(f"{url}/api/auth/session", json={"action": "validate", "token": token}, headers=_get_api_headers(token), timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("valid") and data.get("user"):
                    set_active_session_token(token)
                    return data["user"]
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("""
        SELECT u.* FROM sessions s
        JOIN users u ON s.user_id = u.id
        WHERE s.token = ? AND s.expires_at > datetime('now') AND u.is_active = 1
    """, (token,))
    row = cur.fetchone()
    if row:
        set_active_session_token(token)
        return dict(row)
    return None


def revoke_session_token(user_id: int) -> None:
    """Revoke all session tokens for a user (logout)."""
    global _active_token_cache
    _active_token_cache = None
    url = get_server_url()
    if url:
        try:
            requests.post(f"{url}/api/auth/session", json={"action": "revoke", "user_id": user_id}, headers=_get_api_headers(), timeout=6)
        except Exception:
            pass
    conn = get_conn()
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.commit()


# ── Linked GitHub Accounts ───────────────────────────────────────────────────

def _legacy_key_material() -> str:
    """Key material used by builds before AES-256-GCM, kept only to read old ``enc:`` values."""
    try:
        uname = os.getlogin()
    except Exception:
        uname = "default_user"
    return os.getenv("COMMITMASTER_ENCRYPTION_KEY") or f"{uname}:{os.path.expanduser('~')}:cm_sec_key"


_secret_boxes: Dict[str, Any] = {}


def _secret_box():
    """AES-256-GCM box whose key lives beside the active database (one key per product)."""
    from commitmaster.secret_box import SecretBox
    key_path = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), ".secret_key")
    box = _secret_boxes.get(key_path)
    if box is None:
        box = SecretBox.from_env_or_file("COMMITMASTER_ENCRYPTION_KEY", key_path, _legacy_key_material())
        _secret_boxes[key_path] = box
    return box


def _encrypt_token(token: str) -> str:
    """Encrypt a token at rest with AES-256-GCM (legacy ``enc:`` input is re-encrypted)."""
    if not token:
        return token
    return _secret_box().encrypt(token)


def _decrypt_token(token: str) -> str:
    """Decrypt a stored token. Reads AES-GCM, legacy ``enc:`` and legacy plaintext values."""
    if not token:
        return token
    return _secret_box().decrypt(token)


def migrate_encrypted_secrets(conn: Optional[sqlite3.Connection] = None) -> int:
    """Re-encrypt legacy XOR (``enc:``) and plaintext secrets with AES-256-GCM. Idempotent."""
    from commitmaster.secret_box import PREFIX, ENCRYPTED_SECRET_QUERIES
    conn = conn or get_conn()
    box = None                            # created only if something needs migrating
    changed = 0
    for select_sql, update_sql in ENCRYPTED_SECRET_QUERIES:
        try:
            rows = conn.execute(select_sql).fetchall()
        except sqlite3.Error:
            continue                      # older schema without this column
        for row in rows:
            if str(row[1]).startswith(PREFIX):
                continue
            box = box or _secret_box()
            new_value = box.migrate(row[1])
            if new_value is not None and new_value != row[1]:
                conn.execute(update_sql, (new_value, row[0]))
                changed += 1
    if changed:
        conn.commit()
        log.info("Re-encrypted %d stored secret(s) with AES-256-GCM.", changed)
    return changed


def add_github_account(user_id: int, account_name: str, github_username: str,
                       github_token: str, author_name: str = "", author_email: str = "",
                       avatar_url: str = "", is_default: bool = False) -> Optional[int]:
    """Add a new GitHub account for a user. Returns account ID or None on failure."""
    conn = get_conn()
    cur = conn.cursor()

    # If first account or is_default, make it default
    cur.execute("SELECT COUNT(*) FROM github_accounts WHERE user_id = ?", (user_id,))
    count = cur.fetchone()[0]
    default_val = 1 if (is_default or count == 0) else 0

    if default_val == 1:
        # Clear other defaults for this user
        conn.execute("UPDATE github_accounts SET is_default = 0 WHERE user_id = ?", (user_id,))

    enc_token = _encrypt_token(github_token.strip())
    cur.execute("""
        INSERT INTO github_accounts (
            user_id, account_name, github_username, github_token,
            author_name, author_email, avatar_url, is_default
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        user_id, account_name.strip(), github_username.strip(), enc_token,
        author_name.strip(), author_email.strip(), avatar_url.strip(), default_val
    ))
    conn.commit()
    return cur.lastrowid


def update_github_account(account_id: int, user_id: int, **kwargs) -> bool:
    """Update a linked GitHub account's details."""
    allowed = {"account_name", "github_username", "github_token", "author_name", "author_email", "avatar_url", "is_default"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return False

    if "github_token" in updates:
        updates["github_token"] = _encrypt_token(str(updates["github_token"]).strip())

    conn = get_conn()
    if updates.get("is_default"):
        conn.execute("UPDATE github_accounts SET is_default = 0 WHERE user_id = ?", (user_id,))

    set_clause = ", ".join(f"{k} = ?" for k in updates)
    conn.execute(f"UPDATE github_accounts SET {set_clause} WHERE id = ? AND user_id = ?",
                 (*updates.values(), account_id, user_id))
    conn.commit()
    return True


def delete_github_account(account_id: int, user_id: int) -> bool:
    """Delete a linked GitHub account."""
    conn = get_conn()
    # Check if was default
    cur = conn.execute("SELECT is_default FROM github_accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
    row = cur.fetchone()
    was_default = row and row["is_default"]

    conn.execute("DELETE FROM github_accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
    conn.commit()

    if was_default:
        # Set next available account as default if any exist
        cur = conn.execute("SELECT id FROM github_accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
        next_row = cur.fetchone()
        if next_row:
            conn.execute("UPDATE github_accounts SET is_default = 1 WHERE id = ?", (next_row["id"],))
            conn.commit()

    return True


def get_github_accounts(user_id: int) -> List[Dict]:
    """Get all linked GitHub accounts for a user."""
    if not _owner_may_read(user_id):
        return []
    conn = get_conn()
    cur = conn.execute("""
        SELECT ga.*, 
               (SELECT COUNT(*) FROM repo_github_accounts WHERE account_id = ga.id) as bound_repos_count
        FROM github_accounts ga
        WHERE ga.user_id = ?
        ORDER BY ga.is_default DESC, ga.created_at ASC
    """, (user_id,))
    out = []
    for r in cur.fetchall():
        d = dict(r)
        if "github_token" in d:
            d["github_token"] = _decrypt_token(d["github_token"])
        out.append(d)
    return out


def get_github_account(account_id: int, user_id: Optional[int] = None) -> Optional[Dict]:
    """Get a specific GitHub account by ID."""
    conn = get_conn()
    if user_id:
        cur = conn.execute("SELECT * FROM github_accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
    else:
        cur = conn.execute("SELECT * FROM github_accounts WHERE id = ?", (account_id,))
    row = cur.fetchone()
    if not row:
        return None
    d = dict(row)
    if "github_token" in d:
        d["github_token"] = _decrypt_token(d["github_token"])
    return d


def set_default_github_account(account_id: int, user_id: int) -> bool:
    """Set an account as the default GitHub account for a user."""
    conn = get_conn()
    conn.execute("UPDATE github_accounts SET is_default = 0 WHERE user_id = ?", (user_id,))
    conn.execute("UPDATE github_accounts SET is_default = 1 WHERE id = ? AND user_id = ?", (account_id, user_id))
    conn.commit()
    return True


def get_default_github_account(user_id: int) -> Optional[Dict]:
    """Get the user's default GitHub account."""
    conn = get_conn()
    cur = conn.execute("""
        SELECT * FROM github_accounts
        WHERE user_id = ? AND is_default = 1
        LIMIT 1
    """, (user_id,))
    row = cur.fetchone()
    if not row:
        # Fallback to any account if default flag wasn't set
        cur = conn.execute("SELECT * FROM github_accounts WHERE user_id = ? ORDER BY id ASC LIMIT 1", (user_id,))
        row = cur.fetchone()
    if not row:
        return None
    d = dict(row)
    if "github_token" in d:
        d["github_token"] = _decrypt_token(d["github_token"])
    return d


# ── Repository to GitHub Account Bindings ─────────────────────────────────────

def bind_repo_to_account(user_id: int, repo_path: str, account_id: int) -> bool:
    """Bind a local repository path to a specific GitHub account."""
    norm_path = os.path.normpath(repo_path)
    conn = get_conn()
    conn.execute("""
        INSERT INTO repo_github_accounts (user_id, repo_path, account_id)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id, repo_path) DO UPDATE SET account_id = excluded.account_id
    """, (user_id, norm_path, account_id))
    conn.commit()
    return True


def unbind_repo_account(user_id: int, repo_path: str) -> bool:
    """Remove repository to account binding (will use default account instead)."""
    norm_path = os.path.normpath(repo_path)
    conn = get_conn()
    conn.execute("DELETE FROM repo_github_accounts WHERE user_id = ? AND repo_path = ?", (user_id, norm_path))
    conn.commit()
    return True


def get_repo_account(user_id: int, repo_path: str) -> Optional[Dict]:
    """Get the GitHub account assigned to a specific repo (or fallback to default account)."""
    norm_path = os.path.normpath(repo_path)
    conn = get_conn()
    cur = conn.execute("""
        SELECT ga.* FROM repo_github_accounts rga
        JOIN github_accounts ga ON rga.account_id = ga.id
        WHERE rga.user_id = ? AND rga.repo_path = ?
    """, (user_id, norm_path))
    row = cur.fetchone()
    if row:
        return dict(row)

    # Check if watched_repositories explicitly set a github_account_id
    cur2 = conn.execute("""
        SELECT ga.* FROM watched_repositories wr
        JOIN github_accounts ga ON wr.github_account_id = ga.id
        WHERE wr.user_id = ? AND (wr.local_path = ? OR wr.local_path = ?)
    """, (user_id, repo_path, norm_path))
    row2 = cur2.fetchone()
    if row2:
        return dict(row2)

    # Auto-detect from remote URL if not explicitly bound
    detected = auto_detect_and_bind_repo_origin(user_id, norm_path)
    if detected:
        return detected

    # Fallback to user's default account
    return get_default_github_account(user_id)


def auto_detect_and_bind_repo_origin(user_id: int, repo_path: str) -> Optional[Dict]:
    """Auto-detect which linked GitHub account this repo was cloned from, and bind it."""
    norm_path = os.path.normpath(repo_path)
    try:
        from commitmaster import commit_engine
        if not (os.path.isdir(norm_path) and commit_engine.is_git_repo(norm_path)):
            return None
        origin_url = commit_engine.get_remote_url(norm_path, "origin")
        slug = commit_engine.parse_github_slug(origin_url) if origin_url else None
        if not slug:
            return None
        owner = slug.split("/")[0].strip().lower()
        conn = get_conn()
        cur = conn.execute("""
            SELECT * FROM github_accounts
            WHERE user_id = ? AND (LOWER(github_username) = ? OR LOWER(account_name) = ?)
            ORDER BY is_default DESC LIMIT 1
        """, (user_id, owner, owner))
        row = cur.fetchone()
        if row:
            acc = dict(row)
            bind_repo_to_account(user_id, norm_path, acc["id"])
            conn.execute("""
                UPDATE watched_repositories SET github_account_id = ?
                WHERE user_id = ? AND (local_path = ? OR local_path = ?)
            """, (acc["id"], user_id, repo_path, norm_path))
            conn.commit()
            return acc
    except Exception as exc:
        log.debug("auto_detect_and_bind_repo_origin error: %s", exc)
    return None


def get_all_repo_bindings(user_id: int) -> Dict[str, int]:
    """Get all repo_path -> account_id bindings for a user."""
    conn = get_conn()
    cur = conn.execute("SELECT repo_path, account_id FROM repo_github_accounts WHERE user_id = ?", (user_id,))
    return {row["repo_path"]: row["account_id"] for row in cur.fetchall()}


# ── System Settings Helpers ──────────────────────────────────────────────────

def get_system_setting(key: str, default: str = "") -> str:
    """Get a system setting value."""
    url = get_server_url()
    if url:
        try:
            resp = requests.get(f"{url}/api/settings", headers=_get_api_headers(), timeout=5)
            if resp.status_code == 200:
                settings = resp.json().get("settings", {})
                if key in settings:
                    return settings[key]
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,))
    row = cur.fetchone()
    return row["value"] if row else default


def set_system_setting(key: str, value: str, user_id: Optional[int] = None) -> bool:
    """Set a system setting value."""
    url = get_server_url()
    if url:
        try:
            requests.post(f"{url}/api/settings", json={"key": key, "value": str(value), "user_id": user_id}, headers=_get_api_headers(), timeout=5)
        except Exception:
            pass

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    conn = get_conn()
    conn.execute("""
        INSERT INTO system_settings (key, value, updated_at, updated_by)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value,
            updated_at = excluded.updated_at, updated_by = excluded.updated_by
    """, (key, str(value), now, user_id))
    conn.commit()
    return True


def get_all_system_settings() -> Dict[str, str]:
    """Get all system settings as a dictionary."""
    url = get_server_url()
    if url:
        try:
            resp = requests.get(f"{url}/api/settings", headers=_get_api_headers(), timeout=5)
            if resp.status_code == 200:
                s = resp.json().get("settings")
                if s is not None:
                    return s
        except Exception:
            pass

    conn = get_conn()
    cur = conn.execute("SELECT key, value FROM system_settings")
    return {row["key"]: row["value"] for row in cur.fetchall()}


# ── Watched Repositories Operations ──────────────────────────────────────────

def add_or_update_watched_repo(
    user_id: int,
    repo_full_name: str,
    repo_name: str,
    clone_url: str = "",
    ssh_url: str = "",
    default_branch: str = "main",
    local_path: str = "",
    is_private: int = 0,
    description: str = "",
    github_account_id: Optional[int] = None,
    is_active_watch: int = 1,
) -> int:
    """Insert or update a watched GitHub repository."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO watched_repositories (
            user_id, github_account_id, repo_name, repo_full_name,
            clone_url, ssh_url, default_branch, local_path,
            is_private, description, is_active_watch
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id, repo_full_name) DO UPDATE SET
            github_account_id = COALESCE(excluded.github_account_id, watched_repositories.github_account_id),
            repo_name = excluded.repo_name,
            clone_url = excluded.clone_url,
            ssh_url = excluded.ssh_url,
            default_branch = excluded.default_branch,
            is_private = excluded.is_private,
            description = excluded.description,
            local_path = CASE WHEN excluded.local_path != '' THEN excluded.local_path ELSE watched_repositories.local_path END
    """, (
        user_id, github_account_id, repo_name, repo_full_name,
        clone_url, ssh_url, default_branch, local_path,
        1 if is_private else 0, description or "", is_active_watch,
    ))
    conn.commit()
    last_id = cur.lastrowid

    url = get_server_url()
    if url:
        try:
            requests.post(f"{url}/api/users/{user_id}/watched-repos", json={
                "github_account_id": github_account_id,
                "repo_name": repo_name,
                "repo_full_name": repo_full_name,
                "clone_url": clone_url,
                "ssh_url": ssh_url,
                "default_branch": default_branch,
                "local_path": local_path,
                "is_private": 1 if is_private else 0,
                "description": description or "",
                "is_active_watch": is_active_watch
            }, headers=_get_api_headers(), timeout=6)
        except Exception:
            pass

    return last_id


def toggle_watched_repo(repo_id: int, user_id: int, is_active: Optional[bool] = None) -> bool:
    """Toggle or set the active watch status of a repository."""
    conn = get_conn()
    if is_active is None:
        conn.execute("""
            UPDATE watched_repositories
            SET is_active_watch = CASE WHEN is_active_watch = 1 THEN 0 ELSE 1 END
            WHERE id = ? AND user_id = ?
        """, (repo_id, user_id))
    else:
        conn.execute("""
            UPDATE watched_repositories
            SET is_active_watch = ?
            WHERE id = ? AND user_id = ?
        """, (1 if is_active else 0, repo_id, user_id))
    conn.commit()
    return True


def set_watched_repo_local_path(repo_id: int, user_id: int, local_path: str) -> bool:
    """Assign or update the local folder path for a watched repository."""
    norm_path = os.path.normpath(local_path) if local_path else ""
    conn = get_conn()
    conn.execute("""
        UPDATE watched_repositories
        SET local_path = ?
        WHERE id = ? AND user_id = ?
    """, (norm_path, repo_id, user_id))
    conn.commit()
    return True


def delete_watched_repo(repo_id: int, user_id: int) -> bool:
    """Remove a repository from the user's watched list."""
    url = get_server_url()
    if url:
        try:
            requests.delete(f"{url}/api/users/{user_id}/watched-repos/{repo_id}", headers=_get_api_headers(), timeout=6)
        except Exception:
            pass

    conn = get_conn()
    conn.execute("DELETE FROM watched_repositories WHERE id = ? AND user_id = ?", (repo_id, user_id))
    conn.commit()
    return True


def get_watched_repos(user_id: Optional[int] = None, active_only: bool = False) -> List[Dict]:
    """Retrieve watched repositories (optionally filtered by user and active watch status)."""
    conn = get_conn()
    query = """
        SELECT wr.*, ga.account_name, ga.github_username
        FROM watched_repositories wr
        LEFT JOIN github_accounts ga ON wr.github_account_id = ga.id
    """
    conditions = []
    params = []
    if user_id is not None:
        conditions.append("wr.user_id = ?")
        params.append(user_id)
    if active_only:
        conditions.append("wr.is_active_watch = 1")

    if conditions:
        query += " WHERE " + " AND ".join(conditions)

    query += " ORDER BY wr.is_active_watch DESC, wr.repo_name ASC"
    cur = conn.execute(query, tuple(params))
    out = []
    for r in cur:
        out.append(dict(r))
    return out


def get_watched_repo_by_path(local_path: str, user_id: Optional[int] = None) -> Optional[Dict]:
    """Find a watched repository by its local folder path."""
    if not local_path:
        return None
    norm_path = os.path.normpath(local_path)
    conn = get_conn()
    query = "SELECT * FROM watched_repositories WHERE local_path = ?"
    params = [norm_path]
    if user_id is not None:
        query += " AND user_id = ?"
        params.append(user_id)
    cur = conn.execute(query, tuple(params))
    row = cur.fetchone()
    return dict(row) if row else None


def sync_github_repos(user_id: int, github_account_id: int, repos_list: List[Dict]) -> int:
    """Bulk upsert repositories discovered from GitHub for a user."""
    conn = get_conn()
    count = 0
    for repo in repos_list:
        full_name = repo.get("full_name") or repo.get("name")
        if not full_name:
            continue
        name = repo.get("name") or full_name.split("/")[-1]
        clone_url = repo.get("clone_url", "")
        ssh_url = repo.get("ssh_url", "")
        default_branch = repo.get("default_branch", "main")
        is_private = 1 if repo.get("private") else 0
        desc = repo.get("description") or ""

        conn.execute("""
            INSERT INTO watched_repositories (
                user_id, github_account_id, repo_name, repo_full_name,
                clone_url, ssh_url, default_branch, is_private, description, is_active_watch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(user_id, repo_full_name) DO UPDATE SET
                github_account_id = excluded.github_account_id,
                repo_name = excluded.repo_name,
                clone_url = excluded.clone_url,
                ssh_url = excluded.ssh_url,
                default_branch = excluded.default_branch,
                is_private = excluded.is_private,
                description = excluded.description
        """, (user_id, github_account_id, name, full_name, clone_url, ssh_url, default_branch, is_private, desc))
        count += 1
    conn.commit()
    return count


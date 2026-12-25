"""
CommitMaster — Central Cloud Backend Server.
============================================
Provides centralized authentication, user administration, activity logging,
and multi-device data synchronization for CommitMaster desktop clients.

Deployment targets:
  - Render (Free 1-click web service via render.yaml or Dockerfile)
  - Any container host or VPS (Dockerfile)
  - Local PC / Private Network (python server.py)

Database backend:
  - SQLite only, at SERVER_DB_PATH (default: server_commitmaster.db beside this file).
    PostgreSQL is NOT supported; DATABASE_URL is ignored (a startup error is logged if set).
  - Put SERVER_DB_PATH on persistent storage (a Docker volume or a Render persistent disk).
    On hosts with an ephemeral filesystem (e.g. Render's Free plan) every deploy or restart
    deletes all accounts and data. Run backup_server_db.py regularly.
"""

import os
import sys
import json
import sqlite3
import hashlib
import hmac
import base64
import secrets
import logging
import time
import threading
import fnmatch
from functools import wraps
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, List, Any, Tuple


def _utcnow() -> datetime:
    """Naive UTC "now". SQLite's datetime('now') is UTC, so every timestamp this server writes or
    compares must be UTC too; local time made short-lived tokens expire on creation west of UTC (SEC-04)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)

from flask import Flask, request, jsonify, render_template_string, g

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] %(levelname)s in %(name)s: %(message)s"
)
logger = logging.getLogger("commitmaster-server")

app = Flask(__name__)
# Refuse oversized bodies (Flask answers 413). Avatars are the largest legitimate payload.
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_REQUEST_BYTES", str(2 * 1024 * 1024)))
# Behind a hosting proxy (Render, Railway) every request arrives from the proxy's address,
# so per-IP rate limits would lump all users together. Trust exactly the configured number
# of proxy hops; with none configured, X-Forwarded-For is ignored and cannot be spoofed.
_TRUSTED_PROXY_HOPS = int(os.getenv("TRUST_PROXY_HOPS", "0") or "0")
if _TRUSTED_PROXY_HOPS > 0:
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_TRUSTED_PROXY_HOPS, x_proto=_TRUSTED_PROXY_HOPS)

MIN_PASSWORD_LENGTH = 8
_EMAIL_RE = __import__("re").compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,63}$")
_USERNAME_RE = __import__("re").compile(r"^[A-Za-z0-9_.-]{3,32}$")

# Allowed CORS origins
ALLOWED_ORIGIN_PATTERNS = [
    o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "http://localhost:*,http://127.0.0.1:*,https://localhost:*,https://127.0.0.1:*,app://*").split(",") if o.strip() and o.strip().lower() != "null"
]

# Basic CORS headers helper
@app.after_request
def add_cors_headers(response):
    req_origin = request.headers.get("Origin")
    if req_origin and req_origin.lower() != "null":
        if any(fnmatch.fnmatch(req_origin, pat) for pat in ALLOWED_ORIGIN_PATTERNS) or os.getenv("CORS_ALLOW_ALL") == "1":
            response.headers["Access-Control-Allow-Origin"] = req_origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
        else:
            response.headers["Access-Control-Allow-Origin"] = "null"
    else:
        response.headers["Access-Control-Allow-Origin"] = "*"

    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Requested-With, X-Session-Token"
    # Security checklist headers (Item 18)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response

# Configuration
SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.getenv("SERVER_DB_PATH", os.path.join(SERVER_DIR, "server_commitmaster.db"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()


def _warn_about_storage() -> None:
    """Say loudly when data is not where the operator probably thinks it is."""
    if DATABASE_URL:
        logger.error("DATABASE_URL is set, but this server only supports SQLite. DATABASE_URL is "
                     "ignored; data is stored in the SQLite file at SERVER_DB_PATH.")
    if os.getenv("RENDER") and not os.getenv("SERVER_DB_PATH"):
        logger.error("Running on Render without SERVER_DB_PATH: the database lives in the app "
                     "directory and is erased on every deploy or restart. Attach a persistent disk "
                     "and point SERVER_DB_PATH at it (see render.yaml).")

# Default admin credentials
# Administrator identity comes only from the server environment. Nothing here is shipped as a client secret.
DEFAULT_ADMIN_USER = os.getenv("ADMIN_USERNAME", "").strip()
DEFAULT_ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()
DEFAULT_ADMIN_FULL_NAME = os.getenv("ADMIN_FULL_NAME", "").strip() or DEFAULT_ADMIN_USER or "Administrator"

_server_admin_pass = os.getenv("ADMIN_PASSWORD", "").strip()
if DEFAULT_ADMIN_USER and not _server_admin_pass:
    _admin_secret_file = os.path.join(SERVER_DIR, ".admin_initial_secret")
    if os.path.exists(_admin_secret_file):
        try:
            with open(_admin_secret_file, "r", encoding="utf-8") as _f:
                _server_admin_pass = _f.read().strip()
        except Exception:
            pass
    if not _server_admin_pass:
        _server_admin_pass = secrets.token_urlsafe(20)
        try:
            with open(_admin_secret_file, "w", encoding="utf-8") as _f:
                _f.write(_server_admin_pass)
        except Exception:
            pass
DEFAULT_ADMIN_PASS = _server_admin_pass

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

def sanitize_user(user_dict: Optional[Dict[str, Any]], is_admin_viewer: Optional[bool] = None) -> Optional[Dict[str, Any]]:
    """Sanitize user object for API responses, stripping password hash and masking admin email for non-admins."""
    if not user_dict:
        return None
    d = dict(user_dict)
    d.pop("password_hash", None)
    if is_admin_viewer is None:
        curr = getattr(g, "current_user", None)
        is_admin_viewer = bool(curr and curr.get("role") == "admin")
    if (d.get("role") == "admin" or d.get("username") == DEFAULT_ADMIN_USER) and not is_admin_viewer:
        d["email"] = mask_admin_email(d.get("email", ""), is_admin_viewer=False)
    return d

# In-memory rate limiting structures
_rate_lock = threading.Lock()
_login_failures: Dict[str, List[float]] = {}
_reset_failures: Dict[str, List[float]] = {}
_register_attempts: Dict[str, List[float]] = {}
_questions_attempts: Dict[str, List[float]] = {}
_check_attempts: Dict[str, List[float]] = {}

def check_rate_limit(tracker: Dict[str, List[float]], key: str, max_attempts: int = 5, window_seconds: int = 900) -> Tuple[bool, int]:
    now = time.time()
    with _rate_lock:
        attempts = tracker.get(key, [])
        attempts = [t for t in attempts if now - t < window_seconds]
        tracker[key] = attempts
        if len(attempts) >= max_attempts:
            oldest = min(attempts)
            retry_after = int(window_seconds - (now - oldest)) + 1
            return False, max(1, retry_after)
        return True, 0

def record_rate_failure(tracker: Dict[str, List[float]], key: str):
    now = time.time()
    with _rate_lock:
        if key not in tracker:
            tracker[key] = []
        tracker[key].append(now)

def clear_rate_failures(tracker: Dict[str, List[float]], key: str):
    with _rate_lock:
        tracker.pop(key, None)

# Token & Secret Encryption Utilities
_secret_box_instance = None


def _secret_box():
    """AES-256-GCM box. Key: SERVER_ENCRYPTION_KEY, else a random key file beside the DB."""
    global _secret_box_instance
    if _secret_box_instance is None:
        from commitmaster.secret_box import SecretBox
        if not os.getenv("SERVER_ENCRYPTION_KEY"):
            logger.warning("SERVER_ENCRYPTION_KEY is not set; using a key file beside the database. "
                           "Set it in production so secrets survive a disk reset together with the data.")
        legacy = os.getenv("SERVER_ENCRYPTION_KEY") or f"{DEFAULT_ADMIN_USER}:cm_server_sec_key"
        key_path = os.path.join(os.path.dirname(os.path.abspath(DB_FILE)), ".server_secret_key")
        _secret_box_instance = SecretBox.from_env_or_file("SERVER_ENCRYPTION_KEY", key_path, legacy)
    return _secret_box_instance


def _encrypt_token(token: str) -> str:
    """Encrypt a secret at rest with AES-256-GCM (legacy ``enc:`` input is re-encrypted)."""
    if not token:
        return token
    return _secret_box().encrypt(token)


def _decrypt_token(token: str) -> str:
    """Decrypt a stored secret. Reads AES-GCM, legacy ``enc:`` and legacy plaintext values."""
    if not token:
        return token
    return _secret_box().decrypt(token)


def migrate_encrypted_secrets(cur) -> int:
    """Re-encrypt legacy XOR (``enc:``) and plaintext secrets with AES-256-GCM. Idempotent."""
    from commitmaster.secret_box import PREFIX, ENCRYPTED_SECRET_QUERIES
    box = None                            # created only if something needs migrating
    changed = 0
    for select_sql, update_sql in ENCRYPTED_SECRET_QUERIES:
        try:
            rows = cur.execute(select_sql).fetchall()
        except sqlite3.Error:
            continue
        for row in rows:
            if str(row[1]).startswith(PREFIX):
                continue
            box = box or _secret_box()
            new_value = box.migrate(row[1])
            if new_value is not None and new_value != row[1]:
                cur.execute(update_sql, (new_value, row[0]))
                changed += 1
    if changed:
        logger.info("Re-encrypted %d stored secret(s) with AES-256-GCM.", changed)
    return changed

# Password hashing utilities
def hash_password(password: str) -> str:
    try:
        import bcrypt
        return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    except Exception:
        salt = secrets.token_hex(16)
        hashed = hashlib.sha256(f"{salt}{password}".encode()).hexdigest()
        return f"sha256${salt}${hashed}"

def verify_password(password: str, password_hash: str) -> bool:
    try:
        import bcrypt
        if password_hash.startswith("sha256$"):
            parts = password_hash.split("$")
            salt, stored = parts[1], parts[2]
            return hmac.compare_digest(hashlib.sha256(f"{salt}{password}".encode()).hexdigest(), stored)
        return bcrypt.checkpw(password.encode(), password_hash.encode())
    except Exception:
        if password_hash.startswith("sha256$"):
            parts = password_hash.split("$")
            salt, stored = parts[1], parts[2]
            return hmac.compare_digest(hashlib.sha256(f"{salt}{password}".encode()).hexdigest(), stored)
        return False

# Database connection
def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # Track request connections so one that a failed request leaves open is closed at the
    # end of the request. A leaked connection holds SQLite's write lock and blocks every
    # later write (sign-ups, logins) until it is garbage-collected.
    try:
        from flask import has_request_context
        if has_request_context():
            g.setdefault("_db_conns", []).append(conn)
    except Exception:
        pass
    return conn


@app.teardown_request
def _close_request_connections(_exc=None):
    for conn in g.pop("_db_conns", []):
        try:
            conn.rollback()
            conn.close()
        except Exception:
            pass

# ── Authentication & Authorization Middleware ────────────────────────────────
def extract_auth_token() -> Optional[str]:
    """Extract bearer or session token strictly from Authorization or X-Session-Token header."""
    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header:
        if auth_header.lower().startswith("bearer "):
            return auth_header[7:].strip()
        return auth_header
    x_tok = request.headers.get("X-Session-Token", "").strip()
    if x_tok:
        return x_tok
    return None

def environment_name() -> str:
    env = os.getenv("APP_ENVIRONMENT", "production").strip().lower()
    return env if env in ("production", "staging") else "production"


def get_current_user_from_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    """Look up the session. Privilege comes from the session scope, not from the account row alone."""
    if not token:
        return None
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("""
            SELECT u.*,
                   s.scope AS session_scope,
                   s.read_only AS session_read_only,
                   s.impersonator_id AS session_impersonator_id,
                   s.audience AS session_audience
            FROM sessions s
            JOIN users u ON s.user_id = u.id
            WHERE s.token = ? AND s.expires_at > datetime('now') AND u.is_active = 1
        """, (token,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return None
        u_dict = dict(row)
        u_dict.pop("password_hash", None)
        scope = u_dict.get("session_scope") or "user"
        audience = u_dict.get("session_audience") or "production"
        if audience != environment_name():
            return None
        u_dict["session_scope"] = scope
        if scope != "admin":
            u_dict["role"] = "user"
        for secret_key in ("github_token", "openai_api_key", "claude_api_key", "gemini_api_key", "api_key"):
            u_dict.pop(secret_key, None)
        return u_dict
    except Exception as exc:
        logger.error(f"Error checking session token: {exc}")
    return None


def insert_session(cur, user_id: int, *, scope: str = "user", read_only: int = 0,
                   impersonator_id: Optional[int] = None, justification: str = "", hours: float = 24 * 30) -> Tuple[str, str]:
    token = secrets.token_urlsafe(32)
    expires = (_utcnow() + timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        INSERT INTO sessions
            (token, user_id, expires_at, scope, read_only, impersonator_id, audience, justification)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (token, user_id, expires, scope, int(read_only), impersonator_id, environment_name(), justification))
    return token, expires


def write_audit(cur, actor_id: Optional[int], action: str, target_user_id: Optional[int], detail: str) -> None:
    cur.execute("""
        INSERT INTO audit_log (actor_id, action, target_user_id, detail, source)
        VALUES (?, ?, ?, ?, 'server')
    """, (actor_id, action, target_user_id, detail[:500]))


def reject_product_environment():
    """Demo clients cannot use production. Production clients cannot use staging."""
    product_name = (request.headers.get("X-CommitMaster-Product") or "").strip().lower()
    env = environment_name()
    if env == "production" and product_name in ("demo", "staging"):
        return jsonify({"error": "Demo credentials are not accepted by production."}), 403
    if env == "staging" and product_name not in ("demo", "staging"):
        return jsonify({"error": "Production credentials are not accepted by the staging service."}), 403
    return None


def _totp_secret() -> str:
    configured = os.getenv("ADMIN_TOTP_SECRET", "").strip()
    if configured:
        return configured
    secret_path = os.path.join(os.path.dirname(DB_FILE), ".admin_totp_secret")
    if os.path.exists(secret_path):
        with open(secret_path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    import base64
    raw = secrets.token_bytes(20)
    generated = base64.b32encode(raw).decode("ascii").rstrip("=")
    os.makedirs(os.path.dirname(secret_path) or ".", exist_ok=True)
    with open(secret_path, "w", encoding="utf-8") as handle:
        handle.write(generated)
    try:
        os.chmod(secret_path, 0o600)
    except OSError:
        pass
    logger.info("Created an admin authenticator secret on the server host. It is not sent to desktop clients.")
    return generated

def require_auth(admin_only: bool = False, allow_self_user_id: bool = True):
    """
    Decorator enforcing session authentication and row-level authorization.
    - If admin_only is True: requires role == 'admin'.
    - If allow_self_user_id is True and 'user_id' is in route parameters:
      ensures caller matches 'user_id' unless caller is an admin.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            tok = extract_auth_token()
            user = get_current_user_from_token(tok)
            if not user:
                return jsonify({"error": "Unauthorized: valid session token required."}), 401

            privileged = user.get("session_scope") == "admin" and not user.get("session_impersonator_id")
            if admin_only and not privileged:
                return jsonify({"error": "Forbidden: administrator privileges required."}), 403

            if allow_self_user_id and "user_id" in kwargs:
                target_uid = kwargs["user_id"]
                if not privileged and user.get("id") != target_uid:
                    return jsonify({"error": "Forbidden: cannot access or modify another user's data."}), 403

            if user.get("session_read_only") and request.method not in ("GET", "HEAD", "OPTIONS"):
                return jsonify({"error": "This session is read-only."}), 403

            g.current_user = user
            return fn(*args, **kwargs)
        return wrapper
    return decorator

def init_db():
    conn = get_db()
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT NOT NULL UNIQUE,
            email         TEXT NOT NULL UNIQUE,
            full_name     TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            role          TEXT NOT NULL DEFAULT 'user',
            avatar_color  TEXT NOT NULL DEFAULT '#3fb950',
            is_active     INTEGER NOT NULL DEFAULT 1,
            created_at    TEXT NOT NULL DEFAULT (datetime('now')),
            last_login    TEXT,
            bio           TEXT DEFAULT ''
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            user_id             INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            watched_apps        TEXT DEFAULT '["Code.exe","Cursor.exe","Antigravity.exe"]',
            projects_dirs       TEXT DEFAULT '[]',
            auto_commit         INTEGER DEFAULT 0,
            skip_sensitive      INTEGER DEFAULT 1,
            session_end_grace   INTEGER DEFAULT 120,
            ai_base_url         TEXT DEFAULT 'http://localhost:1234/v1',
            ai_model            TEXT DEFAULT '',
            theme               TEXT DEFAULT 'dark',
            notifications       INTEGER DEFAULT 1,
            accent_color        TEXT DEFAULT '#3fb950',
            font_family         TEXT DEFAULT 'Segoe UI',
            font_scale          TEXT DEFAULT 'standard',
            ui_density          TEXT DEFAULT 'comfortable',
            auto_push           INTEGER DEFAULT 0,
            ask_before_push     INTEGER DEFAULT 1,
            ai_provider         TEXT DEFAULT 'bionic',
            openai_api_key      TEXT DEFAULT '',
            claude_api_key      TEXT DEFAULT '',
            gemini_api_key      TEXT DEFAULT '',
            openai_model        TEXT DEFAULT 'gpt-4o-mini',
            claude_model        TEXT DEFAULT 'claude-3-5-haiku-20241022',
            gemini_model        TEXT DEFAULT 'gemini-1.5-flash',
            reminder_interval_enabled    INTEGER DEFAULT 1,
            reminder_interval_hours      INTEGER DEFAULT 1,
            reminder_interval_minutes    INTEGER DEFAULT 0,
            reminder_app_monitor_enabled INTEGER DEFAULT 1,
            reminder_only_if_dirty       INTEGER DEFAULT 1
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS commit_activity (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            repo_path   TEXT NOT NULL,
            repo_name   TEXT NOT NULL,
            commit_hash TEXT DEFAULT '',
            commit_msg  TEXT NOT NULL,
            files_count INTEGER DEFAULT 0,
            status      TEXT NOT NULL DEFAULT 'committed',
            committed_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_usage (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            date        TEXT NOT NULL,
            sessions    INTEGER NOT NULL DEFAULT 1,
            commits_made INTEGER NOT NULL DEFAULT 0,
            repos_scanned INTEGER NOT NULL DEFAULT 0,
            UNIQUE(user_id, date)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            token       TEXT PRIMARY KEY,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            created_at  TEXT NOT NULL DEFAULT (datetime('now')),
            expires_at  TEXT NOT NULL
        )
    """)
    cur.execute("PRAGMA table_info(sessions)")
    session_cols = {c[1] for c in cur.fetchall()}
    session_alters = {
        "scope": "ALTER TABLE sessions ADD COLUMN scope TEXT NOT NULL DEFAULT 'user'",
        "read_only": "ALTER TABLE sessions ADD COLUMN read_only INTEGER NOT NULL DEFAULT 0",
        "impersonator_id": "ALTER TABLE sessions ADD COLUMN impersonator_id INTEGER",
        "audience": "ALTER TABLE sessions ADD COLUMN audience TEXT NOT NULL DEFAULT 'production'",
        "justification": "ALTER TABLE sessions ADD COLUMN justification TEXT NOT NULL DEFAULT ''",
    }
    for column, statement in session_alters.items():
        if column not in session_cols:
            cur.execute(statement)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS audit_log (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at      TEXT NOT NULL DEFAULT (datetime('now')),
            actor_id        INTEGER,
            action          TEXT NOT NULL,
            target_user_id  INTEGER,
            detail          TEXT NOT NULL DEFAULT '',
            source          TEXT NOT NULL DEFAULT 'server'
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL,
            updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
            updated_by  INTEGER REFERENCES users(id)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS github_accounts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            account_name    TEXT NOT NULL,
            github_username TEXT NOT NULL,
            github_token    TEXT NOT NULL,
            author_name     TEXT DEFAULT '',
            author_email    TEXT DEFAULT '',
            avatar_url      TEXT DEFAULT '',
            is_default      INTEGER NOT NULL DEFAULT 0,
            created_at      TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS repo_github_accounts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            repo_path   TEXT NOT NULL,
            account_id  INTEGER NOT NULL REFERENCES github_accounts(id) ON DELETE CASCADE,
            UNIQUE(user_id, repo_path)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS watched_repositories (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id           INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            github_account_id INTEGER REFERENCES github_accounts(id) ON DELETE SET NULL,
            repo_name         TEXT NOT NULL,
            repo_full_name    TEXT NOT NULL,
            clone_url         TEXT DEFAULT '',
            ssh_url           TEXT DEFAULT '',
            default_branch    TEXT DEFAULT 'main',
            local_path        TEXT DEFAULT '',
            is_private        INTEGER NOT NULL DEFAULT 0,
            description       TEXT DEFAULT '',
            is_active_watch   INTEGER NOT NULL DEFAULT 1,
            last_scanned      TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE(user_id, repo_full_name)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_events (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER REFERENCES users(id) ON DELETE CASCADE,
            kind        TEXT NOT NULL,
            repo_name   TEXT NOT NULL DEFAULT '',
            files       INTEGER NOT NULL DEFAULT 0,
            errors      INTEGER NOT NULL DEFAULT 0,
            security    INTEGER NOT NULL DEFAULT 0,
            warnings    INTEGER NOT NULL DEFAULT 0,
            detail      TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL DEFAULT (datetime('now'))
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_server_events_kind ON app_events(kind, created_at)")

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
    cur.execute("CREATE INDEX IF NOT EXISTS idx_server_security_questions_user_id ON user_security_questions(user_id)")

    # Ensure view alias for analytics_events pointing to app_events exists
    try:
        cur.execute("""
            CREATE VIEW IF NOT EXISTS analytics_events AS
            SELECT id, user_id, kind, repo_name, detail, created_at FROM app_events
        """)
    except Exception:
        pass

    # Ensure avatar_image exists on users table
    cur.execute("PRAGMA table_info(users)")
    u_cols = [c[1] for c in cur.fetchall()]
    if "avatar_image" not in u_cols:
        try:
            cur.execute("ALTER TABLE users ADD COLUMN avatar_image TEXT DEFAULT ''")
        except Exception:
            pass

    conn.commit()

    # Ensure the configured admin account exists
    if not DEFAULT_ADMIN_USER:
        conn.commit()
        conn.close()
        return
    cur.execute("DELETE FROM users WHERE username = 'admin'")

    # Clean up legacy username if present and update to clean Saumya profile
    cur.execute("SELECT id FROM users WHERE username = 'Admin#_$aumy@.P@tel_#'")
    legacy_admin = cur.fetchone()
    if legacy_admin:
        cur.execute("SELECT id FROM users WHERE (email = ? OR username = ?) AND id != ?", (DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_USER, legacy_admin["id"]))
        existing_target = cur.fetchone()
        if existing_target:
            cur.execute("DELETE FROM users WHERE id = ?", (legacy_admin["id"],))
        else:
            cur.execute("UPDATE users SET username = ?, full_name = ?, role = 'admin', email = ? WHERE id = ?",
                        (DEFAULT_ADMIN_USER, DEFAULT_ADMIN_FULL_NAME, DEFAULT_ADMIN_EMAIL, legacy_admin["id"]))

    # Demote any other unauthorized accounts claiming admin role
    cur.execute("UPDATE users SET role = 'user' WHERE role = 'admin' AND email != ? AND username != ?", (DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_USER))

    cur.execute("SELECT id, email, password_hash FROM users WHERE username = ? OR email = ?", (DEFAULT_ADMIN_USER, DEFAULT_ADMIN_EMAIL))
    saumya_row = cur.fetchone()
    if not saumya_row:
        pw_hash = hash_password(DEFAULT_ADMIN_PASS)
        cur.execute("""
            INSERT INTO users (username, email, full_name, password_hash, role, avatar_color)
            VALUES (?, ?, ?, ?, 'admin', '#3fb950')
        """, (DEFAULT_ADMIN_USER, DEFAULT_ADMIN_EMAIL, DEFAULT_ADMIN_FULL_NAME, pw_hash))
        admin_id = cur.lastrowid
        cur.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (admin_id,))
        logger.info(f"Initialized default admin account: '{DEFAULT_ADMIN_USER}' ({DEFAULT_ADMIN_EMAIL})")
    else:
        if saumya_row["email"] != DEFAULT_ADMIN_EMAIL and DEFAULT_ADMIN_EMAIL:
            cur.execute("UPDATE users SET email = ? WHERE id = ?", (DEFAULT_ADMIN_EMAIL, saumya_row["id"]))
        if not verify_password(DEFAULT_ADMIN_PASS, saumya_row["password_hash"]):
            new_hash = hash_password(DEFAULT_ADMIN_PASS)
            cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, saumya_row["id"]))
        cur.execute("UPDATE users SET role = 'admin' WHERE username = ?", (DEFAULT_ADMIN_USER,))

    migrate_encrypted_secrets(cur)
    conn.commit()
    conn.close()

# Initialize DB on server load
_warn_about_storage()
init_db()

# ── Versioned migrations (everything after the init_db baseline) ─────────────
from commitmaster import sync_protocol
from commitmaster.migrations import Migration, migrate as _migrate


def _m2_sync_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_records (
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            kind       TEXT    NOT NULL,
            record_id  TEXT    NOT NULL,
            rev        INTEGER NOT NULL,
            updated_at TEXT    NOT NULL,
            device_id  TEXT    NOT NULL,
            deleted    INTEGER NOT NULL DEFAULT 0,
            payload    TEXT    NOT NULL,
            PRIMARY KEY (user_id, kind, record_id)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sync_records_rev ON sync_records (user_id, rev)")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_counters (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            rev     INTEGER NOT NULL
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS sync_requests (
            user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            idem_key   TEXT    NOT NULL,
            response   TEXT    NOT NULL,
            created_at TEXT    NOT NULL,
            PRIMARY KEY (user_id, idem_key)
        )""")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_commit_activity_user_time ON commit_activity (user_id, committed_at)")


SERVER_MIGRATIONS = [Migration(2, "sync tables", _m2_sync_tables)]


def run_migrations():
    conn = get_db()
    try:
        applied = _migrate(conn, SERVER_MIGRATIONS)
        if applied:
            logger.info("Applied schema migrations: %s", applied)
    finally:
        conn.close()


run_migrations()

_IDEMPOTENCY_TTL_DAYS = 7


def _apply_synced_side_effects(cur, user_id: int, change: dict) -> None:
    """Keep the tables the existing endpoints read in step with synced records."""
    payload = change["payload"]
    if change["kind"] == "preference" and not change["deleted"]:
        cur.execute("PRAGMA table_info(user_preferences)")
        if change["record_id"] not in {c[1] for c in cur.fetchall()}:
            return                     # synced for other devices; this server has no column for it
        cur.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (user_id,))
        cur.execute(f"UPDATE user_preferences SET {change['record_id']} = ? WHERE user_id = ?",
                    (payload.get("value"), user_id))
    elif change["kind"] == "commit":
        status = str(payload.get("status") or "committed")[:20]
        cur.execute("""
            INSERT INTO commit_activity (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status)
            VALUES (?, '', ?, ?, ?, ?, ?)
        """, (user_id, str(payload.get("repo_name") or "")[:200], str(payload.get("commit_hash") or "")[:64],
              str(payload.get("message") or "")[:2000], max(0, int(payload.get("files_count") or 0)), status))
        if status == "committed":
            today = _utcnow().strftime("%Y-%m-%d")
            cur.execute("""
                INSERT INTO app_usage (user_id, date, sessions, commits_made) VALUES (?, ?, 0, 1)
                ON CONFLICT(user_id, date) DO UPDATE SET commits_made = commits_made + 1
            """, (user_id, today))


@app.route("/api/sync/push", methods=["POST"])
@require_auth(allow_self_user_id=False)
def sync_push():
    """Store a batch of changes. Safe to retry: the same idempotency key returns the first answer."""
    user_id = g.current_user["id"]
    data = request.get_json(force=True, silent=True) or {}
    idem = str(data.get("idempotency_key") or "")
    device_id = str(data.get("device_id") or "")
    changes = data.get("changes")
    if not (8 <= len(idem) <= 128) or not (1 <= len(device_id) <= 64) or not isinstance(changes, list):
        return jsonify({"error": "idempotency_key, device_id and changes are required."}), 400
    if len(changes) > sync_protocol.MAX_BATCH:
        return jsonify({"error": f"At most {sync_protocol.MAX_BATCH} changes per request."}), 400
    try:
        clean = [sync_protocol.validate_change(c) for c in changes]
    except sync_protocol.SyncError as exc:
        return jsonify({"error": f"Change refused: {exc}"}), 400

    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("SELECT response FROM sync_requests WHERE user_id = ? AND idem_key = ?", (user_id, idem))
        seen = cur.fetchone()
        if seen:
            conn.rollback()
            return jsonify(json.loads(seen["response"]))
        cur.execute("SELECT rev FROM sync_counters WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        rev = int(row["rev"]) if row else 0
        applied, skipped = [], []
        for change in clean:
            cur.execute("SELECT updated_at, device_id FROM sync_records WHERE user_id = ? AND kind = ? AND record_id = ?",
                        (user_id, change["kind"], change["record_id"]))
            existing = cur.fetchone()
            if existing and (change["kind"] in sync_protocol.APPEND_ONLY or not sync_protocol.wins(
                    (change["updated_at"], device_id), (existing["updated_at"], existing["device_id"]))):
                skipped.append(change["record_id"])
                continue
            rev += 1
            cur.execute("""
                INSERT INTO sync_records (user_id, kind, record_id, rev, updated_at, device_id, deleted, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, kind, record_id) DO UPDATE SET rev = excluded.rev,
                    updated_at = excluded.updated_at, device_id = excluded.device_id,
                    deleted = excluded.deleted, payload = excluded.payload
            """, (user_id, change["kind"], change["record_id"], rev, change["updated_at"], device_id,
                  1 if change["deleted"] else 0, json.dumps(change["payload"], separators=(",", ":"))))
            _apply_synced_side_effects(cur, user_id, change)
            applied.append(change["record_id"])
        cur.execute("""
            INSERT INTO sync_counters (user_id, rev) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET rev = excluded.rev
        """, (user_id, rev))
        response = {"ok": True, "applied": applied, "skipped": skipped, "rev": rev}
        cur.execute("INSERT INTO sync_requests (user_id, idem_key, response, created_at) VALUES (?, ?, ?, ?)",
                    (user_id, idem, json.dumps(response), _utcnow().strftime("%Y-%m-%d %H:%M:%S")))
        cutoff = (_utcnow() - timedelta(days=_IDEMPOTENCY_TTL_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
        cur.execute("DELETE FROM sync_requests WHERE user_id = ? AND created_at < ?", (user_id, cutoff))
        conn.commit()
        return jsonify(response)
    except Exception:
        conn.rollback()
        logger.exception("sync push failed")
        return jsonify({"error": "Sync failed on the server. Nothing was stored; retry later."}), 500
    finally:
        conn.close()


@app.route("/api/sync/pull", methods=["GET"])
@require_auth(allow_self_user_id=False)
def sync_pull():
    """Changes after ``since`` (a revision number), oldest first, one page at a time."""
    user_id = g.current_user["id"]
    try:
        since = max(0, int(request.args.get("since", 0)))
        limit = min(sync_protocol.MAX_PAGE, max(1, int(request.args.get("limit", sync_protocol.MAX_PAGE))))
    except (TypeError, ValueError):
        return jsonify({"error": "since and limit must be numbers."}), 400
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT kind, record_id, rev, updated_at, device_id, deleted, payload FROM sync_records
            WHERE user_id = ? AND rev > ? ORDER BY rev LIMIT ?
        """, (user_id, since, limit + 1)).fetchall()
    finally:
        conn.close()
    more = len(rows) > limit
    rows = rows[:limit]
    changes = [{"kind": r["kind"], "record_id": r["record_id"], "rev": r["rev"], "updated_at": r["updated_at"],
                "device_id": r["device_id"], "deleted": bool(r["deleted"]), "payload": json.loads(r["payload"])}
               for r in rows]
    return jsonify({"changes": changes, "next": changes[-1]["rev"] if changes else since, "has_more": more,
                    "protocol": sync_protocol.PROTOCOL_VERSION})


@app.route("/api/account/export", methods=["GET"])
@require_auth(allow_self_user_id=False)
def account_export():
    """Everything the server holds for the signed-in account, minus hashes and secrets."""
    user_id = g.current_user["id"]
    conn = get_db()
    try:
        user = dict(conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone() or {})
        for k in ("password_hash", "totp_secret"):
            user.pop(k, None)
        prefs = dict(conn.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user_id,)).fetchone() or {})
        for k in ("openai_api_key", "claude_api_key", "gemini_api_key"):
            if prefs.get(k):
                prefs[k] = "(stored, not exported)"
        commits = [dict(r) for r in conn.execute(
            "SELECT repo_name, commit_hash, commit_msg, files_count, status, committed_at FROM commit_activity "
            "WHERE user_id = ? ORDER BY id", (user_id,))]
        repos = [dict(r) for r in conn.execute(
            "SELECT * FROM watched_repositories WHERE user_id = ?", (user_id,))]
        records = [{"kind": r["kind"], "record_id": r["record_id"], "updated_at": r["updated_at"],
                    "deleted": bool(r["deleted"]), "payload": json.loads(r["payload"])}
                   for r in conn.execute("SELECT * FROM sync_records WHERE user_id = ? ORDER BY rev", (user_id,))]
    finally:
        conn.close()
    return jsonify({"exported_at": _utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "user": user, "preferences": prefs,
                    "commits": commits, "watched_repositories": repos, "synced_records": records})


@app.route("/api/account", methods=["DELETE"])
@require_auth(allow_self_user_id=False)
def account_delete():
    """Delete the signed-in account and all its data. Needs the current password."""
    user = g.current_user
    if user.get("session_impersonator_id"):
        return jsonify({"error": "An impersonation session cannot delete the account."}), 403
    if user.get("username") == DEFAULT_ADMIN_USER and DEFAULT_ADMIN_USER:
        return jsonify({"error": "The primary administrator account cannot be deleted."}), 400
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    try:
        row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not row or not verify_password(str(data.get("password") or ""), row["password_hash"]):
            return jsonify({"error": "Current password is incorrect."}), 403
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))   # every user table cascades
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True, "deleted": True})

# ── Home Web Dashboard ────────────────────────────────────────────────────────
LANDING_HTML = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>CommitMaster — Cloud Backend Server</title>
    <link href="https://fonts.googleapis.com/css2?family=Outfit:wght@400;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
    <style>
        :root {
            --bg: #0d1117;
            --card: #161b22;
            --border: #30363d;
            --accent: #2ea043;
            --accent-glow: rgba(46, 160, 67, 0.25);
            --text-primary: #f0f6fc;
            --text-secondary: #8b949e;
            --admin-color: #f0883e;
        }
        * { box-sizing: border-box; margin: 0; padding: 0; }
        body {
            font-family: 'Outfit', sans-serif;
            background-color: var(--bg);
            color: var(--text-primary);
            min-height: 100vh;
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            padding: 24px;
        }
        .container {
            max-width: 760px;
            width: 100%;
            background: var(--card);
            border: 1px solid var(--border);
            border-radius: 14px;
            padding: 36px;
            box-shadow: 0 16px 48px rgba(0,0,0,0.45);
        }
        .header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            margin-bottom: 24px;
            padding-bottom: 20px;
            border-bottom: 1px solid var(--border);
        }
        .title {
            display: flex;
            align-items: center;
            gap: 14px;
        }
        .logo {
            width: 44px;
            height: 44px;
            background: var(--accent);
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            font-weight: 700;
            font-size: 22px;
            color: #ffffff;
            box-shadow: 0 0 16px var(--accent-glow);
        }
        h1 { font-size: 24px; font-weight: 700; }
        .badge {
            display: inline-flex;
            align-items: center;
            gap: 6px;
            background: rgba(46, 160, 67, 0.15);
            color: #3fb950;
            border: 1px solid rgba(46, 160, 67, 0.3);
            border-radius: 20px;
            padding: 5px 12px;
            font-size: 13px;
            font-weight: 600;
        }
        .stats-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 16px;
            margin-bottom: 28px;
        }
        .stat-card {
            background: #0d1117;
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 18px;
            text-align: center;
        }
        .stat-val {
            font-size: 28px;
            font-weight: 700;
            color: var(--text-primary);
        }
        .stat-lbl {
            font-size: 12px;
            color: var(--text-secondary);
            margin-top: 4px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        .info-box {
            background: #0d1117;
            border: 1px solid var(--border);
            border-radius: 10px;
            padding: 20px;
            margin-bottom: 24px;
        }
        .info-box h2 {
            font-size: 16px;
            margin-bottom: 10px;
            color: var(--text-primary);
        }
        .info-box p {
            font-size: 14px;
            color: var(--text-secondary);
            line-height: 1.6;
            margin-bottom: 12px;
        }
        .code-block {
            background: #161b22;
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 12px 14px;
            font-family: 'JetBrains Mono', monospace;
            font-size: 13px;
            color: #58a6ff;
            word-break: break-all;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .footer {
            font-size: 13px;
            color: var(--text-secondary);
            text-align: center;
            margin-top: 10px;
        }
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <div class="title">
                <div class="logo">⬡</div>
                <div>
                    <h1>CommitMaster Server</h1>
                    <div style="font-size: 13px; color: var(--text-secondary);">Enterprise Central Backend API v3.0</div>
                </div>
            </div>
            <div class="badge">● Online & Ready</div>
        </div>

        <div class="stats-grid">
            <div class="stat-card">
                <div class="stat-val">{{ stats.total_users }}</div>
                <div class="stat-lbl">Registered Users</div>
            </div>
            <div class="stat-card">
                <div class="stat-val">{{ stats.total_commits }}</div>
                <div class="stat-lbl">Commits Synced</div>
            </div>
            <div class="stat-card">
                <div class="stat-val">{{ stats.total_admins }}</div>
                <div class="stat-lbl">Administrators</div>
            </div>
        </div>

        <div class="info-box">
            <h2>🔗 Connect Windows Desktop Apps to this Server</h2>
            <p>To use this server across all your Windows devices, copy this Server URL and set it in your CommitMaster desktop app:</p>
            <div class="code-block">
                <span>{{ server_url }}</span>
            </div>
            <p style="margin-top: 14px; font-size: 13px;">
                In the desktop app, click <strong>"⚙ Server Settings"</strong> on the Sign In screen, or paste into <code>config.json</code> under <code>"server_url"</code>.
            </p>
        </div>

        <div class="footer">
            CommitMaster Central API • Running on Python & Flask
        </div>
    </div>
</body>
</html>
"""

@app.route("/", methods=["GET"])
def home():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM users WHERE is_active = 1")
    total_users = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'")
    total_admins = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM commit_activity")
    total_commits = cur.fetchone()[0]
    conn.close()

    server_url = request.url_root.rstrip("/")
    return render_template_string(LANDING_HTML, stats={
        "total_users": total_users,
        "total_admins": total_admins,
        "total_commits": total_commits,
    }, server_url=server_url)

# ── Health & Diagnostics ──────────────────────────────────────────────────────
@app.route("/api/health", methods=["GET"])
def health():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        conn.close()

        return jsonify({
            "status": "ok",
            "version": "3.0",
            "service": "CommitMaster-Server",
            "environment": environment_name(),
            "timestamp": _utcnow().isoformat()
        })
    except Exception:
        return jsonify({"status": "error", "message": "Service unavailable."}), 500

# ── Authentication Endpoints ──────────────────────────────────────────────────
@app.route("/api/auth/check", methods=["POST"])
def auth_check():
    rate_key = f"chk:{request.remote_addr or 'unknown'}"
    allowed, retry_after = check_rate_limit(_check_attempts, rate_key, max_attempts=60, window_seconds=900)
    if not allowed:
        return jsonify({"error": f"Too many lookup attempts. Please try again in {retry_after} seconds."}), 429

    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    email = (data.get("email") or "").strip().lower()

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT username, email FROM users
        WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)
    """, (username, email))
    row = cur.fetchone()
    conn.close()

    if row:
        if row["username"].lower() == username.lower():
            return jsonify({"conflict": "username"})
        return jsonify({"conflict": "email"})
    return jsonify({"conflict": None})

@app.route("/api/auth/register", methods=["POST"])
def auth_register():
    rejected = reject_product_environment()
    if rejected:
        return rejected
    rate_key = f"reg:{request.remote_addr or 'unknown'}"
    allowed, retry_after = check_rate_limit(_register_attempts, rate_key, max_attempts=25, window_seconds=3600)
    if not allowed:
        return jsonify({"error": f"Too many registration attempts. Please try again in {retry_after} seconds."}), 429

    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username") or "").strip()
    email = (data.get("email") or "").strip().lower()
    full_name = (data.get("full_name") or "").strip()
    password = data.get("password") or ""
    avatar_color = data.get("avatar_color") or "#3fb950"

    if not username or not email or not password:
        return jsonify({"error": "Username, email, and password are required."}), 400
    if not _USERNAME_RE.match(username):
        return jsonify({"error": "Username must be 3-32 letters, digits, '.', '_' or '-'."}), 400
    if not _EMAIL_RE.match(email):
        return jsonify({"error": "Enter a valid email address."}), 400
    if len(password) < MIN_PASSWORD_LENGTH:
        return jsonify({"error": f"Password must be at least {MIN_PASSWORD_LENGTH} characters."}), 400
    if not isinstance(avatar_color, str) or not __import__("re").match(r"^#[0-9A-Fa-f]{6}$", avatar_color):
        avatar_color = "#3fb950"
    if not isinstance(full_name, str) or len(full_name) > 120:
        return jsonify({"error": "Full name is too long."}), 400

    if DEFAULT_ADMIN_USER and username.strip().lower() == DEFAULT_ADMIN_USER.lower():
        # Same answer as any taken name, so registration does not reveal who the administrator is.
        return jsonify({"error": f"Username '{username}' is already taken."}), 409

    # All client registrations are strictly standard users
    role = "user"

    conn = get_db()
    cur = conn.cursor()
    # Check duplicate
    cur.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,))
    if cur.fetchone():
        conn.close()
        return jsonify({"error": f"Username '{username}' is already taken."}), 409

    cur.execute("SELECT id FROM users WHERE LOWER(email) = LOWER(?)", (email,))
    if cur.fetchone():
        conn.close()
        return jsonify({"error": f"Email '{email}' is already registered."}), 409

    pw_hash = hash_password(password)
    try:
        cur.execute("""
            INSERT INTO users (username, email, full_name, password_hash, role, avatar_color)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (username, email, full_name, pw_hash, role, avatar_color))
        user_id = cur.lastrowid
        cur.execute("INSERT INTO user_preferences (user_id) VALUES (?)", (user_id,))

        # Save security questions if provided
        security_q1 = (data.get("security_q1") or "").strip()
        security_a1 = (data.get("security_a1") or "").strip().lower()
        security_q2 = (data.get("security_q2") or "").strip()
        security_a2 = (data.get("security_a2") or "").strip().lower()
        if security_q1 and security_a1 and security_q2 and security_a2:
            h1 = hash_password(security_a1)
            h2 = hash_password(security_a2)
            cur.execute("""
                INSERT INTO user_security_questions (user_id, question_1, answer_hash_1, question_2, answer_hash_2)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    question_1 = excluded.question_1,
                    answer_hash_1 = excluded.answer_hash_1,
                    question_2 = excluded.question_2,
                    answer_hash_2 = excluded.answer_hash_2,
                    updated_at = datetime('now')
            """, (user_id, security_q1, h1, security_q2, h2))

        token, _expires = insert_session(cur, user_id, scope="user")
        conn.commit()

        cur.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        user_dict = dict(cur.fetchone())
        user_dict.pop("password_hash", None)
        conn.close()

        return jsonify({"user": user_dict, "token": token}), 201
    except Exception as exc:
        conn.close()
        logger.error(f"Error in register: {exc}")
        return jsonify({"error": "Failed to create account. Please try again."}), 500

@app.route("/api/auth/save-security-questions", methods=["POST"])
@require_auth(allow_self_user_id=False)
def auth_save_security_questions():
    data = request.get_json(force=True, silent=True) or {}
    user_id = data.get("user_id")
    # Enforce tenant ownership: caller must match user_id or be an admin
    if g.current_user.get("role") != "admin" and g.current_user.get("id") != user_id:
        return jsonify({"error": "Forbidden: cannot configure security questions for another user."}), 403

    q1 = (data.get("question_1") or "").strip()
    h1 = (data.get("answer_hash_1") or "").strip()
    q2 = (data.get("question_2") or "").strip()
    h2 = (data.get("answer_hash_2") or "").strip()
    if not user_id or not q1 or not h1 or not q2 or not h2:
        return jsonify({"error": "Missing required fields"}), 400
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO user_security_questions (user_id, question_1, answer_hash_1, question_2, answer_hash_2)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            question_1 = excluded.question_1,
            answer_hash_1 = excluded.answer_hash_1,
            question_2 = excluded.question_2,
            answer_hash_2 = excluded.answer_hash_2,
            updated_at = datetime('now')
    """, (user_id, q1, h1, q2, h2))
    conn.commit()
    conn.close()
    return jsonify({"success": True})

@app.route("/api/auth/security-questions", methods=["POST"])
def auth_get_security_questions():
    data = request.get_json(force=True, silent=True) or {}
    ident = (data.get("username_or_email") or "").strip()
    if not ident:
        return jsonify({"found": False, "error": "Username or email is required."}), 400

    rate_key = f"sq:{request.remote_addr or 'unknown'}"
    allowed, retry_after = check_rate_limit(_questions_attempts, rate_key, max_attempts=20, window_seconds=900)
    if not allowed:
        return jsonify({"found": False, "error": f"Too many requests. Please try again in {retry_after} seconds."}), 429

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT u.id, u.username, sq.question_1, sq.question_2
        FROM users u
        JOIN user_security_questions sq ON u.id = sq.user_id
        WHERE LOWER(u.username) = LOWER(?) OR LOWER(u.email) = LOWER(?)
        LIMIT 1
    """, (ident, ident))
    row = cur.fetchone()
    conn.close()
    if row:
        return jsonify({
            "found": True,
            "user_id": row["id"],
            "username": row["username"],
            "question_1": row["question_1"],
            "question_2": row["question_2"]
        })
    record_rate_failure(_questions_attempts, rate_key)
    return jsonify({"found": False, "error": "No security questions registered for this account."}), 404

@app.route("/api/auth/reset-password", methods=["POST"])
def auth_reset_password():
    data = request.get_json(force=True, silent=True) or {}
    user_id = data.get("user_id")
    a1 = (data.get("answer_1") or "").strip().lower()
    a2 = (data.get("answer_2") or "").strip().lower()
    new_password = data.get("new_password") or ""

    if not user_id or not a1 or not a2 or not new_password:
        return jsonify({"error": "All fields are required."}), 400
    if len(new_password) < MIN_PASSWORD_LENGTH:
        return jsonify({"error": f"Password must be at least {MIN_PASSWORD_LENGTH} characters."}), 400

    rate_key = f"reset:{user_id}:{request.remote_addr or 'unknown'}"
    # Security answers are short, so the account also gets one budget shared by every address.
    account_key = f"reset-account:{user_id}"
    allowed, retry_after = check_rate_limit(_reset_failures, rate_key, max_attempts=5, window_seconds=900)
    if allowed:
        allowed, retry_after = check_rate_limit(_reset_failures, account_key, max_attempts=10, window_seconds=3600)
    if not allowed:
        return jsonify({"error": f"Too many failed security answer attempts. Password reset locked for {retry_after} seconds."}), 429

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT answer_hash_1, answer_hash_2 FROM user_security_questions WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if not row:
        conn.close()
        record_rate_failure(_reset_failures, rate_key)
        record_rate_failure(_reset_failures, account_key)
        return jsonify({"error": "No security questions found for user."}), 404

    if not verify_password(a1, row["answer_hash_1"]) or not verify_password(a2, row["answer_hash_2"]):
        conn.close()
        record_rate_failure(_reset_failures, rate_key)
        record_rate_failure(_reset_failures, account_key)
        return jsonify({"error": "Security question answers do not match."}), 401

    clear_rate_failures(_reset_failures, rate_key)
    clear_rate_failures(_reset_failures, account_key)
    new_hash = hash_password(new_password)
    cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
    # Security: Revoke all existing sessions on password recovery
    cur.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "Password updated successfully."})

@app.route("/api/auth/update-password", methods=["POST"])
@require_auth(allow_self_user_id=False)
def auth_update_password():
    """Legacy alias of /api/users/<id>/password with the same re-authentication rules.

    A bearer token alone must never be enough to change a password: the caller proves the
    current password, and the administrator account also needs its authenticator code.
    """
    data = request.get_json(force=True, silent=True) or {}
    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid user ID."}), 400
    actor = g.current_user
    privileged = actor.get("session_scope") == "admin" and not actor.get("session_impersonator_id")
    if not privileged and actor.get("id") != user_id:
        return jsonify({"error": "Forbidden: cannot update password for another user."}), 403
    return _password_change_response(user_id)

@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    rejected = reject_product_environment()
    if rejected:
        return rejected
    data = request.get_json(force=True, silent=True) or {}
    username_or_email = (data.get("username_or_email") or "").strip()
    password = data.get("password") or ""

    if not username_or_email or not password:
        return jsonify({"error": "Username/email and password required"}), 400

    rate_key = f"login:{username_or_email.lower()}:{request.remote_addr or 'unknown'}"
    # A second, per-account budget stops guessing spread across many addresses. It is
    # larger than the per-address budget so one noisy address cannot lock out the owner.
    account_key = f"login-account:{username_or_email.lower()}"
    allowed, retry_after = check_rate_limit(_login_failures, rate_key, max_attempts=5, window_seconds=900)
    if allowed:
        allowed, retry_after = check_rate_limit(_login_failures, account_key, max_attempts=20, window_seconds=900)
    if not allowed:
        return jsonify({"error": f"Too many failed login attempts. Try again in {retry_after} seconds."}), 429

    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM users
        WHERE (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)) AND is_active = 1
    """, (username_or_email, username_or_email))
    row = cur.fetchone()

    if not row or not verify_password(password, row["password_hash"]):
        conn.close()
        record_rate_failure(_login_failures, rate_key)
        record_rate_failure(_login_failures, account_key)
        return jsonify({"error": "Invalid credentials. Please try again."}), 401

    clear_rate_failures(_login_failures, rate_key)
    clear_rate_failures(_login_failures, account_key)

    user_id = row["id"]
    cur.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (user_id,))

    # Record daily usage session
    today = _utcnow().strftime("%Y-%m-%d")
    cur.execute("""
        INSERT INTO app_usage (user_id, date, sessions)
        VALUES (?, ?, 1)
        ON CONFLICT(user_id, date) DO UPDATE SET sessions = sessions + 1
    """, (user_id, today))

    # User-scoped session. An administrator account still receives no admin scope here.
    cur.execute("DELETE FROM sessions WHERE user_id = ? AND scope = 'user'", (user_id,))
    token, _expires = insert_session(cur, user_id, scope="user")
    conn.commit()

    user_dict = dict(row)
    user_dict.pop("password_hash", None)
    user_dict["role"] = "user"
    conn.close()

    return jsonify({"user": user_dict, "token": token, "scope": "user"})

@app.route("/api/auth/session", methods=["POST"])
def auth_session():
    data = request.get_json(force=True, silent=True) or {}
    action = data.get("action")
    conn = get_db()
    cur = conn.cursor()

    if action == "validate":
        token = data.get("token") or extract_auth_token() or ""
        cur.execute("""
            SELECT u.* FROM sessions s
            JOIN users u ON s.user_id = u.id
            WHERE s.token = ? AND s.expires_at > datetime('now') AND u.is_active = 1
        """, (token,))
        row = cur.fetchone()
        conn.close()
        if row:
            u_dict = sanitize_user(dict(row))
            return jsonify({"valid": True, "user": u_dict})
        return jsonify({"valid": False, "user": None})

    elif action == "create":
        # Disallow unauthenticated arbitrary minting of session tokens
        tok = extract_auth_token()
        caller = get_current_user_from_token(tok)
        raw_uid = data.get("user_id")
        if raw_uid is None and caller:
            raw_uid = caller.get("id")
        try:
            target_uid = int(raw_uid)
        except (TypeError, ValueError):
            conn.close()
            return jsonify({"error": "user_id is required."}), 400
        if caller and caller.get("session_scope") != "impersonation" and (
            caller.get("session_scope") == "admin" or caller.get("id") == target_uid):
            token, _expires = insert_session(cur, target_uid, scope="user")
            conn.commit()
            conn.close()
            return jsonify({"token": token, "scope": "user"})
        conn.close()
        return jsonify({"error": "Unauthorized: session creation requires authentication or login credentials."}), 401

    elif action == "revoke":
        tok = extract_auth_token()
        caller = get_current_user_from_token(tok)
        raw_uid = data.get("user_id")
        if raw_uid is None and caller:
            raw_uid = caller.get("id")
        try:
            target_uid = int(raw_uid)
        except (TypeError, ValueError):
            conn.close()
            return jsonify({"error": "user_id is required."}), 400
        if caller and (caller.get("role") == "admin" or caller.get("id") == target_uid):
            cur.execute("DELETE FROM sessions WHERE user_id = ?", (target_uid,))
            conn.commit()
            conn.close()
            return jsonify({"ok": True})
        conn.close()
        return jsonify({"error": "Unauthorized"}), 401

    conn.close()
    return jsonify({"error": "Unknown session action"}), 400

# ── User Profile & Preferences ────────────────────────────────────────────────
@app.route("/api/users/<int:user_id>", methods=["GET", "PUT"])
@require_auth(allow_self_user_id=True)
def user_detail(user_id):
    conn = get_db()
    cur = conn.cursor()

    if request.method == "GET":
        cur.execute("SELECT * FROM users WHERE id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return jsonify({"error": "User not found"}), 404
        u_dict = sanitize_user(dict(row))
        return jsonify({"user": u_dict})

    elif request.method == "PUT":
        data = request.get_json(force=True, silent=True) or {}
        if "role" in data or "is_active" in data:
            conn.close()
            return jsonify({"error": "Role and activation changes are refused on this endpoint."}), 403
        allowed = {"full_name", "email", "bio", "avatar_color", "avatar_image"}
        updates = {k: v for k, v in data.items() if k in allowed}
        if any(v is not None and not isinstance(v, str) for v in updates.values()):
            conn.close()
            return jsonify({"error": "Profile fields must be text."}), 400
        if "email" in updates:
            updates["email"] = (updates["email"] or "").strip().lower()
            if not _EMAIL_RE.match(updates["email"]):
                conn.close()
                return jsonify({"error": "Enter a valid email address."}), 400
        if updates:
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            try:
                cur.execute(f"UPDATE users SET {set_clause} WHERE id = ?",
                            (*updates.values(), user_id))
                conn.commit()
            except sqlite3.IntegrityError:
                conn.close()
                return jsonify({"error": "That email address is already in use."}), 409
        conn.close()
        return jsonify({"ok": True})

@app.route("/api/users/<int:user_id>/avatar", methods=["GET", "POST"])
@require_auth(allow_self_user_id=True)
def user_avatar(user_id):
    conn = get_db()
    cur = conn.cursor()
    if request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        avatar_data = data.get("avatar_image") or data.get("avatar_base64") or ""
        cur.execute("UPDATE users SET avatar_image = ? WHERE id = ?", (avatar_data, user_id))
        conn.commit()
        conn.close()
        return jsonify({"ok": True, "avatar_saved": bool(avatar_data)})
    else:
        cur.execute("SELECT avatar_image, avatar_color, username FROM users WHERE id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return jsonify({"error": "User not found"}), 404
        return jsonify({
            "user_id": user_id,
            "avatar_image": row["avatar_image"] or "",
            "avatar_color": row["avatar_color"] or "#3fb950",
            "username": row["username"],
        })

@app.route("/api/users/<int:user_id>/password", methods=["POST"])
@require_auth(allow_self_user_id=True)
def user_change_password(user_id):
    return _password_change_response(user_id)


def _password_change_response(user_id: int):
    """Shared password-change rules. Callers must already have authenticated g.current_user."""
    data = request.get_json(force=True, silent=True) or {}
    new_pw = data.get("new_password") or ""
    if not new_pw or len(new_pw) < MIN_PASSWORD_LENGTH:
        return jsonify({"error": f"New password required and must be at least {MIN_PASSWORD_LENGTH} characters."}), 400

    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT password_hash, role FROM users WHERE id = ?", (user_id,))
    u_row = cur.fetchone()
    if not u_row:
        conn.close()
        return jsonify({"error": "User not found"}), 404

    actor = g.current_user
    is_self = actor.get("id") == user_id
    privileged_reset = (actor.get("session_scope") == "admin"
                        and not actor.get("session_impersonator_id") and not is_self)

    if not privileged_reset:
        # Changing your own password always proves knowledge of the current one. A stolen or
        # unattended session must not be able to take over the
        # account, and omitting the field is a failure, not a bypass (SEC-03).
        cur_pw = data.get("current_password") or ""
        if not cur_pw:
            conn.close()
            return jsonify({"error": "Current password is required."}), 400
        if not verify_password(cur_pw, u_row["password_hash"]):
            write_audit(cur, actor.get("id"), "password_change_denied", user_id, "wrong current password")
            conn.commit()
            conn.close()
            return jsonify({"error": "Current password is incorrect."}), 401
        if (u_row["role"] or "") == "admin":
            # The administrator account is also protected by the authenticator code.
            from commitmaster.totp import verify_totp
            if not verify_totp(_totp_secret(), (data.get("totp_code") or "").strip()):
                write_audit(cur, actor.get("id"), "password_change_denied", user_id, "authenticator code rejected")
                conn.commit()
                conn.close()
                return jsonify({"error": "Authenticator code is required for the administrator account."}), 401

    pw_hash = hash_password(new_pw)
    cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (pw_hash, user_id))
    # Security: Invalidate all active sessions for this account
    cur.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    write_audit(cur, actor.get("id"), "password_reset_by_admin" if privileged_reset else "password_changed",
                user_id, "")
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

@app.route("/api/users/<int:user_id>/preferences", methods=["GET", "PUT"])
@require_auth(allow_self_user_id=True)
def user_preferences(user_id):
    conn = get_db()
    cur = conn.cursor()

    if request.method == "GET":
        cur.execute("SELECT * FROM user_preferences WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        if not row:
            return jsonify({"preferences": {}})
        prefs = dict(row)
        # Security: Decrypt stored value and mask AI API keys so secrets are never returned in plaintext
        for k in ("openai_api_key", "claude_api_key", "gemini_api_key"):
            val = prefs.get(k) or ""
            if val:
                val = _decrypt_token(val)
                if len(val) > 8:
                    prefs[k] = val[:3] + "..." + val[-4:]
                else:
                    prefs[k] = "***"
        return jsonify({"preferences": prefs})

    elif request.method == "PUT":
        data = request.get_json(force=True, silent=True) or {}
        allowed = {
            "watched_apps", "projects_dirs", "auto_commit", "skip_sensitive",
            "session_end_grace", "ai_base_url", "ai_model", "theme", "notifications",
            "accent_color", "font_family", "font_scale", "ui_density", "auto_push",
            "ask_before_push", "ai_provider", "openai_api_key", "claude_api_key",
            "gemini_api_key", "openai_model", "claude_model", "gemini_model",
            "reminder_interval_enabled", "reminder_interval_hours", "reminder_interval_minutes",
            "reminder_app_monitor_enabled", "reminder_only_if_dirty"
        }
        updates = {k: v for k, v in data.items() if k in allowed}
        # Do not overwrite stored keys if caller sent masked values back
        for k in ("openai_api_key", "claude_api_key", "gemini_api_key"):
            if k in updates:
                val_str = str(updates[k])
                if "..." in val_str or val_str == "***":
                    del updates[k]
                elif val_str:
                    # Encrypt AI keys at rest before writing to database
                    updates[k] = _encrypt_token(val_str)

        if updates:
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            cur.execute(f"UPDATE user_preferences SET {set_clause} WHERE user_id = ?",
                        (*updates.values(), user_id))
            conn.commit()
        conn.close()
        return jsonify({"ok": True})

# ── User Watched Repositories ─────────────────────────────────────────────────
@app.route("/api/users/<int:user_id>/watched-repos", methods=["GET", "POST"])
@require_auth(allow_self_user_id=True)
def user_watched_repos(user_id):
    conn = get_db()
    cur = conn.cursor()
    if request.method == "GET":
        cur.execute("""
            SELECT * FROM watched_repositories WHERE user_id = ? ORDER BY repo_name ASC
        """, (user_id,))
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return jsonify({"watched_repos": rows})
    elif request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        repo_name = (data.get("repo_name") or "").strip()
        repo_full_name = (data.get("repo_full_name") or "").strip() or repo_name
        if not repo_name:
            conn.close()
            return jsonify({"error": "repo_name required"}), 400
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
                local_path = CASE WHEN excluded.local_path != '' THEN excluded.local_path ELSE watched_repositories.local_path END,
                is_active_watch = excluded.is_active_watch
        """, (
            user_id, data.get("github_account_id"), repo_name, repo_full_name,
            data.get("clone_url", ""), data.get("ssh_url", ""), data.get("default_branch", "main"),
            data.get("local_path", ""), 1 if data.get("is_private") else 0,
            data.get("description", ""), int(data.get("is_active_watch", 1))
        ))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

@app.route("/api/users/<int:user_id>/watched-repos/<int:repo_id>", methods=["DELETE"])
@require_auth(allow_self_user_id=True)
def delete_user_watched_repo(user_id, repo_id):
    conn = get_db()
    conn.execute("DELETE FROM watched_repositories WHERE id = ? AND user_id = ?", (repo_id, user_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# ── Commit Activity & Logs ────────────────────────────────────────────────────
@app.route("/api/activity/commits", methods=["GET", "POST"])
@require_auth(allow_self_user_id=False)
def activity_commits():
    conn = get_db()
    cur = conn.cursor()

    if request.method == "POST":
        data = request.get_json(force=True, silent=True) or {}
        # Tenant isolation: ensure commit is recorded for caller unless admin specifies otherwise
        user_id = g.current_user["id"] if g.current_user.get("role") != "admin" else int(data.get("user_id") or g.current_user["id"])
        repo_path = data.get("repo_path") or ""
        repo_name = data.get("repo_name") or os.path.basename(repo_path.rstrip("/\\"))
        commit_msg = data.get("commit_msg") or ""
        commit_hash = data.get("commit_hash") or ""
        try:
            files_count = max(0, int(data.get("files_count", 0) or 0))
        except (TypeError, ValueError):
            conn.close()
            return jsonify({"error": "files_count must be a number."}), 400
        status = data.get("status") or "committed"

        cur.execute("""
            INSERT INTO commit_activity (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (user_id, repo_path, repo_name, commit_hash, commit_msg, files_count, status))

        if status == "committed":
            today = _utcnow().strftime("%Y-%m-%d")
            cur.execute("""
                INSERT INTO app_usage (user_id, date, sessions, commits_made)
                VALUES (?, ?, 0, 1)
                ON CONFLICT(user_id, date) DO UPDATE SET commits_made = commits_made + 1
            """, (user_id, today))
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

    elif request.method == "GET":
        limit = min(max(1, request.args.get("limit", default=100, type=int) or 100), 1000)
        # Non-admins can only see their own commits
        if g.current_user.get("role") != "admin":
            user_id = g.current_user["id"]
        else:
            user_id = request.args.get("user_id", type=int)

        if user_id:
            cur.execute("""
                SELECT ca.*, u.username, u.full_name, u.avatar_color
                FROM commit_activity ca
                JOIN users u ON ca.user_id = u.id
                WHERE ca.user_id = ?
                ORDER BY ca.committed_at DESC LIMIT ?
            """, (user_id, limit))
        else:
            cur.execute("""
                SELECT ca.*, u.username, u.full_name, u.avatar_color
                FROM commit_activity ca
                JOIN users u ON ca.user_id = u.id
                ORDER BY ca.committed_at DESC LIMIT ?
            """, (limit,))
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return jsonify({"activity": rows})

@app.route("/api/events", methods=["POST"])
@require_auth(allow_self_user_id=False)
def log_event():
    data = request.get_json(force=True, silent=True) or {}
    conn = get_db()
    user_id = g.current_user["id"] if g.current_user.get("role") != "admin" else (data.get("user_id") or g.current_user["id"])
    conn.execute("""
        INSERT INTO app_events (user_id, kind, repo_name, files, errors, security, warnings, detail)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        user_id,
        data.get("kind", "scan"),
        data.get("repo_name", ""),
        data.get("files", 0),
        data.get("errors", 0),
        data.get("security", 0),
        data.get("warnings", 0),
        (data.get("detail") or "")[:300]
    ))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})

# ── Metrics & Analytics ───────────────────────────────────────────────────────
@app.route("/api/metrics/timeseries", methods=["GET"])
@require_auth(allow_self_user_id=False)
def metrics_timeseries():
    days = request.args.get("days", default=30, type=int)
    # Non-admins can only query their own telemetry
    if g.current_user.get("role") != "admin":
        user_id = g.current_user["id"]
    else:
        user_id = request.args.get("user_id", type=int)

    today = _utcnow().date()
    dates = [(today - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]
    idx = {d: i for i, d in enumerate(dates)}
    names = ["sessions", "active_users", "commits", "files_committed", "pushes", "scans",
             "vulnerabilities", "errors", "warnings", "commit_failures", "push_failures", "ai_generations"]
    series = {n: [0] * len(dates) for n in names}
    since = dates[0]

    conn = get_db()
    if user_id:
        usage_query = "SELECT date, SUM(sessions) s, COUNT(DISTINCT user_id) u FROM app_usage WHERE date >= ? AND user_id = ? GROUP BY date"
        commit_query = "SELECT date(committed_at, 'localtime') d, COUNT(*) c, SUM(files_count) f FROM commit_activity WHERE status = 'committed' AND date(committed_at, 'localtime') >= ? AND user_id = ? GROUP BY d"
        event_query = "SELECT date(created_at, 'localtime') d, kind, COUNT(*) c, SUM(errors) e, SUM(security) s, SUM(warnings) w FROM app_events WHERE date(created_at, 'localtime') >= ? AND user_id = ? GROUP BY d, kind"
        args: tuple = (since, user_id)
    else:
        usage_query = "SELECT date, SUM(sessions) s, COUNT(DISTINCT user_id) u FROM app_usage WHERE date >= ? GROUP BY date"
        commit_query = "SELECT date(committed_at, 'localtime') d, COUNT(*) c, SUM(files_count) f FROM commit_activity WHERE status = 'committed' AND date(committed_at, 'localtime') >= ? GROUP BY d"
        event_query = "SELECT date(created_at, 'localtime') d, kind, COUNT(*) c, SUM(errors) e, SUM(security) s, SUM(warnings) w FROM app_events WHERE date(created_at, 'localtime') >= ? GROUP BY d, kind"
        args = (since,)

    for r in conn.execute(usage_query, args):
        if r["date"] in idx:
            series["sessions"][idx[r["date"]]] = r["s"] or 0
            series["active_users"][idx[r["date"]]] = r["u"] or 0

    for r in conn.execute(commit_query, args):
        if r["d"] in idx:
            series["commits"][idx[r["d"]]] = r["c"] or 0
            series["files_committed"][idx[r["d"]]] = r["f"] or 0

    kind_map = {"push_ok": "pushes", "scan": "scans", "commit_failed": "commit_failures",
                "push_failed": "push_failures", "ai_generate": "ai_generations"}
    for r in conn.execute(event_query, args):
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

    conn.close()
    return jsonify({"dates": dates, "series": series})

@app.route("/api/metrics/user-commits", methods=["GET"])
@require_auth(admin_only=True)
def metrics_user_commits():
    days = request.args.get("days", default=30, type=int)
    limit = request.args.get("limit", default=5, type=int)

    today = _utcnow().date()
    dates = [(today - timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days - 1, -1, -1)]
    idx = {d: i for i, d in enumerate(dates)}

    conn = get_db()
    rows = conn.execute("""
        SELECT u.username, date(ca.committed_at, 'localtime') d, COUNT(*) c
        FROM commit_activity ca JOIN users u ON u.id = ca.user_id
        WHERE ca.status = 'committed' AND date(ca.committed_at, 'localtime') >= ?
        GROUP BY u.id, d
    """, (dates[0],)).fetchall()
    conn.close()

    totals: Dict[str, int] = {}
    per_user: Dict[str, List[int]] = {}
    for r in rows:
        if r["d"] not in idx:
            continue
        per_user.setdefault(r["username"], [0] * len(dates))[idx[r["d"]]] = r["c"]
        totals[r["username"]] = totals.get(r["username"], 0) + r["c"]
    top = sorted(totals, key=totals.get, reverse=True)[:limit]
    return jsonify({"dates": dates, "series": {u: per_user[u] for u in top}})

@app.route("/api/events/security", methods=["GET"])
@require_auth(admin_only=True)
def events_security():
    limit = request.args.get("limit", default=8, type=int)
    conn = get_db()
    rows = conn.execute("""
        SELECT e.*, u.username FROM app_events e LEFT JOIN users u ON u.id = e.user_id
        WHERE e.kind = 'scan' AND (e.security > 0 OR e.errors > 0)
        ORDER BY e.created_at DESC LIMIT ?
    """, (limit,)).fetchall()
    conn.close()
    return jsonify({"events": [dict(r) for r in rows]})

@app.route("/api/usage/stats", methods=["GET"])
@require_auth(allow_self_user_id=False)
def usage_stats():
    days = request.args.get("days", default=30, type=int)
    if g.current_user.get("role") != "admin":
        user_id = g.current_user["id"]
    else:
        user_id = request.args.get("user_id", type=int)
    since = (_utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")

    conn = get_db()
    if user_id:
        rows = conn.execute("""
            SELECT date, SUM(sessions) as sessions, SUM(commits_made) as commits_made
            FROM app_usage WHERE user_id = ? AND date >= ?
            GROUP BY date ORDER BY date
        """, (user_id, since)).fetchall()
    else:
        rows = conn.execute("""
            SELECT date, SUM(sessions) as sessions, SUM(commits_made) as commits_made,
                   COUNT(DISTINCT user_id) as active_users
            FROM app_usage WHERE date >= ?
            GROUP BY date ORDER BY date
        """, (since,)).fetchall()
    conn.close()
    return jsonify({"stats": [dict(r) for r in rows]})

# ── Admin Endpoints ───────────────────────────────────────────────────────────
@app.route("/api/admin/users", methods=["GET"])
@require_auth(admin_only=True)
def admin_get_users():
    conn = get_db()
    rows = conn.execute("""
        SELECT u.*, 
               (SELECT COUNT(*) FROM commit_activity WHERE user_id = u.id) as total_commits
        FROM users u
        ORDER BY u.created_at DESC
    """).fetchall()
    conn.close()
    result = []
    for r in rows:
        d = _scrub_admin_view(r)
        if d:
            result.append(d)
    return jsonify({"users": result})

@app.route("/api/admin/users/<int:user_id>", methods=["PUT", "DELETE"])
@require_auth(admin_only=True)
def admin_user_ops(user_id):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT id, username, role FROM users WHERE id = ?", (user_id,))
    target = cur.fetchone()
    if not target:
        conn.close()
        return jsonify({"error": "User not found"}), 404

    target_uname = target["username"]

    if request.method == "PUT":
        data = request.get_json(force=True, silent=True) or {}
        # Enforce single admin policy
        if data.get("role") == "admin" and target_uname != DEFAULT_ADMIN_USER:
            conn.close()
            return jsonify({"error": f"Only '{DEFAULT_ADMIN_USER}' can hold administrator privileges."}), 400
        if target_uname == DEFAULT_ADMIN_USER and data.get("role") and data.get("role") != "admin":
            conn.close()
            return jsonify({"error": f"The primary administrator '{DEFAULT_ADMIN_USER}' cannot be demoted."}), 400

        allowed = {"role", "is_active", "full_name", "email", "bio", "avatar_color"}
        updates = {k: v for k, v in data.items() if k in allowed}
        if "is_active" in updates:
            updates["is_active"] = 1 if updates["is_active"] in (1, True, "1") else 0
            if not updates["is_active"] and target_uname == DEFAULT_ADMIN_USER:
                conn.close()
                return jsonify({"error": "The primary administrator account cannot be disabled."}), 400
        if updates:
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            cur.execute(f"UPDATE users SET {set_clause} WHERE id = ?", (*updates.values(), user_id))
            action = "edit_user"
            if "is_active" in updates:
                action = "enable_user" if updates["is_active"] else "disable_user"
                if not updates["is_active"]:      # enabling the account later must not revive these
                    cur.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            write_audit(cur, g.current_user["id"], action, user_id, ", ".join(sorted(updates)))
            conn.commit()
        conn.close()
        return jsonify({"ok": True})

    elif request.method == "DELETE":
        if target_uname == DEFAULT_ADMIN_USER:
            conn.close()
            return jsonify({"error": f"The primary administrator account '{DEFAULT_ADMIN_USER}' cannot be deleted."}), 400

        hard = request.args.get("hard", "false").lower() == "true"
        if hard:
            cur.execute("DELETE FROM users WHERE id = ?", (user_id,))
        else:
            cur.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
            cur.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        write_audit(cur, g.current_user["id"], "delete_user" if hard else "disable_user", None if hard else user_id,
                    f"account id {user_id}")
        conn.commit()
        conn.close()
        return jsonify({"ok": True})

@app.route("/api/admin/users/bulk-status", methods=["POST"])
@require_auth(admin_only=True)
def admin_bulk_user_status():
    data = request.get_json(force=True, silent=True) or {}
    raw_ids = data.get("user_ids", [])
    is_active = 1 if data.get("is_active", 1) else 0
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"error": "user_ids list required"}), 400

    conn = get_db()
    cur = conn.cursor()
    updated_count = 0
    for uid in raw_ids:
        try:
            uid_int = int(uid)
        except (ValueError, TypeError):
            continue
        # Protect caller and default admin from being disabled
        if uid_int == g.current_user["id"]:
            continue
        cur.execute("SELECT username FROM users WHERE id = ?", (uid_int,))
        row = cur.fetchone()
        if not row:
            continue
        if row["username"] == DEFAULT_ADMIN_USER and is_active == 0:
            continue
        cur.execute("UPDATE users SET is_active = ? WHERE id = ?", (is_active, uid_int))
        if not is_active:
            cur.execute("DELETE FROM sessions WHERE user_id = ?", (uid_int,))
        write_audit(cur, g.current_user["id"], "enable_user" if is_active else "disable_user", uid_int, "bulk")
        updated_count += 1
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "updated": updated_count})

@app.route("/api/admin/users/bulk-delete", methods=["POST"])
@require_auth(admin_only=True)
def admin_bulk_user_delete():
    data = request.get_json(force=True, silent=True) or {}
    raw_ids = data.get("user_ids", [])
    hard = bool(data.get("hard", True))
    if not isinstance(raw_ids, list) or not raw_ids:
        return jsonify({"error": "user_ids list required"}), 400

    conn = get_db()
    cur = conn.cursor()
    deleted_count = 0
    for uid in raw_ids:
        try:
            uid_int = int(uid)
        except (ValueError, TypeError):
            continue
        # Protect caller and default admin from deletion
        if uid_int == g.current_user["id"]:
            continue
        cur.execute("SELECT username FROM users WHERE id = ?", (uid_int,))
        row = cur.fetchone()
        if not row or row["username"] == DEFAULT_ADMIN_USER:
            continue
        if hard:
            cur.execute("DELETE FROM users WHERE id = ?", (uid_int,))
        else:
            cur.execute("UPDATE users SET is_active = 0 WHERE id = ?", (uid_int,))
            cur.execute("DELETE FROM sessions WHERE user_id = ?", (uid_int,))
        write_audit(cur, g.current_user["id"], "delete_user" if hard else "disable_user", None if hard else uid_int,
                    f"bulk, account id {uid_int}")
        deleted_count += 1
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "deleted": deleted_count})

@app.route("/api/admin/stats", methods=["GET"])
@require_auth(admin_only=True)
def admin_stats():
    conn = get_db()
    cur = conn.cursor()
    stats = {}

    cur.execute("SELECT COUNT(*) FROM users WHERE is_active = 1")
    stats["total_users"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'")
    stats["total_admins"] = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM commit_activity")
    stats["total_commits"] = cur.fetchone()[0]

    today = _utcnow().strftime("%Y-%m-%d")
    cur.execute("SELECT COUNT(DISTINCT user_id) FROM app_usage WHERE date = ?", (today,))
    stats["active_today"] = cur.fetchone()[0]

    cur.execute("""
        SELECT COUNT(*) FROM commit_activity
        WHERE committed_at >= datetime('now', '-7 days')
    """)
    stats["commits_this_week"] = cur.fetchone()[0]

    cur.execute("""
        SELECT u.username, COUNT(ca.id) as commits
        FROM users u LEFT JOIN commit_activity ca ON u.id = ca.user_id
        GROUP BY u.id ORDER BY commits DESC LIMIT 5
    """)
    stats["top_committers"] = [dict(r) for r in cur.fetchall()]
    conn.close()
    return jsonify({"stats": stats})

# ── System Settings ───────────────────────────────────────────────────────────
@app.route("/api/settings", methods=["GET", "POST"])
def system_settings_route():
    conn = get_db()
    cur = conn.cursor()

    if request.method == "GET":
        cur.execute("SELECT key, value FROM system_settings")
        all_settings = {row["key"]: row["value"] for row in cur.fetchall()}
        conn.close()

        # If admin is calling, return all settings
        tok = extract_auth_token()
        caller = get_current_user_from_token(tok)
        if caller and caller.get("role") == "admin":
            return jsonify({"settings": all_settings})

        # For unauthenticated or standard users, return only safe UI customization defaults
        PUBLIC_SAFE_KEYS = {"default_theme", "default_accent", "default_font_family", "default_pattern"}
        safe = {k: v for k, v in all_settings.items() if k in PUBLIC_SAFE_KEYS}
        return jsonify({"settings": safe})

    elif request.method == "POST":
        # Mutating system settings requires admin privileges
        tok = extract_auth_token()
        caller = get_current_user_from_token(tok)
        if not caller or caller.get("role") != "admin":
            conn.close()
            return jsonify({"error": "Forbidden: administrator privileges required to change system settings."}), 403

        data = request.get_json(force=True, silent=True) or {}
        key = data.get("key")
        value = data.get("value")
        now = _utcnow().strftime("%Y-%m-%d %H:%M:%S")

        if key:
            cur.execute("""
                INSERT INTO system_settings (key, value, updated_at, updated_by)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                    updated_at = excluded.updated_at, updated_by = excluded.updated_by
            """, (key, str(value), now, caller["id"]))
            write_audit(cur, caller["id"], "change_setting", None, str(key)[:100])
            conn.commit()
        conn.close()
        return jsonify({"ok": True})

def _scrub_admin_view(row: Any) -> Dict[str, Any]:
    data = sanitize_user(dict(row), is_admin_viewer=True) or {}
    for key in list(data):
        lowered = key.lower()
        if lowered in {"password", "password_hash", "github_token"} or lowered.endswith("_token") or lowered.endswith("_api_key") or lowered.endswith("_secret"):
            data.pop(key, None)
    return data


@app.route("/api/admin/login", methods=["POST"])
def admin_login():
    rejected = reject_product_environment()
    if rejected:
        return rejected
    data = request.get_json(force=True, silent=True) or {}
    username = (data.get("username_or_email") or "").strip()
    password = data.get("password") or ""
    code = (data.get("totp_code") or "").strip()
    if not username or not password or not code:
        return jsonify({"error": "Username, password, and authenticator code are required."}), 400
    from commitmaster.totp import verify_totp
    if not verify_totp(_totp_secret(), code):
        return jsonify({"error": "Authenticator code was not accepted."}), 401
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        SELECT * FROM users
        WHERE (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)) AND is_active = 1
    """, (username, username))
    row = cur.fetchone()
    if not row or not verify_password(password, row["password_hash"]) or row["role"] != "admin":
        conn.close()
        return jsonify({"error": "Admin authentication failed."}), 401
    if DEFAULT_ADMIN_USER and row["username"] != DEFAULT_ADMIN_USER:
        conn.close()
        return jsonify({"error": "This account is not the designated administrator."}), 403
    token, expires = insert_session(cur, row["id"], scope="admin", hours=8)
    write_audit(cur, row["id"], "admin_login", row["id"], "admin session issued")
    conn.commit()
    user = _scrub_admin_view(row)
    user["role"] = "admin"
    conn.close()
    return jsonify({"token": token, "scope": "admin", "expires_at": expires, "user": user})


@app.route("/api/admin/workspace-token", methods=["POST"])
@require_auth(admin_only=True)
def admin_workspace_token():
    conn = get_db()
    cur = conn.cursor()
    token, expires = insert_session(cur, g.current_user["id"], scope="user", hours=12)
    write_audit(cur, g.current_user["id"], "open_own_workspace", g.current_user["id"], "issued user-scoped workspace token")
    conn.commit()
    user = _scrub_admin_view(g.current_user)
    user["role"] = "user"
    conn.close()
    return jsonify({"token": token, "scope": "user", "expires_at": expires, "user": user, "read_only": False})


@app.route("/api/admin/impersonate", methods=["POST"])
@require_auth(admin_only=True)
def admin_impersonate():
    data = request.get_json(force=True, silent=True) or {}
    justification = (data.get("justification") or "").strip()
    if not data.get("confirm") or len(justification) < 12:
        return jsonify({"error": "Impersonation requires confirmation and a justification."}), 400
    try:
        target_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "user_id is required."}), 400
    read_only = True if data.get("read_only", True) else False
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (target_id,))
    target = cur.fetchone()
    if not target:
        conn.close()
        return jsonify({"error": "User not found."}), 404
    token, expires = insert_session(
        cur, target_id, scope="impersonation", read_only=1 if read_only else 0,
        impersonator_id=g.current_user["id"], justification=justification, hours=0.25,
    )
    write_audit(cur, g.current_user["id"], "impersonate", target_id, justification)
    conn.commit()
    user = _scrub_admin_view(target)
    user["role"] = "user"
    conn.close()
    return jsonify({
        "token": token,
        "scope": "impersonation",
        "expires_at": expires,
        "read_only": read_only,
        "user": user,
    })


@app.route("/api/admin/users/<int:user_id>/role", methods=["POST"])
@require_auth(admin_only=True)
def admin_set_role(user_id: int):
    data = request.get_json(force=True, silent=True) or {}
    role = data.get("role")
    if role not in ("user", "admin"):
        return jsonify({"error": "role must be user or admin."}), 400
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, username FROM users WHERE id = ?", (user_id,))
    target = cur.fetchone()
    if not target:
        conn.close()
        return jsonify({"error": "User not found."}), 404
    if role == "admin" and target["username"] != DEFAULT_ADMIN_USER:
        conn.close()
        return jsonify({"error": "Unauthorized role change was rejected."}), 403
    if target["username"] == DEFAULT_ADMIN_USER and role != "admin":
        conn.close()
        return jsonify({"error": "The designated administrator cannot be demoted here."}), 403
    cur.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
    write_audit(cur, g.current_user["id"], "set_role", user_id, role)
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "role": role})


# ── Database Migration / Seed Helper Endpoint ─────────────────────────────────
@app.route("/api/admin/migrate-seed", methods=["POST"])
def migrate_seed():
    """Seed data directly from a local CommitMaster database."""
    data = request.get_json(force=True, silent=True) or {}
    secret_key = data.get("secret_key")
    configured_secret = os.getenv("ADMIN_MIGRATION_SECRET", "").strip()

    tok = extract_auth_token()
    caller = get_current_user_from_token(tok)
    if not caller or caller.get("session_scope") != "admin":
        return jsonify({"error": "Unauthorized: migration requires an admin-scoped session."}), 403

    users = data.get("users", [])
    if any("password_hash" in u or "github_token" in u for u in users):
        return jsonify({"error": "Refusing to copy passwords or GitHub tokens into this database."}), 400
    conn = get_db()
    cur = conn.cursor()
    seeded_count = 0

    for u in users:
        try:
            placeholder = hash_password(secrets.token_urlsafe(24))
            cur.execute("""
                INSERT INTO users (username, email, full_name, password_hash, role, avatar_color, is_active)
                VALUES (?, ?, ?, ?, 'user', ?, ?)
                ON CONFLICT(username) DO UPDATE SET
                    email = excluded.email,
                    full_name = excluded.full_name,
                    avatar_color = excluded.avatar_color
            """, (
                u["username"], u["email"], u.get("full_name", ""),
                placeholder,
                u.get("avatar_color", "#3fb950"), u.get("is_active", 1)
            ))
            cur.execute("SELECT id FROM users WHERE username = ?", (u["username"],))
            row = cur.fetchone()
            if row:
                uid = row[0]
                cur.execute("INSERT OR IGNORE INTO user_preferences (user_id) VALUES (?)", (uid,))
                write_audit(cur, caller["id"], "migrate_profile", uid, "profile fields only")
            seeded_count += 1
        except Exception as e:
            logger.warning(f"Failed to seed user {u.get('username')}: {e}")

    conn.commit()
    conn.close()
    return jsonify({"ok": True, "seeded_users": seeded_count})

# ── Main Entrypoint ───────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="CommitMaster Cloud Backend Server v3.0")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"), help="Host IP to bind")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)), help="Port to listen on (default: 8000)")
    args, _ = parser.parse_known_args()

    port = args.port
    host = args.host

    print("=" * 60)
    print("CommitMaster Cloud Backend Server v3.0")
    print(f"Listening on http://{host}:{port}")
    print(f"Database: {DB_FILE}")
    print("=" * 60)
    app.run(host=host, port=port, debug=False)

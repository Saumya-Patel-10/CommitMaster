"""
Test bootstrap: runs BEFORE any commitmaster module is imported.

Tests use a throw-away data folder and server database, never the real ones. The ADMIN_*
values are a synthetic administrator for the cloud server; the desktop app has none.
"""
import os
import tempfile

_ROOT = os.path.join(tempfile.gettempdir(), "cm_test_data")
os.environ.setdefault("COMMITMASTER_DATA_DIR", _ROOT)
os.makedirs(_ROOT, exist_ok=True)
os.environ.setdefault("SERVER_DB_PATH", os.path.join(os.environ["COMMITMASTER_DATA_DIR"], "test_server.db"))
os.environ.setdefault("ADMIN_USERNAME", "test.admin@Admin_#")
os.environ.setdefault("ADMIN_EMAIL", "test.admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "Test-Admin-Pass-123!")
os.environ.setdefault("ADMIN_TOTP_SECRET", "JBSWY3DPEHPK3PXP")
os.environ.setdefault("APP_ENVIRONMENT", "production")

from commitmaster import database as _db  # noqa: E402

_db.init_db()

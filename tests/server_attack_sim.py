"""Simulated attacks against server.py with a throwaway database. No network, no real data."""
import os, sys, tempfile, importlib
repo = sys.argv[1]
tmp = tempfile.mkdtemp()
os.environ["SERVER_DB_PATH"] = os.path.join(tmp, "s.db")
os.environ["SERVER_ENCRYPTION_KEY"] = "x" * 44
for k in ("ADMIN_USERNAME", "ADMIN_PASSWORD", "RENDER", "DATABASE_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, repo)
import server
server.init_db()
c = server.app.test_client()
results = []
def check(name, vulnerable, detail=""):
    results.append((name, vulnerable, detail)); print(("VULNERABLE " if vulnerable else "blocked    ") + name, detail)

def reg(u, pw="Str0ng-pass-123", **kw):
    return c.post("/api/auth/register", json={"username": u, "email": f"{u}@example.com", "password": pw, **kw})

# 1. Weak password accepted at registration
r = reg("weakling", pw="a")
check("register accepts a 1-character password", r.status_code == 201, r.status_code)

# 2. Error detail leak on registration
r = c.post("/api/auth/register", json={"username": "x"*3, "email": "e@example.com", "password": "Str0ng-pass-123", "avatar_color": {"a": 1}})
check("register leaks internal exception text", r.status_code == 500 and "Failed to create account:" in (r.get_json() or {}).get("error", "") and len((r.get_json() or {}).get("error",""))>30, r.status_code)

# 3. Unbounded request body (avatar DoS)
alice = reg("alice").get_json(); atok = alice["token"]; aid = alice["user"]["id"]
big = "A" * (8 * 1024 * 1024)
r = c.post(f"/api/users/{aid}/avatar", json={"avatar_image": big}, headers={"Authorization": f"Bearer {atok}"})
check("8 MB avatar body accepted", r.status_code == 200, r.status_code)

# 4. Email change to another user's email crashes (500) instead of 409
bob = reg("bob").get_json(); btok = bob["token"]; bid = bob["user"]["id"]
r = c.put(f"/api/users/{bid}", json={"email": "alice@example.com"}, headers={"Authorization": f"Bearer {btok}"})
check("duplicate email update returns 500", r.status_code == 500, r.status_code)
r = c.put(f"/api/users/{bid}", json={"email": "not-an-email"}, headers={"Authorization": f"Bearer {btok}"})
check("invalid email format accepted on profile update", r.status_code == 200, r.status_code)

# 5. Bad numbers crash commit logging
r = c.post("/api/activity/commits", json={"files_count": "lots", "commit_msg": "x"}, headers={"Authorization": f"Bearer {btok}"})
check("non-numeric files_count returns 500", r.status_code == 500, r.status_code)

# 6. Distributed password guessing: rate limit is per username+IP only
victim = reg("victim").get_json()
blocked_at = None
for i in range(40):
    r = c.post("/api/auth/login", json={"username_or_email": "victim", "password": f"guess{i}"},
               environ_base={"REMOTE_ADDR": f"10.0.{i//250}.{i%250}"})
    if r.status_code == 429:
        blocked_at = i; break
check("40 guesses from rotating IPs never throttled", blocked_at is None, f"blocked_at={blocked_at}")

# 7. Security-answer brute force from rotating IPs
c.post("/api/auth/save-security-questions", json={"user_id": victim["user"]["id"], "question_1": "q1", "answer_hash_1": server.hash_password("blue"), "question_2": "q2", "answer_hash_2": server.hash_password("cat")}, headers={"Authorization": f"Bearer {victim['token']}"})
blocked_at = None
for i in range(30):
    r = c.post("/api/auth/reset-password", json={"user_id": victim["user"]["id"], "answer_1": f"a{i}", "answer_2": "b", "new_password": "Whatever-123"},
               environ_base={"REMOTE_ADDR": f"10.9.0.{i}"})
    if r.status_code == 429:
        blocked_at = i; break
check("30 security-answer guesses from rotating IPs never throttled", blocked_at is None, f"blocked_at={blocked_at}")

# 8. Cross-tenant access (expected blocked)
r = c.get(f"/api/users/{aid}", headers={"Authorization": f"Bearer {btok}"})
check("user B reads user A profile", r.status_code == 200, r.status_code)
r = c.get("/api/admin/users", headers={"Authorization": f"Bearer {btok}"})
check("user calls admin user list", r.status_code == 200, r.status_code)
r = c.post("/api/settings", json={"key": "default_theme", "value": "x"}, headers={"Authorization": f"Bearer {btok}"})
check("user changes system settings", r.status_code == 200, r.status_code)
r = c.post("/api/auth/session", json={"action": "create", "user_id": aid}, headers={"Authorization": f"Bearer {btok}"})
check("user B mints a session for user A", r.status_code == 200, r.status_code)
r = c.post("/api/auth/session", json={"action": "revoke", "user_id": aid}, headers={"Authorization": f"Bearer {btok}"})
check("user B revokes user A's sessions", r.status_code == 200, r.status_code)
r = c.get("/api/activity/commits?limit=-1", headers={"Authorization": f"Bearer {btok}"})
check("negative limit returns an error", r.status_code >= 500, r.status_code)
r = c.post("/api/admin/login", json={"username_or_email": "alice", "password": "Str0ng-pass-123", "totp_code": "000000"})
check("non-admin gets admin session", r.status_code == 200, r.status_code)

print("\nSUMMARY:", sum(1 for _, v, _ in results if v), "vulnerable of", len(results))

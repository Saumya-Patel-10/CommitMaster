# CommitMaster — Cloud Deployment & Multi-Device Architecture Guide

This guide explains how CommitMaster is architected for multi-device synchronization, how to deploy your central cloud backend so users can log in from any Windows computer, and how you manage users as the Administrator.

---

## 1. 🔍 Root Cause of the Issue on the Second Device

When you downloaded CommitMaster on your second device, two things happened:

1. **Local SQLite Storage vs Cloud Database**:
   - Previously, CommitMaster stored all accounts and session logs exclusively in a local SQLite file (`commitmaster.db`) on your first machine.
   - Because `*.db` is excluded by `.gitignore` (which is standard practice to avoid leaking local credentials into public git commits), the second device had a brand new, empty local database file. It had no access to the accounts created on your primary PC.
2. **Account Creation Bug (`check_user_exists`)**:
   - When you tried creating a new account on the second device, `login_window.py` called `db.check_user_exists(username, email)`, but `check_user_exists` had not been implemented in `commitmaster/database.py`.
   - This caused an unhandled `AttributeError`, causing account registration to fail on fresh installs.

---

## 2. 🛠️ What Was Fixed & Implemented

1. **Fixed Account Registration**:
   - Implemented `check_user_exists(username, email)` in `commitmaster/database.py`.
   - Added user validation and friendly in-app error feedback to `login_window.py`.
2. **Central Cloud Backend Server (`server.py`)**:
   - A complete REST API server built with Flask.
   - Endpoints for user registration, authentication, session tokens, activity logs, metrics timeseries, and administrative user management.
   - Includes a Web Status Dashboard at `http://your-server-url/`.
   - Stores data in **SQLite** only (path set by `SERVER_DB_PATH`). PostgreSQL / `DATABASE_URL` is **not** supported; if `DATABASE_URL` is set the server logs an error and ignores it.
   - ⚠️ **Data persistence:** the SQLite file must live on persistent storage. Render's **Free** plan has an ephemeral filesystem with no persistent disks, so every deploy or restart deletes all accounts. Use a paid instance with a persistent disk (see the commented block in `render.yaml`), or the Docker image with a volume mounted at `/data`, and run `backup_server_db.py` on a schedule.
3. **Dual-Mode Data Access Layer (`commitmaster/database.py`)**:
   - **Cloud Mode**: When `server_url` is configured in `config.json` or in the app UI, all login, signup, session, and activity calls seamlessly communicate with your central server via HTTPS.
   - **Local Mode**: When `server_url` is left empty or when working offline, the app operates against local `commitmaster.db`.
4. **Interactive In-App Server Settings**:
   - The Sign In window (`LoginWindow`) features a connection status badge (`🌐 Cloud: ...` or `💻 Local Offline Database`) and a **"⚙ Server Settings"** button.
   - Users can enter a Server URL, click **"🔌 Test Connection"**, and save changes on the fly.
5. **Database Migration Script (`migrate_to_server.py`)**:
   - Automatically migrates existing local accounts to your deployed cloud server.
6. **1-Click Cloud Deployment Configurations**:
   - `render.yaml` (Free Render Web Service blueprint)
   - `Dockerfile` (any container host; mount a volume at `/data`)
   - `Launch_Server.bat` (1-click local/home network server launcher)

---

## 3. 🚀 Deploying Your Central Backend Server

You can deploy the CommitMaster server in any of the following ways:

### Option A: Free Cloud Deployment on Render.com (Recommended — 2 Minutes)

Render provides free cloud web service hosting:

1. **Push your updated CommitMaster repository to GitHub**.
2. Go to **[Render.com](https://render.com)** and sign in with GitHub.
3. Click **New +** → **Blueprint** (or **Web Service**).
4. Select your **CommitMaster** repository.
   - Render will automatically detect `render.yaml`.
   - **Environment**: Python
   - **Build Command**: `pip install -r requirements-server.txt`
   - **Start Command**: `gunicorn server:app`
5. Click **Apply / Deploy**.
6. Render will generate a public HTTPS URL for your server:
   ```
   https://commitmaster-server-xxxx.onrender.com
   ```
7. Visit this URL in your web browser: you will see the **CommitMaster Server Web Dashboard** showing that the server is online.

---

### Option B: Self-Hosting Locally or on Your Home PC / VPS

If you want to run the server on your primary PC:
1. Double-click **`Launch_Server.bat`** (or run `python server.py`).
2. The server starts on `http://0.0.0.0:8000`.
3. To access from other devices on the same Wi-Fi / LAN, use your local IP address:
   ```
   http://192.168.1.xxx:8000
   ```
4. (Optional) Use a free Cloudflare Tunnel or ngrok to give it a public HTTPS URL:
   ```powershell
   ngrok http 8000
   ```

---

## 4. 📦 Migrating Existing Local Accounts to the Server

To push your existing user accounts from your local database to your deployed cloud server:

```powershell
# If using a cloud server:
python migrate_to_server.py --server https://your-commitmaster.onrender.com

# If running locally on port 8000:
python migrate_to_server.py
```

Output:
```
Target Server Online: CommitMaster Cloud Backend (v3.0)
Found user account(s) to migrate:
  • [USER] <a-username> (<their-email>)
SUCCESS: Successfully migrated user account(s)!
```

---

## 5. 💻 Connecting from Any Windows Device

### On Any Client Device:
1. Download or clone CommitMaster on the second Windows PC.
2. Run `pip install -r requirements.txt`.
3. Launch CommitMaster with `python app.py`. There is one app for everyone.
4. On the **Sign In** screen, look at the footer:
   - Click **"⚙ Server Settings"**.
   - Enter your Cloud Server URL: `https://your-commitmaster.onrender.com`.
   - Click **"🔌 Test Connection"** → Verify it shows `✔ Connected`.
   - Click **"💾 Save & Connect"**.
5. **Sign in** with your account credentials OR click **"Create one"** to register a new account.
6. The account is validated and stored on the central cloud server!

> [!TIP]
> **Pre-configuring for distributed users:**
> You can also put `"server_url": "https://your-commitmaster.onrender.com"` directly inside `config.json` before building the user executable (`CommitMaster-User.exe`). Build it as described in `README.md`.

---

## 6. Administrator access

The app has no administrator. Use the separate admin terminal:

```powershell
python admin_terminal.py --server https://your-server
```

It asks for the server administrator's password and authenticator code, and keeps the session in memory only. Set `ADMIN_USERNAME`, `ADMIN_EMAIL`, `ADMIN_PASSWORD` and `ADMIN_TOTP_SECRET` on the server host only. Without a server, `python admin_terminal.py` manages the accounts on this PC with its own username and password, which you choose the first time you run it.

---

## 7. Tests and packages

See [Build, test and install](docs/BUILD_AND_TEST.md).

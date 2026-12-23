> **Current release note:** This file contains historical notes from earlier iterations. The December 2026 build disables GridFS/full project snapshots and keeps MongoDB account-hash-only. For the accurate current feature list and limitations, read `RELEASE_STATUS.md`. The web session timeout defaults to 20 minutes.

# SEM Hosting Bot upgrade notes

## What changed

- Added a Uptime Monitor page to the panel and `/uptime` Telegram menu.
- Added per-account URL ownership, admin-side URL assignment to client accounts, pause/resume, manual checks, 30-day uptime summaries, response-time reporting, and per-monitor Telegram alert templates.
- Added safe public-URL validation to reject localhost/private-network targets.
- Added concurrent background HTTP checks with configurable worker count (`UPTIME_WORKERS`, default 8).
- Added MongoDB database health and `dbStats` usage metrics to the admin Uptime page.
- Added `/savebots` for Telegram admins and a matching panel admin action.
- `/savebots` stores changed bot files in GridFS incrementally using SHA-256 and creates a verified snapshot of the panel database, log files, and upload manifest. Historical file versions are retained.
- Improved recovery: full-hosting snapshots are preferred when restoring a lost database, newer account snapshots are merged, bot files are restored by manifest/path and checksum, and the cross-filesystem restore operation now copies to a same-filesystem temporary file before atomic replacement.
- Added background bot recovery after service restart (`AUTO_RECOVER_BOTS=1`).
- Added a MongoDB connection failure fallback when local persistent data is already available.
- Added `.env.example`, environment variable documentation, and removed references to test scripts that were not present in the uploaded repository.

## Required Render configuration

1. Keep the web service on a paid always-on plan (the supplied blueprint uses `starter`). Render Free services sleep and have ephemeral storage.
2. Keep the persistent disk mounted at `/opt/render/project/src/data` and keep `DATA_DIR=data`.
3. Keep exactly one service instance and one Gunicorn worker. The current bot process manager is local to that single service.
4. Set `MONGODB_URI` to your MongoDB Atlas connection string and `MONGODB_DATABASE=gx_hosting`.
5. Keep `AUTO_RECOVER_BOTS=1` and set `TELEGRAM_BOT_TOKEN`.
6. After deploying, send `/savebots` from the owner/admin Telegram account. Confirm the success reply before relying on the MongoDB backup.
7. Add a test URL using `/uptime` and confirm a first check and a Telegram outage/recovery notification.

## Important limits

- MongoDB `dbStats` reports database data/storage/index usage. Atlas cluster plan quota is provider-specific and is not reliably exposed by this command.
- Uptime checks run inside this hosting service. They cannot monitor the service during its own restart/outage; use an independent external monitor for that requirement.
- Auto-recovery restarts bots after a service restart, but a restart/deploy can still cause a short interruption.
- Uploaded Python bot code is executed with the hosting service account's privileges. This repository does not sandbox client code or enforce per-bot CPU/RAM limits. Do not expose it to untrusted clients until each bot is isolated in its own container/OS security boundary and resource limits are enforced.
- A full end-to-end Render/MongoDB/Telegram deployment test must be performed in your own staging service; this workspace has no access to your production secrets or Render account.


## MongoDB Health Center update

- Added a dedicated admin-only sidebar page at `/admin/mongodb`.
- Added an admin-only JSON health endpoint at `/admin/api/mongodb-health`.
- Health checks execute a real MongoDB `ping` and report ping latency, server version, MongoDB process uptime, current/available connections, database data/storage/index size, collection/document counts, resident memory, and GridFS backup file count/size.
- The page refreshes every 30 seconds and includes a manual Check Now action.
- No MongoDB URI, credentials, hostname, or topology details are sent to the browser.
- Database size is not represented as Atlas quota/free disk; Atlas plan quota remains available in the Atlas console only.


## Premium hosting controls

- Added browser-based editing for supported UTF-8 text files up to 1 MB. Saving a running bot automatically restarts it.
- Added per-bot Render-style environment variable management using a private `.env` file; changes restart running bots.
- Added public GitHub repository import through the upload page. Imported projects follow the existing setup and admin approval flow.
- Added Telegram `/uptime BOT_ID`, `/setvar`, `/replacefile`, `/deletefile`, `/deletebot`, `/pending`, `/approve`, and `/reject` commands. Approval/rejection updates are sent to linked Telegram accounts.
- Changed scheduled and mutation-triggered MongoDB backups to verified full-hosting snapshots. Bot files (including hidden `.env` and metadata files) are saved incrementally by SHA-256; logs and the SQLite database are included in each full snapshot.
- Dependency installation is skipped when a bot's `requirements.txt` content has not changed, reducing repeated pip work on restart.

## Operational notes

- MongoDB backup stores per-bot `.env` files, which may contain API keys and tokens. Restrict MongoDB access and never share the connection string.
- A persistent Render disk mounted at `data/` remains the recommended primary storage. MongoDB is the recovery layer for lost/ephemeral filesystems.
- GitHub import supports public HTTPS repositories only. Private-repository authentication, webhook-triggered updates, and in-place Git pulls are not part of this version.
- The panel still runs uploaded bot code with the service account's permissions and does not enforce per-bot CPU/RAM quotas. One Gunicorn worker and one Render instance remain mandatory.
- The workspace cannot test live Render, Telegram, GitHub, or MongoDB credentials. Perform a staging deployment before moving production bots.

## Premium dashboard and Telegram management polish

- Refined the dashboard using the existing dark navy + cyan/blue theme; no theme switch or palette replacement was introduced.
- Added a responsive hosting overview hero, quick GitHub deployment action, clearer deployment section, deployment search, and status filters.
- Improved deployment cards and spacing for desktop and mobile layouts, including a reduced-motion accessibility fallback.
- Added `/manage` in Telegram: choose a deployment from inline buttons, then start/stop/restart it, inspect status and uptime, view recent logs, and list files. User ownership is checked on every callback; pending/rejected deployments cannot be started by users.
- Existing text commands remain available (`/status`, `/startbot`, `/stopbot`, `/restartbot`, `/setvar`, `/replacefile`, `/deletefile`, `/deletebot`, `/pending`, `/approve`, `/reject`, `/savebots`).
- Python files passed `py_compile` and all Jinja templates parsed successfully in the build workspace. This is not a live Render/Telegram integration test.


## 3.0 SEM Hosting Pro

- Added manually reviewed premium requests, subscription expiry and one-bot quota for normal users.
- Added owner-wide project file inspection with bounded text preview and masked secret files.
- Added MongoDB `hosting_users` mirror for usernames and password hashes (no plaintext passwords).
- Added per-bot virtual environments and serialized dependency installation; failed installs block process launch.
- Added per-user/global storage caps and ZIP expansion/file-count limits.
- Added admin server health summary and Telegram `/premium` and `/support` commands.
- Render blueprint now matches the stated Free plan and omits Persistent Disk; this is not a 24/7 production configuration.


## 3.1 hotfix
- Dependency installer now checks both the project root and the selected entry-point folder for requirements.txt. This fixes ZIP uploads where main.py and requirements.txt are inside the same nested project directory. The bot is still launched with its dedicated virtualenv interpreter.


## V3.2 reliability and panel refresh

- Added a server-enforced absolute 20-minute login session and a live dashboard countdown.
- Moved web-panel start/restart dependency installation out of the request/response path to avoid browser fetch timeouts while pip runs.
- Fixed SQLite row access in the dependency installer: `sqlite3.Row` supports indexed/key access but does not implement `dict.get()`. The old `.get()` call could raise during bot startup and surface as a generic network error.
- Improved dashboard API response handling so HTML/error responses and expired sessions are explained instead of being reported as a generic network error.
- Updated login/register visuals, password visibility controls, password strength feedback, and confirmation validation.
- Moved Telegram bot start/restart operations to worker threads so dependency installation does not block the Telegram update event loop.


## December 2026 stability patch

- Web login sessions now use a **60-minute inactivity timeout** (each authenticated request refreshes the window); the secure permanent-cookie lifetime is also 60 minutes.
- MongoDB restore is optional at startup. Invalid Atlas credentials or a temporary MongoDB outage are logged and no longer crash Gunicorn during `import app`.
- MongoDB remains account-hash-only; GridFS/full project snapshots are disabled. User passwords are stored as Werkzeug password hashes.
- Gunicorn request timeout is 120 seconds.
- GitHub project recovery remains source-repository based and sequential with a 30-second gap between restores.

Important deployment limits:
- A public GitHub repository is required by the current GitHub deploy/recovery flow. Private repositories need a GitHub token integration, which is not included in this build.
- The current process runner is Python-focused. PHP/Go/JavaScript/Java require language-specific build/runtime orchestration and matching system runtimes; this patch does not claim those runtimes are implemented.
- Render Free services can sleep when idle and do not provide durable local storage. For continuously running hosted bots and durable uploaded ZIP projects, use an always-on plan plus a persistent disk or external object storage. GitHub-backed projects can be recloned, but secrets in `.env` are not committed to GitHub and must be configured again.


## Final package correction
- Session timeout default and Render blueprint set to 20 minutes, as requested.
- `/savebots` now reports account-hash synchronization accurately and no longer claims to save project files to MongoDB.
- See `RELEASE_STATUS.md` for an explicit included/pending feature audit.

# 『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆

A Flask panel for uploading and running Python chat bots, built to match the
layout and behaviour of `gxserverx.onrender.com`: same routes, same JSON
contracts, same flash strings, same cyber-cyan UI, same on-disk layout.

Bots are ordinary Python processes. **There is no sandbox.** Anything you upload
runs with the panel's own privileges, so only give accounts to people you trust.

---

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate

pip install -r requirements.txt

cp .env.example .env
# edit .env: set FLASK_SECRET_KEY and ADMIN_PASSWORD

python -m flask --app app create-admin     # create your first admin login
python -m flask --app app run --debug
```

Open <http://127.0.0.1:5000>. Register a normal account, or sign in with the
admin you just created.

### Verify it

```bash
python -m compileall -q .
```

This checks Python syntax. Before using real client bots, run a staging
end-to-end test on the same Render plan and MongoDB configuration as production.

---

## Configuration

All settings are environment variables (`.env` is read at startup).

| Variable | Default | Meaning |
|---|---|---|
| `FLASK_SECRET_KEY` | random per boot | Session signing key. **Must be set in production** or every restart logs everyone out. |
| `ADMIN_PASSWORD` | empty | Password for the `/admin` gate. Empty means the gate is disabled for non-admin roles. |
| `DATA_DIR` | `data` | Root for uploads, logs and the SQLite file. |
| `MAX_UPLOAD_MB` | `20` | Compressed upload size cap. |
| `MAX_EXTRACTED_MB` | `100` | Maximum expanded ZIP size. |
| `MAX_USER_BOTS` | `1` | Premium user's bot quota. |
| `MAX_USER_STORAGE_MB` | `50` | Per-user project storage cap. |
| `MAX_TOTAL_STORAGE_MB` | `500` | Total project storage cap across the service. |
| `MAX_LOG_MB` | `5` | A bot's log is rotated to `.1` once it passes this size. |
| `MONITOR_INTERVAL` | `3` | Seconds between child-process liveness checks. |
| `COOKIE_SECURE` | `0` | Set to `1` when served over HTTPS. |
| `INHERIT_ENV` | `0` | `1` lets bots inherit the panel's environment instead of a clean one. |
| `TELEGRAM_BOT_TOKEN` | empty | Optional Telegram control bot token from @BotFather. |
| `MONGODB_URI` | empty | MongoDB Atlas connection string for the `hosting_users` account-hash mirror only. Project files are not stored in MongoDB. |
| `MONGODB_DATABASE` | `gx_hosting` | MongoDB database used for backup storage and metrics. |
| `BACKUP_INTERVAL_SECONDS` | `300` | Full hosting snapshot interval. |
| `AUTO_RECOVER_BOTS` | `1` | Restart bots that were running before a service restart. |
| `AUTO_RESTART_BOTS` | `1` | Retry non-zero bot crashes with a bounded crash-loop limit. |
| `MAX_UPTIME_MONITORS_PER_USER` | `20` | Maximum uptime URLs per account. |
| `UPTIME_WORKERS` | `8` | Concurrent background HTTP checks (bounded to 2–16). |

---

## Routes

Public

| Route | Methods | Purpose |
|---|---|---|
| `/ping` | GET | `{"status":"ok"}` |
| `/login` | GET, POST | Fails with `Invalid username or password.` |
| `/register` | GET, POST | Fails with `Username already taken.` |
| `/logout` | GET | Clears the session |

Signed in

| Route | Methods | Purpose |
|---|---|---|
| `/` | GET | Dashboard: counts, bot cards, live console |
| `/upload` | GET, POST | multipart field `file`, `.py` or `.zip` |
| `/my_files` | GET | Per-bot folders, file tree, entry-point badge |
| `/setup/<id>` | GET, POST | POST field `file` selects the entry point |
| `/start/<id>` | POST | `{"ok":true,"pid":2542}` |
| `/stop/<id>` | POST | `{"ok":true}` |
| `/restart/<id>` | POST | `{"ok":true,"pid":2544,"restarts":1}` |
| `/delete/<id>` | POST | `{"ok":true}` |
| `/status/<id>` | GET | `{ok,status,pid,restarts,uptime}` for polling |
| `/logs/<id>` | GET | Log view + stdin form |
| `/logs_raw/<id>` | GET | `text/plain`, polled every 3s |
| `/download_file/<id>/<path>` | GET | Attachment download |
| `/delete_file/<id>/<path>` | POST | Refuses to delete the entry point |
| `/edit_file/<id>/<path>` | GET, POST | Edit supported text/source files; saves and restarts a running bot |
| `/variables/<id>` | GET, POST | Per-bot `.env` editor, similar to Render environment variables |
| `/deploy_github` | GET, POST | Clone a public GitHub repository into a new bot deployment |
| `/send_input/<id>` | POST | Writes a line to the bot's stdin |

Admin

| Route | Methods | Purpose |
|---|---|---|
| `/admin` | GET | Password gate (`/admin/panel` redirect when already unlocked) |
| `/admin/access` | POST | Field `password` |
| `/admin/panel` | GET | Users + all bots |
| `/admin/lock` | GET | Drops the unlock for this session |
| `/admin/create_user` | POST | `username`, `password`, `role` |
| `/admin/approve_bot/<id>` | POST | Moves a bot out of `pending` |
| `/admin/reject_bot/<id>` | POST | Sets `rejected` and stops it |
| `/admin/stop_bot/<id>` | POST | Force stop |
| `/admin/delete_bot/<id>` | POST | Delete bot + files |
| `/admin/ban_user/<id>` | POST | Toggle ban (stops their bots) |
| `/admin/delete_user/<id>` | POST | Delete user, bots and files |

---

## How a bot runs

1. **Upload** — a `.py` is stored as-is; a `.zip` is validated member by member
   (no `..`, no absolute paths, no `.pth`/`sitecustomize.py`) and extracted
   into `data/uploads/user_<id>/<UID>/`. A zip that wraps everything in one
   folder is flattened.
2. **Entry point** — `main.py`, `bot.py`, `app.py`, `run.py`, `start.py` or
   `__main__.py` is picked automatically; otherwise the single `.py` file is
   used, otherwise the user chooses at `/setup/<id>`.
3. **Approval** — a normal account's bot sits in `pending` until an admin
   approves it. Admins' own bots skip the queue.
4. **Start** — the panel writes `_sc_launcher_<entry>.py` next to the code. The
   launcher loads `.env`, puts the entry's directory on `sys.path` (so sibling
   imports work), and runs the entry with `runpy`. `requirements.txt` is
   installed with `pip` first if present.
5. **Supervision** — the child starts in its own process group. Stop sends
   `SIGTERM` to the group, then `SIGKILL` after 8 s. A background thread polls
   every `MONITOR_INTERVAL` seconds, records the exit code, and flips the row to
   `stopped` if the process died on its own.

Log header written at each start:

```
==================================================
  START  2026-11-25 19:28:35 UTC
  FILE   /opt/render/project/src/data/uploads/user_39/HOST-ZY97S-2026-N9DX/probe_bot.py
  [AUTO-INSTALL enabled]
==================================================
```

### Disk layout

```
data/
├── panel.db
├── logs/
│   └── bot_42.log
└── uploads/
    └── user_39/
        └── HOST-ZY97S-2026-N9DX/
            ├── bot.py
            ├── _sc_launcher_bot.py
            └── requirements.txt
```

Bot ids are `HOST-<5 alnum>-<year>-<4 alnum>`, matching the original panel.

---

## Security model

Deliberate fixes compared with the panel this was modelled on:

- **Ownership on every id route.** `require_bot()` resolves
  `WHERE id = ? AND user_id = ?`. Another account's bot returns `404`, not
  `403`, so ids cannot be probed. The original leaked a recursive listing of
  every user's directory through `/logs/<id>`; that cannot happen here.
- **Path traversal blocked.** Client-supplied paths go through
  `safe_relpath()` and a `realpath` containment check.
- **Zip bombs/layout attacks** rejected before extraction.
- **Open redirects closed.** `request.referrer` is only honoured for this host;
  login's `next` must be a relative path.
- **Admin password** compared with `hmac.compare_digest`.
- **Escalation closed.** `POST /setup/<id>` no longer clears the approval gate.
- Uploaded bots get a minimal environment unless `INHERIT_ENV=1`.
- Non-zero bot crashes can auto-restart with backoff, capped at three attempts within 15 minutes before the bot is marked failed. Clean exit code 0 is not auto-restarted.
- Each bot now receives a private Python virtual environment. Dependency installation runs inside that environment; a failed install blocks launch and leaves the failure in the bot log. Recreating a virtual environment invalidates the old requirements hash marker.

Still true, and you should know it:

- Bots run as the panel user with full filesystem and network access. Use a
  container, a dedicated Unix user, and a resource limit (cgroup / `ulimit`) if
  you host for anyone but yourself.
- The "Security: Safe" badge is a bytecode-free keyword scan, not an audit.
- No CSRF tokens on POST forms. `SameSite=Lax` blocks cross-site form posts but
  is not a substitute for tokens if you expose this publicly.

---

## Deployment

**One process only.** The running-process table lives in memory, so gunicorn
must run a single worker:

```
gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 240
```

`Procfile` and `render.yaml` already encode this. Do not scale past one
instance, and do not add `--workers 2`, or half your requests will not see the
bots the other half started. To scale for real, move supervision out of the web
tier (systemd unit per bot, or a supervisor process with a shared control socket).

The supplied Render blueprint currently targets Free and has no Persistent Disk. MongoDB stores account hashes only; it is not a project-file backup. For production, use an always-on paid instance and mount a Persistent Disk at `data/` or configure external object storage. Threads are safe for SQLite because every write goes through a lock and WAL is enabled.

---

## Known gaps vs. the original

- The original's admin page was never observed (the admin password was not
  recovered), so `/admin/panel`'s layout is an approximation; the route names
  and behaviours are matched.
- `/admin/access` with a wrong password redirects to the gate here, whereas the
  original redirected to `/`.
- Rename and mkdir actions are not included yet. Text-file editing is now available
  for supported source/config formats up to 1 MB.
- ZIP extraction, `requirements.txt` install and `.env` loading follow the
  header the original printed (`[AUTO-INSTALL enabled]`) but were never
  observed end-to-end.


## 『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 additions

- Normal accounts require manually approved premium access and are limited to one bot; admin-role accounts bypass the quota. Bootstrap the real owner with `flask --app app create-admin` using the reserved `OWNER_USERNAME`; public registration cannot claim that username. An existing account can be promoted from the admin panel after the trusted admin gate is unlocked. Premium expiry suspends running bots without deleting their project files.
- Users can submit premium requests from `/premium`; admins review them in the admin panel.
- Uploads have configurable per-account and global storage quotas, ZIP expanded-size/file-count limits, and admin inspection of every project's file list, sizes, timestamps and bounded text previews. `.env` and private-key files are not previewed. The static code scan is heuristic only.
- Account username and Werkzeug password hash are mirrored to MongoDB collection `hosting_users` when `MONGODB_URI` is configured. Plaintext passwords are never saved. The local SQLite database remains the runtime source of truth; MongoDB is a mirror/backup, not a live database replacement.
- Public hosting remains unsafe for arbitrary untrusted Python unless a real container/OS sandbox and resource limits are added. A venv isolates dependencies, not filesystem/network privileges.

## Telegram control bot

Set `TELEGRAM_BOT_TOKEN` in the hosting environment. Sign in to the web panel, open `/telegram/link`, then send `/link CODE` to the Telegram bot within 10 minutes. The linked Telegram chat can list bots, upload `.py`/`.zip` files, inspect status/files/logs, set environment variables, check a bot's uptime, and start/stop/restart only the bots owned by that panel account. Approval and rejection events are also sent to the linked Telegram chat. Unlink with `/unlink`.

Telegram commands: `/bots`, `/upload`, `/premium`, `/support`, `/status BOT_ID`, `/uptime BOT_ID`, `/startbot BOT_ID`, `/stopbot BOT_ID`, `/restartbot BOT_ID`, `/logs BOT_ID`, `/files BOT_ID`, `/getfile BOT_ID relative/path.py`, `/setvar BOT_ID KEY VALUE`, `/replacefile BOT_ID relative/path`, `/deletefile BOT_ID relative/path`, `/deletebot BOT_ID`, `/pending`, `/approve BOT_ID`, and `/reject BOT_ID` (admin only).

The Telegram bot runs in the same web-service process. Use one Gunicorn worker. This does not provide a strong sandbox: uploaded Python code runs with the service account's privileges. Public hosting of untrusted code requires real container/OS isolation and resource limits. MongoDB full-hosting snapshots include the panel database, bot files (including per-bot `.env` files), and logs. Configure `MONGODB_URI` for recovery across ephemeral redeploys. Render Free instances sleep and have ephemeral filesystems, so they are not suitable for persistent 24/7 bot hosting. MongoDB snapshots can recover project files, but they do not keep bot processes alive during service spin-down. Use an always-on paid instance plus persistent storage for production.


## Telegram bot login and setup

Set these environment variables on Render:

- `TELEGRAM_BOT_TOKEN` — Telegram bot token from BotFather.
- `PANEL_URL` — `https://drama-x-god-hosting.onrender.com/`
- `WELCOME_VIDEO_URL` — direct URL to the welcome video (optional).
- `UPDATES_URL` — Telegram updates channel URL (optional).
- `SUPPORT_URL` — Telegram support group URL (optional).
- `OWNER_USERNAME` — `Drama_God7`.
- `OWNER_ID` — `9282845729`.

In Telegram, `/start` displays Login and Sign Up. Both use the same account database as the website panel. A successful Telegram login links that Telegram chat to the matching panel account. `/pannel` (or `/panel`) sends the panel URL with an Open Panel button.

For account security, the bot attempts to delete the password message after processing it. Telegram message deletion is best-effort; do not use a password that you share with other services.

## Uptime monitoring and MongoDB backups

- Open **Uptime Monitor** in the panel or send `/uptime` to the Telegram bot.
- Add public HTTP/HTTPS URLs, pause/resume checks, run a manual check, view 30-day uptime and average response time, and customize outage/recovery alert templates.
- Alert template variables: `{status_emoji}`, `{name}`, `{url}`, `{status}`, `{code}`, `{response_time}`, `{checked_at}`, `{error}`, `{uptime}`.
- Private/local IP addresses and localhost URLs are rejected by the monitor.
- The admin panel shows MongoDB database data/storage/index usage and connection health. MongoDB `dbStats` does not expose the Atlas plan quota; check the provider console for the actual cluster quota.
- Admins can run `/savebots` in Telegram or use the admin button in the panel. In this release it syncs account credential hashes to MongoDB only; it does not back up project files or logs.
- On boot, GitHub-backed projects may be recloned from their saved public source URL and bots that were running before a restart are started again when `AUTO_RECOVER_BOTS=1`. ZIP-only projects require persistent storage or a separate backup solution.

### Always-on deployment notes

The included blueprint is set to Render Free to match the currently stated account plan. Free instances can spin down and have no Persistent Disk, so this is suitable only for development/testing, not 24/7 public hosting. For production, select an always-on paid plan and mount a Persistent Disk at `data/`. Keep one instance and one Gunicorn worker because process supervision is local to that service. Auto-recovery helps after restarts, but no single service can guarantee zero downtime during deploys, host maintenance, or outages.

Set `MONGODB_URI` and `MONGODB_DATABASE` in Render environment variables. MongoDB is an account-hash mirror only; use persistent disk or external object storage for project files.


## New deployment tools

- **Online file editor:** open My Files and use the pencil action. Supported text files up to 1 MB can be edited in the browser. Saving a running bot automatically restarts it.
- **Environment variables:** use Environment on a bot card to manage its private `.env` values. Saving restarts a running bot. Telegram supports `/setvar BOT_ID KEY VALUE`, `/replacefile BOT_ID relative/path`, `/deletefile BOT_ID relative/path`, `/deletebot BOT_ID`, `/pending`, `/approve BOT_ID`, and `/reject BOT_ID` (admin only).
- **GitHub import:** Upload Bot → Connect Repository. Public GitHub repositories are cloned from their default branch and enter the normal admin approval flow. Private repository authentication and automatic webhook redeploys are not included.
- **Bot uptime:** `/uptime BOT_ID` reports the current bot process uptime; `/uptime` without an ID continues to open website uptime monitoring.
- **Backups:** the MongoDB worker creates full hosting snapshots on its interval and after successful panel mutations. The file layer skips unchanged file content to reduce repeated uploads.

Only use the editor, environment settings, and GitHub import for code you trust. Hosted bot code executes with the panel service account's permissions.


## Premium dashboard controls (v2.1)

The dashboard keeps the existing dark navy and cyan/blue visual theme and adds a responsive hosting overview, deployment search, and status filters. Telegram users can use `/manage` to open an inline deployment control menu for start/stop/restart, status and uptime, recent logs, and file listing. Ownership is checked for each deployment action. Existing commands and admin approval flow remain available.

Before production use, test the upgrade on a staging Render service with a verified MongoDB backup. A syntax/template check is not a substitute for a live deployment test.


## 『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 V3.2 operational notes

- Panel logins use a sliding 20-minute inactivity session. The dashboard displays a live countdown; the server rejects expired sessions even if a browser timer is bypassed.
- Bot starts and restarts are queued in background threads. Dependency installation no longer occupies the browser's start-button request; use the deployment logs to follow installation and startup errors.
- Render is configured as a single web instance and a single Gunicorn worker because this version supervises child bot processes in the web process. Do not scale horizontally without moving process supervision into a dedicated worker/service.
- Render Free instances can sleep and have ephemeral local filesystems. This deployment is not a durable 24/7 hosting guarantee; use persistent storage and an always-on plan for production data and uptime.
- Python virtual environments isolate package dependencies, not operating-system privileges. Running arbitrary public uploads on the same host is not a secure multi-tenant sandbox. Production hosting needs per-deployment containers or equivalent OS-level isolation, resource limits, and restricted networking.
- A start request returning “preparation started” means dependency setup is running, not that the uploaded bot is already online. Wait for the status badge/logs to report the final result.


## Account-only MongoDB and GitHub recovery update

- MongoDB now stores only account metadata and Werkzeug password hashes in `hosting_users`; it no longer receives GridFS archives or bot source files.
- Existing GridFS backup collections are not automatically deleted. Review and remove legacy `hosting_backups.files` / `hosting_backups.chunks` data manually in Atlas only after confirming you no longer need those backups.
- GitHub repository deploys save their public repository URL on the bot record. ZIP uploads can also specify an optional public GitHub recovery repository URL.
- On worker restart, missing bot folders with saved GitHub URLs are cloned sequentially, with a 30-second pause between projects.
- The existing My Files page already supports deleting individual project files; entry-point files are protected from deletion.
- Important Render limitation: a Free Web Service sleeps after inactivity and has ephemeral filesystem storage. Code cannot reliably disable this. A paid always-on service and persistent disk are required for dependable continuous uptime and for SQLite bot metadata to survive redeploys.
- Current bot execution engine still launches Python entry points only. PHP, Node.js and Go runtime support is not included in this update.


## Session and recovery notes

The panel session expires after 20 minutes of inactivity. MongoDB is an optional account-hash mirror and cannot prevent the web app from starting if Atlas authentication fails. Project files are not stored in MongoDB/GridFS. For durable project files on Render, configure persistent storage or use the GitHub source recovery flow.

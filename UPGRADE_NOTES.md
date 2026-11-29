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

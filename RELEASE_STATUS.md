# DRAMA HOSTING release status

## Included in this package
- Sliding web-panel inactivity logout defaults to 20 minutes (`SESSION_TIMEOUT_MINUTES` can override it).
- Server-side session expiry enforcement and dashboard countdown.
- Passwords stored as Werkzeug password hashes.
- MongoDB account-hash mirror only; GridFS and MongoDB project-file snapshots are disabled.
- MongoDB restore is optional at startup; Atlas auth/outage does not intentionally crash Gunicorn import.
- Public GitHub repository import and saved source URL for source-based recovery.
- Serialized recovery queue with 30-second spacing (see `app.py`).
- Python bot upload/runtime, per-bot virtual environments, dependency installation, process monitoring, logs and restart controls.
- Uptime monitoring, basic premium controls, admin panel, one configured force-join channel, welcome message and DRΛMA branding in primary UI.
- `/savebots` messaging corrected: it syncs account hashes only and no longer falsely claims bot files/logs are backed up to MongoDB.

## Still incomplete / deployment-dependent
- PHP, Go, Node.js and Java runtime/build support is not implemented; runner remains Python-focused.
- ZIP uploads are supported, but source backup/recovery is not equivalent to a durable object-storage backup.
- Private GitHub repositories/token auth and webhooks are not implemented.
- Multiple required channels/groups with independent join links are not implemented; current force-join is one configured channel.
- `big=True` Telegram reaction is not implemented; Telegram reaction API/library compatibility needs explicit handling.
- Per-file deletion from a versioned backup is not implemented. Existing delete-file operation deletes a live project file, not a backup version.
- True container/OS isolation and per-bot CPU/RAM quotas are not implemented.
- Uptime monitor runs within this service and cannot report while the service itself is down.
- Render Free can sleep and has ephemeral filesystem; always-on hosting requires a suitable paid service and persistent disk/external storage. Do not rely on app-level keepalive pings.

## Required production checks
- Configure `MONGODB_URI` and `MONGODB_DATABASE` in Render. Use a least-privilege Atlas database user and correct URL-encoded password.
- Configure Telegram token and owner/admin settings securely.
- Use one Render instance and one Gunicorn worker while the process manager remains in-process.
- Test in staging before moving production bots. This ZIP has not been live-tested against your Render, Atlas, Telegram or GitHub accounts.

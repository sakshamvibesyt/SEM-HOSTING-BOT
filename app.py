"""
GX Bot Hosting — a Discord/Telegram bot hosting panel.

Routes are grouped the same way the panel exposes them:

  public     /login /register /logout /ping
  user       / /upload /my_files
  bot api    /start|stop|restart|delete/<id>       (JSON)
  bot files  /setup /logs /logs_raw /download_file /delete_file /send_input
  admin      /admin /admin/access /admin/create_user /admin/approve_bot/...

Every bot route resolves the bot with ``require_bot()``, which scopes the
lookup to the logged-in account. That is the single chokepoint that keeps one
user from addressing another user's bot.
"""

from __future__ import annotations

import atexit
import os
import re
import platform
import time
import threading
import secrets
import subprocess
import tempfile
import shutil
from datetime import timedelta
from functools import wraps
from typing import Any, Callable

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

import botmanager
import db
import backup
import uptime_monitor

load_dotenv()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = os.path.join(BASE_DIR, os.environ.get("DATA_DIR", "data"))
os.makedirs(DATA_DIR, exist_ok=True)
# MongoDB is an optional account-hash mirror, never a boot dependency.
# Authentication/network failures must not prevent the panel from starting.
try:
    backup.restore_if_needed(DATA_DIR)
except Exception:
    import logging
    logging.getLogger("drama.startup").exception(
        "MongoDB account restore unavailable; continuing with local database"
    )
try:
    backup.restore_assets_if_missing(DATA_DIR)
except Exception:
    import logging
    logging.getLogger("drama.startup").exception("Optional asset restore failed")


def _stable_secret_key() -> str:
    configured = os.environ.get("FLASK_SECRET_KEY", "").strip()
    if configured:
        return configured
    key_path = os.path.join(DATA_DIR, "flask_secret.key")
    try:
        with open(key_path, "r", encoding="utf-8") as handle:
            key = handle.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(48)
    temp_path = key_path + ".tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        handle.write(key)
    os.replace(temp_path, key_path)
    return key


app = Flask(__name__, template_folder="templates", static_folder=None)
app.secret_key = _stable_secret_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=max(5, int(os.environ.get("SESSION_TIMEOUT_MINUTES", "20")))),
    MAX_CONTENT_LENGTH=int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024,
)

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")

# Bot dependency installation can take several minutes. Never hold the
# dashboard's HTTP request open while pip runs: queue lifecycle work in a
# background thread and let the dashboard poll /status/<id>.
_START_JOBS: set[int] = set()
_START_JOBS_LOCK = threading.RLock()
SESSION_SECONDS = max(5, int(os.environ.get("SESSION_TIMEOUT_MINUTES", "20"))) * 60

db.init(os.path.join(DATA_DIR, "panel.db"))
db.init_telegram_tables()
try:
    backup.sync_accounts_to_mongo()
except Exception:
    app.logger.warning("MongoDB account mirror unavailable; local account DB remains active", exc_info=True)
botmanager.configure(
    data_dir=DATA_DIR,
    max_upload_mb=int(os.environ.get("MAX_UPLOAD_MB", "20")),
    max_log_mb=int(os.environ.get("MAX_LOG_MB", "5")),
    monitor_interval=int(os.environ.get("MONITOR_INTERVAL", "3")),
    inherit_env=os.environ.get("INHERIT_ENV", "0") == "1",
)
# A previous worker's children may still be alive and can no longer be
# supervised, so clear those rows before the dashboard can show them as running.
_recover_bot_ids = botmanager.reconcile_on_boot()
botmanager.start_monitor()


def _restore_github_projects_then_recover(bot_ids):
    """Restore missing project folders one repository at a time, with a 30s gap."""
    import time as _time
    pending = []
    for bot_id in bot_ids:
        bot = db.get_bot(int(bot_id))
        if not bot:
            continue
        root = botmanager.bot_root(bot)
        repo_url = (bot["github_backup_url"] or "").strip() if "github_backup_url" in bot.keys() else ""
        if os.path.isdir(root) and any(os.scandir(root)):
            continue
        if repo_url and re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}/?", repo_url):
            pending.append((bot, repo_url.rstrip("/")))
    for index, (bot, repo_url) in enumerate(pending):
        root = botmanager.bot_root(bot)
        try:
            os.makedirs(os.path.dirname(root), exist_ok=True)
            result = subprocess.run(["git", "clone", "--depth", "1", "--", repo_url, root], capture_output=True, text=True, timeout=240)
            if result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "git clone failed")[-500:])
            shutil.rmtree(os.path.join(root, ".git"), ignore_errors=True)
            with open(os.path.join(root, ".source_repo"), "w", encoding="utf-8") as f:
                f.write(repo_url + "\n")
            app.logger.info("Restored project %s from its saved GitHub source", bot["id"])
        except Exception:
            app.logger.exception("GitHub recovery failed for project %s", bot["id"])
            db.set_bot_status(int(bot["id"]), "failed")
        if index < len(pending) - 1:
            _time.sleep(30)
    if os.environ.get("AUTO_RECOVER_BOTS", "1") == "1":
        botmanager.start_recovery(bot_ids)

if os.environ.get("AUTO_RECOVER_BOTS", "1") == "1":
    threading.Thread(target=_restore_github_projects_then_recover, args=(_recover_bot_ids,), name="github-restore-queue", daemon=True).start()
backup.start(DATA_DIR)
uptime_monitor.start()
atexit.register(backup.stop)
atexit.register(uptime_monitor.stop)
atexit.register(botmanager.shutdown)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")


@app.after_request
def _schedule_persistent_backup(response):
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and response.status_code < 400:
        backup.request_backup()
    return response


# --------------------------------------------------------------------- auth


def current_user() -> Any | None:
    uid = session.get("uid")
    if not uid:
        return None
    # Sliding inactivity timeout: each authenticated request refreshes the
    # Sliding 20-minute inactivity window. Authenticated requests refresh it.
    expires_at = session.get("expires_at")
    if not expires_at or time.time() >= float(expires_at):
        session.clear()
        return None
    session["expires_at"] = int(time.time()) + SESSION_SECONDS
    session.permanent = True
    user = db.get_user(int(uid))
    if user is None or user["is_banned"]:
        session.clear()
        return None
    return user


# Paths that answer with JSON instead of an HTML redirect. Keeping this list
# explicit means an unauthenticated POST to /upload still gets a normal page.
JSON_PREFIXES = (
    "/start/",
    "/stop/",
    "/restart/",
    "/delete/",
    "/send_input/",
    "/logs_raw/",
    "/status/",
)


def wants_json() -> bool:
    return request.path.startswith(JSON_PREFIXES)


def safe_referrer(fallback: str) -> str:
    """Return the Referer only when it points at this host.

    A raw ``request.referrer`` is attacker-controlled and would otherwise turn
    these POST handlers into open redirects.
    """
    ref = request.referrer
    if not ref:
        return fallback
    from urllib.parse import urlparse

    host = urlparse(ref).netloc
    if host and host == request.host:
        return ref
    return fallback


def _next_target() -> str:
    """Only honour a relative ``next`` path; never redirect off-site."""
    nxt = request.args.get("next") or request.form.get("next") or ""
    # A leading "//" or a backslash lets a browser resolve the value as a
    # protocol-relative URL, so both are refused.
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return url_for("dashboard")


def login_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any):
        if current_user() is None:
            if wants_json():
                return jsonify(ok=False, msg="Login required."), 401
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def require_bot(bot_id: int) -> Any:
    """Fetch a bot owned by the current user, or abort 404.

    Anonymous callers and callers who pass someone else's id get the same 404
    so bot ids cannot be probed.
    """
    user = current_user()
    if user is None:
        abort(401)
    bot = db.get_bot(bot_id, user["id"])
    if bot is None:
        abort(404)
    return bot


def admin_unlocked() -> bool:
    user = current_user()
    if user is None:
        return False
    if db.is_owner_account(int(user["id"])):
        return True
    return bool(session.get("admin_unlocked"))


def admin_required(view: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(view)
    def wrapped(*args: Any, **kwargs: Any):
        if current_user() is None:
            return redirect(url_for("admin_gate"))
        if not admin_unlocked():
            if request.path != url_for("admin_gate"):
                flash("Admin access required.", "error")
                return redirect(url_for("admin_gate"))
            return redirect(url_for("admin_gate"))
        return view(*args, **kwargs)

    return wrapped


@app.context_processor
def inject_globals() -> dict[str, Any]:
    user = current_user()
    return {
        "current_user": user,
        "avatar_letter": (user["username"][0].upper() if user else "?"),
        "is_admin": admin_unlocked() if user else False,
        "panel_name": os.environ.get("PANEL_NAME", "『 𝐃𝐑Λ𝐌Λ 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆"),
        "panel_tagline": os.environ.get("PANEL_TAGLINE", "PREMIUM BOT HOSTING"),
        "support_url": os.environ.get("SUPPORT_URL", "https://t.me/+XinwhTorHMQ5MjJh"),
        "updates_url": os.environ.get("UPDATES_URL", "https://t.me/DramaxAbout"),
        "owner_url": "https://t.me/Drama_God7",
        "session_expires_at": session.get("expires_at"),
    }


# ------------------------------------------------------------------ filters


@app.template_filter("human_size")
def _human_size(value: int | None) -> str:
    return botmanager.human_size(int(value or 0))


@app.template_filter("uptime")
def _uptime(bot: Any) -> str:
    return botmanager.format_uptime(botmanager.uptime_seconds(bot))


@app.template_filter("status_class")
def _status_class(status: str) -> str:
    return {
        "running": "badge-running",
        "starting": "badge-pending",
        "stopped": "badge-stopped",
        "pending": "badge-pending",
        "setup": "badge-setup",
        "rejected": "badge-rejected",
        "failed": "badge-rejected",
    }.get(status, "badge-stopped")


# ------------------------------------------------------------------ public


@app.get("/ping")
def ping():
    return jsonify(status="ok")


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user() is not None:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = db.verify_user(username, password)
        if user is None:
            flash("Invalid username or password.", "error")
            return redirect(url_for("login"))
        session.clear()
        session["uid"] = user["id"]
        session["expires_at"] = int(time.time()) + SESSION_SECONDS
        session.permanent = True
        flash(f"Welcome back, {user['username']}!", "success")
        return redirect(_next_target())

    return render_template("login.html")


@app.route("/register", methods=["GET", "POST"])
def register():
    if current_user() is not None:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm_password = request.form.get("confirm_password") or ""

        if not USERNAME_RE.match(username):
            flash("Username must be 3-32 characters (letters, numbers, . _ -).", "error")
            return redirect(url_for("register"))
        reserved_owner = (os.environ.get("OWNER_USERNAME") or "Drama_God7").strip().lstrip("@").casefold()
        if username.casefold() == reserved_owner:
            flash("This username is reserved for the hosting owner. Contact support.", "error")
            return redirect(url_for("register"))
        if len(password) < 8:
            flash("Password must be at least 8 characters.", "error")
            return redirect(url_for("register"))
        if password != confirm_password:
            flash("Passwords do not match.", "error")
            return redirect(url_for("register"))
        if db.get_user_by_name(username) is not None:
            flash("Username already taken.", "error")
            return redirect(url_for("register"))

        user_id = db.create_user(username, password)
        if not user_id:
            flash("Could not create the account. Try another username.", "error")
            return redirect(url_for("register"))

        try:
            backup.sync_accounts_to_mongo()
        except Exception:
            app.logger.exception("MongoDB account mirror sync failed after registration")
        session.clear()
        session["uid"] = user_id
        session["expires_at"] = int(time.time()) + SESSION_SECONDS
        session.permanent = True
        flash(f"Welcome back, {username}!", "success")
        return redirect(url_for("dashboard"))

    return render_template("register.html")


@app.get("/logout")
def logout():
    expired = request.args.get("expired") == "1"
    session.clear()
    if expired:
        flash("Your 20-minute session has ended. Please sign in again.", "warning")
    return redirect(url_for("login"))


# ------------------------------------------------------------------ errors


@app.errorhandler(401)
def _401(_exc):
    if request.path.startswith(("/start/", "/stop/", "/restart/", "/delete/", "/send_input/", "/status/", "/logs_raw/")):
        return jsonify(ok=False, msg="Your 20-minute session expired. Please sign in again."), 401
    return redirect(url_for("login"))


@app.errorhandler(403)
def _403(_exc):
    if request.accept_mimetypes.best == "application/json":
        return jsonify(ok=False, msg="Forbidden."), 403
    return render_template("error.html", code=403, message="You do not have access to that."), 403


@app.errorhandler(404)
def _404(_exc):
    if request.path.startswith(("/start/", "/stop/", "/restart/", "/delete/", "/send_input/", "/logs_raw/")):
        return jsonify(ok=False, msg="Not found."), 404
    return render_template("error.html", code=404, message="That page does not exist."), 404


@app.errorhandler(413)
def _413(_exc):
    flash(f"File too large (max {app.config['MAX_CONTENT_LENGTH'] // (1024 * 1024)} MB).", "error")
    return redirect(url_for("upload"))


@app.errorhandler(500)
def _500(_exc):
    return render_template("error.html", code=500, message="Something went wrong on our side."), 500


# ------------------------------------------------------------------- panel


@app.get("/")
@login_required
def dashboard():
    user = current_user()
    bots = db.list_bots(user["id"])
    counts = db.stats(user["id"])
    cards = []
    for bot in bots:
        security, findings = botmanager.scan_security(bot)
        cards.append({"bot": bot, "security": security, "findings": findings})
    return render_template("dashboard.html", bots=bots, cards=cards, counts=counts)


@app.route("/upload", methods=["GET", "POST"])
@login_required
def upload():
    user = current_user()
    if not db.is_owner_account(int(user["id"])) and not db.has_active_premium(int(user["id"])):
        flash("Premium is required to host a bot. Submit a premium request first.", "warning")
        return redirect(url_for("premium_page"))
    if not db.is_owner_account(int(user["id"])) and db.stats(int(user["id"]))["total"] >= int(os.environ.get("MAX_USER_BOTS", "1")):
        flash("Your plan allows one hosted bot. Delete the existing bot before adding another.", "warning")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        file = request.files.get("file")
        backup_repo_url = (request.form.get("github_backup_url") or "").strip()
        if backup_repo_url and not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}(?:\.git)?/?", backup_repo_url):
            flash("GitHub backup must be a public repository URL.", "error")
            return redirect(url_for("upload"))
        if file is None or not file.filename:
            flash("No file selected.", "error")
            return redirect(url_for("upload"))

        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)

        # Names are unique per account (the file manager keys folders by name),
        # so a re-upload of "bot.py" is suffixed instead of failing the insert.
        base_name = os.path.basename(file.filename.replace("\\", "/"))
        final_name = base_name
        taken = {b["name"] for b in db.list_bots(user["id"])}
        counter = 2
        stem, dot, ext_part = base_name.rpartition(".")
        if not dot:
            stem, ext_part = base_name, ""
        while final_name in taken:
            final_name = f"{stem} ({counter}){('.' + ext_part) if ext_part else ''}"
            counter += 1

        try:
            name, uid, dir_name = botmanager.save_upload(
                user["id"], file.filename, file.stream, size
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("upload"))
        except Exception as exc:  # disk full, permissions, ...
            app.logger.exception("upload failed")
            flash(f"Upload failed: {exc}", "error")
            return redirect(url_for("upload"))

        bot_id = db.create_bot(user["id"], final_name, uid, dir_name)
        if backup_repo_url:
            db.set_bot_github_backup(bot_id, int(user["id"]), backup_repo_url.removesuffix(".git").rstrip("/"))
            with open(os.path.join(botmanager.bot_root(db.get_bot(bot_id, user["id"])), ".source_repo"), "w", encoding="utf-8") as handle:
                handle.write(backup_repo_url.removesuffix(".git").rstrip("/") + "\n")
        bot = db.get_bot(bot_id, user["id"])
        if not db.is_owner_account(int(user["id"])):
            try:
                from telegram_bot import notify_admins
                notify_admins(f"🆕 New bot deployment needs approval: {final_name} (ID {bot_id}) from {user['username']}. Review with /pending.")
            except Exception:
                app.logger.exception("Telegram admin approval alert failed")
        botmanager.collapse_single_dir(botmanager.bot_root(bot))

        entry, confidence = botmanager.detect_entry(bot)
        flash(f"Uploaded: {final_name}", "success")

        if entry and confidence in ("exact", "single"):
            db.set_entry_point(bot_id, entry, "pending")
            flash(f"Entry point detected: {entry}", "success")
            # Admins skip the manual approval queue.
            if db.is_owner_account(int(user["id"])):
                db.set_bot_status(bot_id, "setup")
                flash("Bot approved automatically.", "success")
        else:
            db.set_bot_status(bot_id, "setup" if db.is_owner_account(int(user["id"])) else "pending")
            if entry:
                flash("Multiple scripts found — choose the entry point below. Admin approval is still required.", "warning")
            else:
                flash("No runnable .py file found in that upload.", "error")

        return redirect(url_for("dashboard"))

    return render_template("upload.html")


@app.get("/my_files")
@login_required
def my_files():
    user = current_user()
    bots = db.list_bots(user["id"])
    folders = []
    total_files = 0
    total_bytes = 0
    for bot in bots:
        files = botmanager.list_bot_files(bot)
        size = botmanager.dir_size(bot)
        total_files += len(files)
        total_bytes += size
        folders.append({"bot": bot, "files": files, "size": size})
    return render_template(
        "my_files.html",
        folders=folders,
        total_files=total_files,
        total_bytes=total_bytes,
    )


# --------------------------------------------------------- Telegram pairing

@app.get("/telegram/link")
@login_required
def telegram_link():
    user = current_user()
    code = secrets.token_hex(4).upper()
    expires = int(time.time()) + 600
    db.create_telegram_pair_code(user["id"], code, expires)
    return render_template("telegram_link.html", code=code)


# --------------------------------------------------------------- bot setup


@app.route("/setup/<int:bot_id>", methods=["GET", "POST"])
@login_required
def setup(bot_id: int):
    bot = require_bot(bot_id)

    if request.method == "POST":
        chosen = (request.form.get("file") or "").strip()
        files = botmanager.list_py_files(bot)
        if chosen not in files:
            flash("Invalid file selection.", "error")
            return redirect(url_for("setup", bot_id=bot_id))

        # Recording an entry point must not clear the approval gate. A bot
        # awaiting review stays 'pending'; a rejected bot returns to the queue.
        if bot["status"] in ("pending", "rejected"):
            next_status = "pending"
        else:
            next_status = "setup"

        db.set_entry_point(bot_id, chosen, next_status)
        flash(f"✓ Setup complete! Entry point: {chosen}", "success")
        return redirect(url_for("dashboard"))

    files = botmanager.list_py_files(bot)
    return render_template("setup.html", bot=bot, files=files)


@app.get("/logs/<int:bot_id>")
@login_required
def logs(bot_id: int):
    bot = require_bot(bot_id)
    content = botmanager.read_log_full(bot_id)
    files = botmanager.list_bot_files(bot)
    return render_template("logs.html", bot=bot, log=content, files=files)


@app.get("/logs_raw/<int:bot_id>")
@login_required
def logs_raw(bot_id: int):
    bot = require_bot(bot_id)
    body = botmanager.read_log(bot_id)
    if not body:
        body = ""
    # text/plain keeps the polling front-end simple and prevents any HTML in a
    # bot's output from being interpreted by the browser.
    return Response(body, mimetype="text/plain", headers={"Cache-Control": "no-store"})


@app.post("/send_input/<int:bot_id>")
@login_required
def send_input(bot_id: int):
    bot = require_bot(bot_id)
    text = request.form.get("text") or request.form.get("input") or ""
    if not text.strip():
        flash("Nothing to send.", "error")
        return redirect(url_for("logs", bot_id=bot_id))
    ok, msg = botmanager.send_input(bot, text)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("logs", bot_id=bot_id))


@app.get("/download_file/<int:bot_id>/<path:relpath>")
@login_required
def download_file(bot_id: int, relpath: str):
    bot = require_bot(bot_id)
    target = botmanager.file_for_download(bot, relpath)
    if target is None:
        abort(404)
    return send_file(target, as_attachment=True, download_name=os.path.basename(target))


@app.post("/delete_file/<int:bot_id>/<path:relpath>")
@login_required
def delete_file(bot_id: int, relpath: str):
    bot = require_bot(bot_id)
    ok, msg = botmanager.delete_file(bot, relpath)
    flash(msg, "success" if ok else "error")
    return redirect(safe_referrer(url_for("my_files")))


@app.route("/edit_file/<int:bot_id>/<path:relpath>", methods=["GET", "POST"])
@login_required
def edit_file(bot_id: int, relpath: str):
    """Edit a small text source/config file and restart a running bot safely."""
    bot = require_bot(bot_id)
    safe = botmanager.safe_relpath(relpath)
    target = botmanager.file_for_download(bot, safe or "")
    allowed = (".py", ".txt", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".md", ".html", ".css", ".js")
    if not target or not safe or not safe.lower().endswith(allowed) or os.path.basename(target).startswith("_sc_launcher_"):
        abort(404)
    if os.path.getsize(target) > 1024 * 1024:
        flash("This file is larger than the 1 MB editor limit. Download and edit it locally.", "error")
        return redirect(url_for("my_files"))
    if request.method == "POST":
        content = request.form.get("content", "")
        if len(content.encode("utf-8")) > 1024 * 1024:
            flash("File is too large for the online editor (1 MB max).", "error")
            return redirect(url_for("edit_file", bot_id=bot_id, relpath=safe))
        was_running = botmanager.is_running(bot_id)
        temp_path = target + ".edit-tmp"
        try:
            with open(temp_path, "w", encoding="utf-8", newline="") as handle:
                handle.write(content)
            os.replace(temp_path, target)
            if was_running:
                fresh = db.get_bot(bot_id, bot["user_id"])
                ok, msg, _pid = botmanager.restart(fresh)
                flash("File saved and bot restarted." if ok else f"File saved, but restart failed: {msg}", "success" if ok else "warning")
            else:
                flash("File saved successfully. Start the bot to apply changes.", "success")
        except OSError as exc:
            try: os.remove(temp_path)
            except OSError: pass
            flash(f"Could not save file: {exc}", "error")
        return redirect(url_for("edit_file", bot_id=bot_id, relpath=safe))
    try:
        with open(target, "r", encoding="utf-8") as handle:
            content = handle.read()
    except UnicodeDecodeError:
        flash("This file is not UTF-8 text and cannot be edited here.", "error")
        return redirect(url_for("my_files"))
    return render_template("edit_file.html", bot=bot, relpath=safe, content=content)


@app.route("/variables/<int:bot_id>", methods=["GET", "POST"])
@login_required
def bot_variables(bot_id: int):
    """Render-style per-bot environment variables stored in a private .env."""
    bot = require_bot(bot_id)
    env_path = os.path.join(botmanager.bot_root(bot), ".env")
    values = {}
    if os.path.isfile(env_path):
        with open(env_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line: continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key.startswith("export "): key = key[7:].strip()
                if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key): values[key] = value.strip().strip('"').strip("'")
    if request.method == "POST":
        keys = request.form.getlist("key[]")
        vals = request.form.getlist("value[]")
        clean = {}
        for key, value in zip(keys, vals):
            key = key.strip()
            if not key: continue
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key):
                flash(f"Invalid variable name: {key[:40]}", "error"); return redirect(url_for("bot_variables", bot_id=bot_id))
            if "\n" in value or "\r" in value:
                flash("Variable values must be a single line.", "error"); return redirect(url_for("bot_variables", bot_id=bot_id))
            clean[key] = value.strip()
        temp_path = env_path + ".tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            for key, value in clean.items(): handle.write(f"{key}={value}\n")
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, env_path)
        if botmanager.is_running(bot_id):
            ok, msg, _pid = botmanager.restart(db.get_bot(bot_id, bot["user_id"]))
            flash("Variables saved and bot restarted." if ok else f"Variables saved; restart failed: {msg}", "success" if ok else "warning")
        else:
            flash("Environment variables saved.", "success")
        return redirect(url_for("bot_variables", bot_id=bot_id))
    return render_template("variables.html", bot=bot, variables=values)


@app.route("/deploy_github", methods=["GET", "POST"])
@login_required
def deploy_github():
    """Deploy a public GitHub repository as a new bot (HTTPS only)."""
    user = current_user()
    if not db.is_owner_account(int(user["id"])) and not db.has_active_premium(int(user["id"])):
        flash("Premium is required to host a bot.", "warning")
        return redirect(url_for("premium_page"))
    if not db.is_owner_account(int(user["id"])) and db.stats(int(user["id"]))["total"] >= int(os.environ.get("MAX_USER_BOTS", "1")):
        flash("Your plan allows one hosted bot.", "warning")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        repo_url = (request.form.get("repo_url") or "").strip()
        match = re.fullmatch(r"https://github\.com/([A-Za-z0-9_.-]{1,100})/([A-Za-z0-9_.-]{1,100})(?:\.git)?/?", repo_url)
        if not match:
            flash("Enter a public GitHub repository URL (https://github.com/owner/repo).", "error")
            return redirect(url_for("deploy_github"))
        owner, repo = match.group(1), match.group(2).removesuffix(".git")
        name = (request.form.get("name") or repo)[:80]
        if any(b["name"] == name for b in db.list_bots(user["id"])):
            flash("A bot with that name already exists. Choose another name.", "error")
            return redirect(url_for("deploy_github"))
        uid = botmanager.generate_uid()
        dir_name = uid
        root = os.path.join(botmanager.user_root(user["id"]), dir_name)
        os.makedirs(os.path.dirname(root), exist_ok=True)
        try:
            result = subprocess.run(["git", "clone", "--depth", "1", "--", f"https://github.com/{owner}/{repo}.git", root], capture_output=True, text=True, timeout=180)
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout or "Git clone failed")[-700:])
            shutil.rmtree(os.path.join(root, ".git"), ignore_errors=True)
            for current, dirs, files in os.walk(root, followlinks=False):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(current, d))]
                for filename in files:
                    candidate = os.path.join(current, filename)
                    if os.path.islink(candidate): os.unlink(candidate)
            with open(os.path.join(root, ".source_repo"), "w", encoding="utf-8") as handle:
                handle.write(f"https://github.com/{owner}/{repo}\n")
            allowed, reason = botmanager.check_storage_quota(int(user["id"]), root)
            if not allowed:
                raise ValueError(reason)
            bot_id = db.create_bot(user["id"], name, uid, dir_name)
            db.set_bot_github_backup(bot_id, int(user["id"]), f"https://github.com/{owner}/{repo}")
            bot = db.get_bot(bot_id, user["id"])
            if not db.is_owner_account(int(user["id"])):
                try:
                    from telegram_bot import notify_admins
                    notify_admins(f"🆕 GitHub deployment needs approval: {name} (ID {bot_id}) from {user['username']}. Review with /pending.")
                except Exception:
                    app.logger.exception("Telegram GitHub approval alert failed")
            entry, confidence = botmanager.detect_entry(bot)
            if entry and confidence in ("exact", "single"):
                db.set_entry_point(bot_id, entry, "pending" if not db.is_owner_account(int(user["id"])) else "setup")
            else:
                db.set_bot_status(bot_id, "setup" if db.is_owner_account(int(user["id"])) else "pending")
            flash(f"GitHub repository imported: {name}. " + ("Waiting for admin approval." if not db.is_owner_account(int(user["id"])) else "Choose the entry point if needed."), "success")
            return redirect(url_for("setup", bot_id=bot_id) if not entry or confidence not in ("exact", "single") else url_for("dashboard"))
        except Exception as exc:
            shutil.rmtree(root, ignore_errors=True)
            app.logger.exception("GitHub deployment failed")
            flash(f"GitHub deploy failed: {str(exc)[:500]}", "error")
            return redirect(url_for("deploy_github"))
    return render_template("deploy_github.html")


# ------------------------------------------------------------- bot control


def _run_start_job(bot_id: int, user_id: int, action: str) -> None:
    """Run potentially slow bot setup outside the HTTP request lifecycle."""
    try:
        bot = db.get_bot(bot_id, user_id)
        if bot is None:
            return
        if action == "restart":
            botmanager.stop(bot)
            bot = db.get_bot(bot_id, user_id)
            if bot is None:
                return
            db.set_bot_status(bot_id, "starting")
        ok, message, _pid = botmanager.start(
            bot, bump_restarts=(action == "restart")
        )
        if not ok:
            current = db.get_bot(bot_id, user_id)
            if current and current["status"] == "starting":
                db.set_bot_status(bot_id, "failed")
            try:
                with open(botmanager.log_path(bot_id), "a", encoding="utf-8") as fh:
                    fh.write(f"\\n  [panel] {action} failed: {message}\\n")
            except OSError:
                app.logger.exception("Could not append lifecycle error to bot log")
    except Exception:
        app.logger.exception("Background bot %s job failed for bot %s", action, bot_id)
        try:
            current = db.get_bot(bot_id, user_id)
            if current and current["status"] == "starting":
                db.set_bot_status(bot_id, "failed")
            with open(botmanager.log_path(bot_id), "a", encoding="utf-8") as fh:
                fh.write("\\n  [panel] Unexpected start error. Check Render service logs.\\n")
        except Exception:
            app.logger.exception("Could not persist bot lifecycle failure")
    finally:
        with _START_JOBS_LOCK:
            _START_JOBS.discard(bot_id)


def _queue_start(bot: Any, action: str) -> tuple[bool, str]:
    bot_id, user_id = int(bot["id"]), int(bot["user_id"])
    with _START_JOBS_LOCK:
        if bot_id in _START_JOBS:
            return True, "This deployment is already preparing to start."
        if botmanager.is_running(bot_id) and action != "restart":
            return False, "Bot is already running."
        _START_JOBS.add(bot_id)
    try:
        db.set_bot_status(bot_id, "starting")
        worker = threading.Thread(
            target=_run_start_job, args=(bot_id, user_id, action),
            name=f"bot-{action}-{bot_id}", daemon=True,
        )
        worker.start()
    except Exception:
        with _START_JOBS_LOCK:
            _START_JOBS.discard(bot_id)
        db.set_bot_status(bot_id, "failed")
        app.logger.exception("Could not queue bot lifecycle job")
        return False, "Could not queue the start job. Check the hosting service logs."
    return True, "Bot preparation started. You can safely leave this page."


def _control(action: str) -> Callable[..., Any]:
    """Shared JSON handler for start/stop/restart/delete."""

    def handler(bot_id: int):
        bot = require_bot(bot_id)
        if action == "start":
            if bot["status"] == "pending":
                return jsonify(ok=False, msg="Bot is waiting for admin approval.")
            if bot["status"] == "rejected":
                return jsonify(ok=False, msg="Bot was rejected. Update it and resubmit.")
            ok, msg = _queue_start(bot, "start")
            return (jsonify(ok=ok, msg=msg, pending=ok), 202 if ok else 409)
        if action == "stop":
            if bot["status"] == "starting":
                return jsonify(ok=False, msg="Bot setup is still running. Wait for it to finish, then stop it."), 409
            ok, msg = botmanager.stop(bot)
            return jsonify(ok=ok, msg=msg)
        if action == "restart":
            ok, msg = _queue_start(bot, "restart")
            return (jsonify(ok=ok, msg=msg, pending=ok), 202 if ok else 409)
        if action == "delete":
            if bot["status"] == "starting":
                return jsonify(ok=False, msg="Bot setup is still running. Wait for it to finish before deleting it."), 409
            ok, msg = botmanager.delete(bot)
            return jsonify(ok=ok, msg=msg)
        return jsonify(ok=False, msg="Unknown action."), 400

    handler.__name__ = f"bot_{action}"
    return handler


app.add_url_rule("/start/<int:bot_id>", "bot_start", login_required(_control("start")), methods=["POST"])
app.add_url_rule("/stop/<int:bot_id>", "bot_stop", login_required(_control("stop")), methods=["POST"])
app.add_url_rule("/restart/<int:bot_id>", "bot_restart", login_required(_control("restart")), methods=["POST"])
app.add_url_rule("/delete/<int:bot_id>", "bot_delete", login_required(_control("delete")), methods=["POST"])


@app.get("/status/<int:bot_id>")
@login_required
def status(bot_id: int):
    """Small JSON endpoint the dashboard polls for live badges."""
    bot = require_bot(bot_id)
    return jsonify(
        ok=True,
        status=bot["status"],
        starting=(bot["status"] == "starting"),
        pid=bot["pid"],
        restarts=bot["restarts"],
        uptime=botmanager.format_uptime(botmanager.uptime_seconds(bot)),
    )


# --------------------------------------------------------- MongoDB control center

@app.get("/admin/mongodb")
@login_required
@admin_required
def mongodb_health_page():
    """Dedicated admin-only MongoDB health and storage dashboard."""
    return render_template("mongodb_health.html", mongo=backup.mongo_stats())


@app.get("/admin/api/mongodb-health")
@login_required
@admin_required
def mongodb_health_api():
    """On-demand health check; deliberately restricted to administrators."""
    return jsonify(backup.mongo_stats())


# ------------------------------------------------------------- uptime center

@app.get("/uptime")
@login_required
def uptime_page():
    user = current_user()
    owner_access = db.is_owner_account(int(user["id"]))
    monitors = db.list_uptime_monitors(None if owner_access else user["id"])
    cards = []
    for monitor in monitors:
        item = dict(monitor)
        item["summary"] = db.uptime_summary(int(monitor["id"]))
        item["checks"] = db.recent_uptime_checks(int(monitor["id"]), 12)
        cards.append(item)
    mongo = backup.mongo_stats()
    return render_template("uptime.html", monitors=cards, mongo=mongo, is_admin=owner_access, users=db.list_users() if owner_access else [])

@app.post("/uptime/add")
@login_required
def uptime_add():
    user = current_user()
    from uptime_monitor import validate_public_url
    try:
        url = validate_public_url(request.form.get("url", ""))
        name = (request.form.get("name") or url)[:80]
        target_user_id = int(request.form.get("user_id") or user["id"])
        if not db.is_owner_account(int(user["id"])):
            target_user_id = int(user["id"])
        elif db.get_user(target_user_id) is None:
            raise ValueError("Selected client account was not found.")
        interval = int(request.form.get("interval", "300"))
        if interval not in (60, 300, 600, 900, 1800):
            raise ValueError("Choose a supported monitoring interval.")
        if len(db.list_uptime_monitors(target_user_id)) >= int(os.environ.get("MAX_UPTIME_MONITORS_PER_USER", "20")):
            raise ValueError("This account's monitoring URL limit has been reached.")
        db.create_uptime_monitor(target_user_id, url, name, interval)
        flash("URL added. First health check will run shortly.", "success")
    except Exception as exc:
        flash(str(exc), "error")
    return redirect(url_for("uptime_page"))

@app.post("/uptime/<int:monitor_id>/delete")
@login_required
def uptime_delete(monitor_id):
    user = current_user()
    deleted = db.delete_uptime_monitor(monitor_id, None if db.is_owner_account(int(user["id"])) else user["id"])
    flash("Monitor deleted." if deleted else "Monitor not found.", "success" if deleted else "error")
    return redirect(url_for("uptime_page"))

@app.post("/uptime/<int:monitor_id>/toggle")
@login_required
def uptime_toggle(monitor_id):
    user = current_user()
    monitor = db.get_uptime_monitor(monitor_id, None if db.is_owner_account(int(user["id"])) else user["id"])
    if not monitor:
        abort(404)
    db.set_uptime_enabled(monitor_id, int(monitor["user_id"]), not bool(monitor["enabled"]))
    return redirect(url_for("uptime_page"))

@app.post("/uptime/<int:monitor_id>/check")
@login_required
def uptime_check_now(monitor_id):
    user = current_user()
    monitor = db.get_uptime_monitor(monitor_id, None if db.is_owner_account(int(user["id"])) else user["id"])
    if not monitor:
        abort(404)
    result = uptime_monitor.check_monitor(monitor_id)
    flash("Check complete: " + result.get("status", result.get("message", "unknown")), "success" if result.get("ok") else "warning")
    return redirect(url_for("uptime_page"))

@app.post("/uptime/<int:monitor_id>/template")
@login_required
def uptime_template(monitor_id):
    user = current_user()
    monitor = db.get_uptime_monitor(monitor_id, None if db.is_owner_account(int(user["id"])) else user["id"])
    if not monitor:
        abort(404)
    db.update_uptime_template(monitor_id, int(monitor["user_id"]), request.form.get("alert_template", ""))
    flash("Alert message template saved.", "success")
    return redirect(url_for("uptime_page"))

@app.post("/savebots")
@login_required
def savebots_route():
    user = current_user()
    if not db.is_owner_account(int(user["id"])):
        abort(403)
    try:
        result = backup.sync_accounts_to_mongo()
        if not result:
            raise RuntimeError("MongoDB account sync failed or is not configured.")
        flash("Account credential hashes synced to MongoDB. Project files are NOT backed up there; use GitHub source recovery and persistent storage.", "success")
    except Exception as exc:
        app.logger.exception("/savebots failed")
        flash("Backup failed: " + str(exc)[:220], "error")
    return redirect(url_for("uptime_page"))

# --------------------------------------------------------------- premium

@app.route("/premium", methods=["GET", "POST"])
@login_required
def premium_page():
    user = current_user()
    if db.is_owner_account(int(user["id"])):
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        existing = [r for r in db.list_premium_requests("pending") if int(r["user_id"]) == int(user["id"])]
        if existing:
            flash("Your premium request is already awaiting owner review.", "warning")
        else:
            db.create_premium_request(int(user["id"]), (request.form.get("note") or "").strip())
            try:
                from telegram_bot import notify_admins
                notify_admins(f"💎 Premium request from {user['username']} (user ID {user['id']}). Review it in the admin panel.")
            except Exception:
                app.logger.exception("Premium request notification failed")
            flash("Premium request submitted. The owner will review it manually.", "success")
        return redirect(url_for("premium_page"))
    user_requests = [r for r in db.list_premium_requests() if int(r["user_id"]) == int(user["id"])]
    return render_template("premium.html", subscription=db.get_subscription(int(user["id"])), requests=user_requests)


@app.get("/admin/bot/<int:bot_id>/files")
@login_required
@admin_required
def admin_bot_files(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        abort(404)
    files = botmanager.list_bot_files(bot)
    for item in files:
        leaf = os.path.basename(item["name"]).lower()
        item["is_sensitive"] = leaf.startswith(".env") or leaf in {"id_rsa", "id_ed25519", "credentials.json"} or leaf.endswith((".pem", ".key")) or "secret" in leaf
    # Show the existence/size of .env to the owner, but never expose its values.
    env_path = os.path.join(botmanager.bot_root(bot), ".env")
    if os.path.isfile(env_path):
        env_stat = os.stat(env_path)
        files.append({"name": ".env (secrets masked)", "size": env_stat.st_size, "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(env_stat.st_mtime)), "is_py": False, "is_entry": False, "is_sensitive": True})
    security, findings = botmanager.scan_security(bot)
    total = sum(int(item["size"]) for item in files)
    return render_template("admin_bot_files.html", bot=bot, files=files, total_size=total, security=security, findings=findings)


@app.get("/admin/bot/<int:bot_id>/view")
@login_required
@admin_required
def admin_bot_file_view(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        abort(404)
    relpath = botmanager.safe_relpath(request.args.get("path", ""))
    target = botmanager.resolve_inside(botmanager.bot_root(bot), relpath) if relpath else None
    if not target or not os.path.isfile(target):
        abort(404)
    leaf = os.path.basename(target).lower()
    if leaf.startswith(".env") or leaf in {"id_rsa", "id_ed25519", "credentials.json"} or leaf.endswith((".pem", ".key")) or "secret" in leaf:
        abort(403)
    try:
        size = os.path.getsize(target)
        if size > 128 * 1024:
            return render_template("admin_bot_file_view.html", bot=bot, path=relpath, content="File is larger than 128 KB; preview disabled.", size=size, binary=False)
        with open(target, "rb") as handle:
            raw = handle.read(128 * 1024)
        if b"\x00" in raw:
            return render_template("admin_bot_file_view.html", bot=bot, path=relpath, content="Binary file; preview disabled.", size=size, binary=True)
        content = raw.decode("utf-8", "replace")
    except OSError:
        abort(404)
    return render_template("admin_bot_file_view.html", bot=bot, path=relpath, content=content, size=size, binary=False)


@app.post("/admin/premium/<int:request_id>/<action>")
@login_required
@admin_required
def admin_review_premium(request_id: int, action: str):
    if action not in ("approve", "reject"):
        abort(404)
    try:
        days = int(request.form.get("days", "30"))
    except ValueError:
        days = 30
    ok = db.review_premium_request(request_id, int(current_user()["id"]), action == "approve", days)
    if ok:
        flash("Premium request " + ("approved." if action == "approve" else "rejected."), "success")
        try:
            # Find request owner from the joined request list for notification.
            req = next((r for r in db.list_premium_requests() if int(r["id"]) == request_id), None)
            if req:
                from telegram_bot import notify_user
                notify_user(int(req["user_id"]), "💎 Your premium request was " + ("approved. Hosting is now enabled." if action == "approve" else "rejected. Please contact support."))
        except Exception:
            app.logger.exception("Premium review notification failed")
    else:
        flash("Request not found or already reviewed.", "error")
    return redirect(url_for("admin_panel"))


# ------------------------------------------------------------------- admin


@app.get("/admin")
@login_required
def admin_gate():
    user = current_user()
    if admin_unlocked():
        return redirect(url_for("admin_panel"))
    return render_template("admin_gate.html", user=user)


@app.post("/admin/access")
@login_required
def admin_access():
    user = current_user()
    supplied = request.form.get("password") or ""
    if user["role"] == "admin":
        return redirect(url_for("admin_panel"))
    if ADMIN_PASSWORD and _constant_eq(supplied, ADMIN_PASSWORD):
        session["admin_unlocked"] = True
        flash("Admin panel unlocked.", "success")
        return redirect(url_for("admin_panel"))
    flash("Incorrect admin password.", "error")
    return redirect(url_for("admin_gate"))


def _constant_eq(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


@app.get("/admin/lock")
@login_required
def admin_lock():
    session.pop("admin_unlocked", None)
    flash("Admin panel locked.", "success")
    return redirect(url_for("dashboard"))


def _server_metrics() -> dict[str, Any]:
    disk = shutil.disk_usage(DATA_DIR)
    memory = {"total": None, "available": None, "used_percent": None}
    try:
        values = {}
        with open("/proc/meminfo", "r", encoding="ascii") as handle:
            for line in handle:
                key, _, raw = line.partition(":")
                if key in {"MemTotal", "MemAvailable"}:
                    values[key] = int(raw.strip().split()[0]) * 1024
        if values.get("MemTotal"):
            total = values["MemTotal"]
            available = values.get("MemAvailable", 0)
            memory = {"total": total, "available": available, "used_percent": round((total - available) / total * 100, 1)}
    except (OSError, ValueError, IndexError):
        pass
    try:
        load = os.getloadavg()
    except (AttributeError, OSError):
        load = None
    try:
        process_count = len(os.listdir("/proc"))
    except OSError:
        process_count = None
    return {
        "disk_total": disk.total, "disk_used": disk.used, "disk_free": disk.free,
        "memory": memory, "load": load, "process_count": process_count,
        "python": platform.python_version(), "bots": len(db.list_all_bots()),
    }


@app.get("/admin/panel")
@login_required
@admin_required
def admin_panel():
    users = db.list_users()
    bots = db.list_all_bots()
    counts = {"users": len(users), "bots": len(bots)}
    counts["running"] = sum(1 for b in bots if b["status"] == "running")
    counts["pending"] = sum(1 for b in bots if b["status"] in ("pending", "rejected"))
    premium_requests = db.list_premium_requests("pending")
    return render_template("admin_panel.html", users=users, bots=bots, counts=counts, premium_requests=premium_requests, subscriptions={int(u["id"]): db.get_subscription(int(u["id"])) for u in users}, server=_server_metrics())


@app.post("/admin/create_user")
@login_required
@admin_required
def admin_create_user():
    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    role = "admin" if request.form.get("role") == "admin" else "user"

    if not USERNAME_RE.match(username):
        flash("Username must be 3-32 characters (letters, numbers, . _ -).", "error")
        return redirect(url_for("admin_panel"))
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "error")
        return redirect(url_for("admin_panel"))
    if db.get_user_by_name(username) is not None:
        flash("Username already taken.", "error")
        return redirect(url_for("admin_panel"))

    if db.create_user(username, password, role):
        try:
            backup.sync_accounts_to_mongo()
        except Exception:
            app.logger.exception("MongoDB account mirror sync failed after admin creation")
        flash(f"User created: {username} ({role}).", "success")
    else:
        flash("Could not create the user.", "error")
    return redirect(url_for("admin_panel"))


@app.post("/admin/delete_user/<int:user_id>")
@login_required
@admin_required
def admin_delete_user(user_id: int):
    actor = current_user()
    target = db.get_user(user_id)
    if target is None:
        flash("User not found.", "error")
        return redirect(url_for("admin_panel"))
    if target["id"] == actor["id"]:
        flash("You cannot delete your own account.", "error")
        return redirect(url_for("admin_panel"))
    for bot in db.list_bots(user_id):
        botmanager.delete(bot)
    import shutil

    shutil.rmtree(botmanager.user_root(user_id), ignore_errors=True)
    db.delete_user(user_id)
    try:
        backup.sync_accounts_to_mongo()
    except Exception:
        app.logger.exception("MongoDB account mirror sync failed after deletion")
    flash(f"User deleted: {target['username']}.", "success")
    return redirect(url_for("admin_panel"))


@app.post("/admin/promote_user/<int:user_id>")
@login_required
@admin_required
def admin_promote_user(user_id: int):
    target = db.get_user(user_id)
    if target is None:
        flash("User not found.", "error")
    else:
        db.set_user_role(user_id, "admin")
        try:
            backup.sync_accounts_to_mongo()
        except Exception:
            app.logger.exception("MongoDB account mirror sync failed after role promotion")
        flash(f"Admin privileges granted to {target['username']}.", "success")
    return redirect(url_for("admin_panel"))


@app.post("/admin/ban_user/<int:user_id>")
@login_required
@admin_required
def admin_ban_user(user_id: int):
    actor = current_user()
    target = db.get_user(user_id)
    if target is None:
        flash("User not found.", "error")
        return redirect(url_for("admin_panel"))
    if target["id"] == actor["id"]:
        flash("You cannot ban yourself.", "error")
        return redirect(url_for("admin_panel"))
    banned = not bool(target["is_banned"])
    db.set_user_banned(user_id, banned)
    try:
        backup.sync_accounts_to_mongo()
    except Exception:
        app.logger.exception("MongoDB account mirror sync failed after ban change")
    if banned:
        for bot in db.list_bots(user_id):
            botmanager.stop(bot)
    flash(f"{'Banned' if banned else 'Unbanned'}: {target['username']}.", "success")
    return redirect(url_for("admin_panel"))


@app.post("/admin/approve_bot/<int:bot_id>")
@login_required
@admin_required
def admin_approve_bot(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        flash("Bot not found.", "error")
        return redirect(url_for("admin_panel"))
    if not bot["entry_point"]:
        flash("Bot has no entry point yet — the owner must run setup first.", "error")
        return redirect(url_for("admin_panel"))
    db.set_bot_status(bot_id, "setup")
    try:
        from telegram_bot import notify_user
        notify_user(int(bot["user_id"]), f"✅ Your bot '{bot['name']}' has been approved! You can now start it from your hosting panel or Telegram using /startbot {bot_id}.")
    except Exception:
        app.logger.exception("Approval Telegram notification failed")
    flash(f"Approved: {bot['name']}.", "success")
    return redirect(safe_referrer(url_for("admin_panel")))


@app.post("/admin/reject_bot/<int:bot_id>")
@login_required
@admin_required
def admin_reject_bot(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        flash("Bot not found.", "error")
        return redirect(url_for("admin_panel"))
    botmanager.stop(bot)
    db.set_bot_status(bot_id, "rejected")
    try:
        from telegram_bot import notify_user
        notify_user(int(bot["user_id"]), f"⚠️ Your bot '{bot['name']}' was not approved. Please review the project and contact hosting support if needed.")
    except Exception:
        app.logger.exception("Rejection Telegram notification failed")
    flash(f"Rejected: {bot['name']}.", "success")
    return redirect(safe_referrer(url_for("admin_panel")))


@app.post("/admin/stop_bot/<int:bot_id>")
@login_required
@admin_required
def admin_stop_bot(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        flash("Bot not found.", "error")
        return redirect(url_for("admin_panel"))
    botmanager.stop(bot)
    flash(f"Stopped: {bot['name']}.", "success")
    return redirect(safe_referrer(url_for("admin_panel")))


@app.post("/admin/delete_bot/<int:bot_id>")
@login_required
@admin_required
def admin_delete_bot(bot_id: int):
    bot = db.get_bot(bot_id)
    if bot is None:
        flash("Bot not found.", "error")
        return redirect(url_for("admin_panel"))
    botmanager.delete(bot)
    flash("Bot deleted.", "success")
    return redirect(safe_referrer(url_for("admin_panel")))


@app.cli.command("create-admin")
def create_admin_command():
    """python -m flask --app app create-admin"""
    import getpass

    username = input("Admin username: ").strip()
    password = getpass.getpass("Admin password: ")
    if not USERNAME_RE.match(username) or len(password) < 6:
        print("Username must be 3-32 chars and password at least 6.")
        return
    if db.create_user(username, password, "admin"):
        print(f"Admin created: {username}")
    else:
        print("That username is already taken.")


@app.before_request
def _touch_session():
    # Only authenticated sessions are long-lived; an anonymous visitor keeps a
    # browser-session cookie so a stray GET does not pin a cookie for a week.
    if session.get("uid"):
        session.permanent = True


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)


# Optional Telegram control bot (enabled only when TELEGRAM_BOT_TOKEN is configured).
from telegram_bot import start_telegram_bot
start_telegram_bot(app)

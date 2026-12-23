"""Private hosting assistant: account signup/login and hosting controls."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import threading

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, ContextTypes, MessageHandler,
    CallbackQueryHandler, filters,
)

import botmanager
import db
import uptime_monitor
import backup

log = logging.getLogger(__name__)
_APP = None
_BOT_APPLICATION = None
_BOT_LOOP = None
_MAX_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "20")) * 1024 * 1024
PANEL_URL = os.environ.get("PANEL_URL", "https://drama-x-god-hosting.onrender.com/").strip()
WELCOME_VIDEO_URL = os.environ.get("WELCOME_VIDEO_URL", "").strip()
UPDATES_URL = os.environ.get("UPDATES_URL", "").strip()
SUPPORT_URL = os.environ.get("SUPPORT_URL", "").strip()
FORCE_SUB_CHANNEL = os.environ.get("FORCE_SUB_CHANNEL", "@drama_fonts").strip()
FORCE_SUB_URL = os.environ.get("FORCE_SUB_URL", "https://t.me/drama_fonts").strip()
OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "drama_404x").strip().lstrip("@")
OWNER_ID = os.environ.get("OWNER_ID", "9282845729").strip()
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

WAIT_USERNAME = "auth_wait_username"
WAIT_PASSWORD = "auth_wait_password"


def _row_value(row, key: str, default=None):
    """Read sqlite3.Row or mapping values without assuming dict.get exists."""
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default



def _linked(update: Update):
    chat = update.effective_chat
    return db.get_user_by_telegram_chat(chat.id) if chat else None


def _auth_keyboard():
    rows = [
        [InlineKeyboardButton("🔐  Login", callback_data="auth:login"),
         InlineKeyboardButton("✦  Create account", callback_data="auth:signup")],
        [InlineKeyboardButton("❔  Help & commands", callback_data="help")],
    ]
    if UPDATES_URL:
        rows.append([InlineKeyboardButton("↗  Updates channel", url=UPDATES_URL)])
    if SUPPORT_URL:
        rows.append([InlineKeyboardButton("↗  Support", url=SUPPORT_URL)])
    if OWNER_USERNAME:
        rows.append([InlineKeyboardButton("♛  Owner", url=f"https://t.me/{OWNER_USERNAME}")])
    return InlineKeyboardMarkup(rows)

def _user_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📤  Upload", callback_data="user:upload"),
         InlineKeyboardButton("▦  My deployments", callback_data="user:bots")],
        [InlineKeyboardButton("◷  Uptime monitor", callback_data="user:uptime")],
        [InlineKeyboardButton("↗  Hosting dashboard", url=PANEL_URL)],
        [InlineKeyboardButton("❔  Help & commands", callback_data="help")],
    ])

def _full_welcome(first: str) -> str:
    safe_first = (first or "there").replace("\n", " ")[:48]
    return (
        "━━━━━━━━━━━━━━━━━━━━\n"
        "        ◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆  ◈\n"
        "     HOSTING CONTROL\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Welcome, {safe_first}.\n"
        "Your hosting workspace is ready.\n\n"
        "⚡  Deploy Python projects\n"
        "▦  Manage files and variables\n"
        "◷  Monitor uptime and status\n"
        "▤  View logs and deployment info\n"
        "⟳  Start, stop and restart services\n\n"
        "Choose an action below to continue.\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )


def _compact_welcome(first: str) -> str:
    safe_first = (first or "there").replace("\n", " ")[:48]
    return (
        "◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆  ·  HOSTING\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Welcome, {safe_first}.\n"
        "Deploy  ·  Manage  ·  Monitor\n"
        "Your hosting workspace is ready."
    )

def _welcome_keyboard(expanded: bool, authenticated: bool):
    rows = [[InlineKeyboardButton(
        "⌄  Show less" if expanded else "⌄  More details",
        callback_data="welcome:collapse" if expanded else "welcome:expand"
    )]]
    rows.extend((_user_keyboard() if authenticated else _auth_keyboard()).inline_keyboard)
    return InlineKeyboardMarkup(rows)


async def _is_subscribed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    user = update.effective_user
    if not user:
        return False
    try:
        member = await context.bot.get_chat_member(FORCE_SUB_CHANNEL, user.id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        log.exception("Force-join check failed for %s; confirm bot is admin in channel", FORCE_SUB_CHANNEL)
        return False


async def _require_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if await _is_subscribed(update, context):
        return True
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 JOIN CHANNEL", url=FORCE_SUB_URL)],
        [InlineKeyboardButton("🔄 I HAVE JOINED", callback_data="force:check")],
    ])
    message = (
        "📢 *Channel Join Required*\n\n"
        "Hosting bot use karne ke liye pehle hamara official channel join karein.\n"
        "Join karne ke baad *I HAVE JOINED* par tap karein."
    )
    if update.callback_query:
        await update.callback_query.message.reply_text(message, reply_markup=keyboard)
    else:
        await update.effective_message.reply_text(message, reply_markup=keyboard)
    return False


async def _send_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    first = user.first_name if user and user.first_name else "there"
    caption = (
        f"💗 Hey {first}!\n\n"
        "Welcome to *『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 Hosting* ✨\n"
        "Your personal bot hosting assistant is ready!\n\n"
        "🚀 Upload and manage your Python bots\n"
        "📂 Access your bot files\n"
        "⚡ Start, stop and restart your bots\n"
        "📊 Check status and live logs\n\n"
        "Choose an option below to get started."
    )
    markup = _user_keyboard() if _linked(update) else _auth_keyboard()
    if WELCOME_VIDEO_URL:
        try:
            await update.effective_message.reply_video(
                video=WELCOME_VIDEO_URL, caption=caption,
                parse_mode="Markdown", reply_markup=markup,
            )
            return
        except Exception:
            log.exception("Welcome video could not be sent; falling back to text")
    await update.effective_message.reply_text(
        caption, parse_mode="Markdown", reply_markup=markup
    )


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_subscription(update, context):
        return
    if _linked(update):
        await update.effective_message.reply_text(
            "◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 CONTROL CENTER\nChoose a service to manage.",
            reply_markup=_user_keyboard(),
        )
    else:
        await _send_welcome(update, context)


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 · QUICK GUIDE\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "ACCOUNT\n"
        "/start — Welcome and login\n"
        "/menu — Main control menu\n"
        "/link CODE — Link a panel account\n"
        "/unlink — Disconnect Telegram\n\n"
        "DEPLOYMENTS\n"
        "/upload — Upload a .py or .zip project\n"
        "/bots — List your deployments\n"
        "/manage — Open interactive controls\n"
        "/status ID — Status and uptime\n"
        "/logs ID — Recent runtime logs\n"
        "/files ID — List project files\n"
        "/getfile ID PATH — Download a file\n"
        "/startbot ID · /stopbot ID · /restartbot ID\n"
        "/replacefile ID PATH — Replace a file\n"
        "/deletefile ID PATH — Delete a file\n"
        "/setvar ID KEY VALUE — Save an environment variable\n"
        "/deletebot ID — Remove a deployment\n\n"
        "MONITORING\n"
        "/uptime — Website uptime monitor\n"
        "/cancel — Cancel the current action\n\n"
        "ADMIN\n"
        "/pending · /approve ID · /reject ID\n"
        "/savebots — Create a full backup\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Tip: /manage opens button-based deployment controls."
    )
    await update.effective_message.reply_text(text)

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("auth_state", None)
    context.user_data.pop("auth_mode", None)
    if not await _require_subscription(update, context):
        return
    await _send_welcome(update, context)


async def pannel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🌐 Open Hosting Panel", url=PANEL_URL)
    ]])
    await update.effective_message.reply_text(
        "⚡ *HOSTING CONTROL PANEL*\n\n"
        "Your hosting dashboard is ready.\n"
        "📌 Panel URL: " + PANEL_URL + "\n\n"
        "Tap the button below to open your panel. 💙",
        parse_mode="Markdown", reply_markup=keyboard,
    )


async def _ask_username(query, context, mode: str):
    context.user_data["auth_mode"] = mode
    context.user_data["auth_state"] = WAIT_USERNAME
    await query.message.reply_text(
        "👤 *Enter your username*\n\n"
        "Please send your hosting username.",
        parse_mode="Markdown",
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for state_key in (
        "uptime_state", "auth_state", "auth_mode", "auth_username",
        "awaiting_upload", "replace_target",
    ):
        context.user_data.pop(state_key, None)
    await update.effective_message.reply_text(
        "✓  Current action cancelled. Use /menu to return to the control center.",
        reply_markup=_user_keyboard() if _linked(update) else _auth_keyboard(),
    )

async def uptime_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user:
        await update.effective_message.reply_text("🔐 Please /start and Login first to manage uptime monitors.")
        return
    if context.args and context.args[0].isdigit():
        bot = db.get_bot(int(context.args[0]), user["id"])
        if not bot:
            await update.effective_message.reply_text("Bot not found."); return
        seconds = botmanager.uptime_seconds(bot)
        await update.effective_message.reply_text(
            f"⏱ *{bot['name']}*\nStatus: *{bot['status'].upper()}*\n"
            f"Uptime: *{botmanager.format_uptime(seconds) if seconds is not None else 'Offline'}*\n"
            f"Restarts: *{bot['restarts']}*\nBot ID: `{bot['id']}`", parse_mode="Markdown")
        return
    await _send_uptime_menu(update.effective_message, user)


async def manage_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Open an inline control center for the linked user's deployments."""
    user = _linked(update)
    if not user:
        await update.effective_message.reply_text("🔐 Please /start and login first to manage your deployments.")
        return
    bots = db.list_bots(user["id"])
    if context.args and context.args[0].isdigit():
        bot = db.get_bot(int(context.args[0]), user["id"])
        if not bot:
            await update.effective_message.reply_text("Bot not found or it belongs to another account.")
            return
        await _send_bot_manage_menu(update.effective_message, bot)
        return
    if not bots:
        await update.effective_message.reply_text("You have no deployments yet. Use /upload to deploy your first bot.")
        return
    rows = []
    for bot in bots[:25]:
        status_icon = "🟢" if bot["status"] == "running" else "🟡" if bot["status"] == "pending" else "⚪"
        rows.append([InlineKeyboardButton(f"{status_icon} {bot['name']} · ID {bot['id']}", callback_data=f"manage:open:{bot['id']}")])
    await update.effective_message.reply_text("🖥️ *DEPLOYMENT CONTROL CENTER*\nChoose a deployment to manage:", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def _send_bot_manage_menu(message, bot):
    raw_status = str(_row_value(bot, "status", "unknown")).lower()
    status = {
        "running": "🟢 ONLINE", "stopped": "⚪ STOPPED",
        "pending": "🟠 WAITING FOR APPROVAL", "rejected": "🔴 REJECTED",
        "setup": "🔵 READY TO CONFIGURE", "error": "🔴 ERROR",
    }.get(raw_status, raw_status.upper())
    rows = []
    if raw_status == "running":
        rows.append([
            InlineKeyboardButton("■  Stop", callback_data=f"manage:stop:{bot['id']}"),
            InlineKeyboardButton("⟳  Restart", callback_data=f"manage:restart:{bot['id']}"),
        ])
    elif raw_status not in ("pending", "rejected"):
        rows.append([
            InlineKeyboardButton("▶  Start", callback_data=f"manage:start:{bot['id']}"),
            InlineKeyboardButton("⟳  Restart", callback_data=f"manage:restart:{bot['id']}"),
        ])
    rows.extend([
        [InlineKeyboardButton("◷  Status & uptime", callback_data=f"manage:status:{bot['id']}"),
         InlineKeyboardButton("▤  Logs", callback_data=f"manage:logs:{bot['id']}")],
        [InlineKeyboardButton("▦  Files", callback_data=f"manage:files:{bot['id']}"),
         InlineKeyboardButton("‹  All deployments", callback_data="manage:list")],
    ])
    text = (
        "◈  DEPLOYMENT CONTROL\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"▣  {bot['name']}\n"
        f"ID: {bot['id']}\n"
        f"Status: {status}\n"
        f"Entry: {_row_value(bot, 'entry_point') or 'Not configured'}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Select an action below.\n"
        f"Files: /files {bot['id']}  ·  Variables: /setvar {bot['id']} KEY VALUE"
    )
    await message.reply_text(text, reply_markup=InlineKeyboardMarkup(rows))

async def pending_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    owner_ok = str(update.effective_user.id if update.effective_user else "") == OWNER_ID
    if not owner_ok and (not user or user["role"] != "admin"):
        await update.effective_message.reply_text("⛔ Admin only command."); return
    pending = [item for item in db.pending_bots() if item["status"] == "pending"]
    if not pending:
        await update.effective_message.reply_text("✅ No bots are waiting for approval."); return
    lines = ["🛡️ PENDING DEPLOYMENTS", ""]
    rows = []
    for bot in pending[:20]:
        lines.append(f"• {bot['name']} · {bot['username']} · ID {bot['id']} · entry: {bot['entry_point'] or 'not selected'}")
        if bot["entry_point"]:
            rows.append([InlineKeyboardButton(f"✅ Approve {bot['id']}", callback_data=f"admin:approve:{bot['id']}"), InlineKeyboardButton(f"❌ Reject {bot['id']}", callback_data=f"admin:reject:{bot['id']}")])
    await update.effective_message.reply_text("\n".join(lines)[:3900], reply_markup=InlineKeyboardMarkup(rows) if rows else None)


async def approve_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    owner_ok = str(update.effective_user.id if update.effective_user else "") == OWNER_ID
    if not owner_ok and (not user or user["role"] != "admin"):
        await update.effective_message.reply_text("⛔ Admin only command."); return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /approve BOT_ID"); return
    bot = db.get_bot(int(context.args[0]))
    if not bot or not bot["entry_point"]:
        await update.effective_message.reply_text("Bot not found or entry point not configured."); return
    db.set_bot_status(int(bot["id"]), "setup")
    notify_user(int(bot["user_id"]), f"✅ Your bot '{bot['name']}' has been approved. You can now start it.")
    await update.effective_message.reply_text(f"✅ Approved: {bot['name']} (ID {bot['id']}).")


async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    owner_ok = str(update.effective_user.id if update.effective_user else "") == OWNER_ID
    if not owner_ok and (not user or user["role"] != "admin"):
        await update.effective_message.reply_text("⛔ Admin only command."); return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /reject BOT_ID"); return
    bot = db.get_bot(int(context.args[0]))
    if not bot:
        await update.effective_message.reply_text("Bot not found."); return
    botmanager.stop(bot); db.set_bot_status(int(bot["id"]), "rejected")
    notify_user(int(bot["user_id"]), f"⚠️ Your bot '{bot['name']}' was rejected. Please review it and contact support.")
    await update.effective_message.reply_text(f"❌ Rejected: {bot['name']} (ID {bot['id']}).")


async def setvar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) < 3 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /setvar BOT_ID KEY VALUE (link your account first)"); return
    bot = db.get_bot(int(context.args[0]), user["id"])
    key = context.args[1]
    if not bot or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key):
        await update.effective_message.reply_text("Bot not found or invalid variable name."); return
    path = os.path.join(botmanager.bot_root(bot), ".env")
    values = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.rstrip("\r\n").split("=", 1); values[k] = v
    values[key] = " ".join(context.args[2:]).replace("\n", " ").replace("\r", " ")
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        for k, v in values.items(): fh.write(f"{k}={v}\n")
    os.chmod(path + ".tmp", 0o600); os.replace(path + ".tmp", path)
    restarted = ""
    if botmanager.is_running(bot["id"]):
        ok, msg, _ = await asyncio.to_thread(botmanager.restart, bot); restarted = " Bot restarted." if ok else f" Saved, restart failed: {msg}"
    await update.effective_message.reply_text(f"✅ Variable {key} saved.{restarted}")


async def _send_uptime_menu(message, user):
    monitors = db.list_uptime_monitors(user["id"])
    online = sum(1 for m in monitors if m["last_status"] == "up")
    down = sum(1 for m in monitors if m["last_status"] == "down")
    paused = sum(1 for m in monitors if not m["enabled"])
    rows = [
        [InlineKeyboardButton("➕ Add URL", callback_data="uptime:add"), InlineKeyboardButton("📋 My URLs", callback_data="uptime:list")],
        [InlineKeyboardButton("📊 Dashboard", callback_data="uptime:dashboard"), InlineKeyboardButton("⚙️ Settings", callback_data="uptime:settings")],
        [InlineKeyboardButton("🔄 Check all now", callback_data="uptime:checkall"), InlineKeyboardButton("❓ Help", callback_data="uptime:help")],
        [InlineKeyboardButton("📈 Analytics", callback_data="uptime:analytics"), InlineKeyboardButton("👤 Account", callback_data="uptime:account")],
    ]
    text = (
        "🌐 *UPTIME MONITOR*\n\n"
        "✨ Your website reliability command center\n"
        "I check your public websites and notify you when they go down or recover.\n\n"
        f"🌐 Monitored websites: *{len(monitors)}*\n"
        f"🟢 Online: *{online}*\n🔴 Down: *{down}*\n⏸ Paused: *{paused}*\n\n"
        "🔔 Alerts: outages and recoveries\n📊 Reports: uptime, response times and history\n"
        "⏱ Default interval: every 5 minutes\n\n"
        "⚡ Tap *Add URL* or send `/uptime` to open this menu."
    )
    await message.reply_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(rows))


async def _send_uptime_dashboard(message, user):
    monitors = db.list_uptime_monitors(user["id"])
    overall = db.uptime_overall_summary(user["id"])["uptime"]
    online = sum(1 for m in monitors if m["last_status"] == "up")
    down = sum(1 for m in monitors if m["last_status"] == "down")
    paused = sum(1 for m in monitors if not m["enabled"])
    lines = [
        "📊 *UPTIME DASHBOARD*", "",
        f"🌐 Monitored: *{len(monitors)}*", f"🟢 Online: *{online}*",
        f"🔴 Down: *{down}*", f"⏸ Paused: *{paused}*",
        f"📈 Overall observed uptime (30d): *{overall}%*", "",
    ]
    for monitor in monitors[:15]:
        summary = db.uptime_summary(int(monitor["id"]))
        emoji = "🟢" if monitor["last_status"] == "up" else "🔴" if monitor["last_status"] == "down" else "⚪"
        lines.append(f"{emoji} {monitor['name']} · {summary['uptime']}% · {monitor['last_response_ms'] or '—'} ms")
    await message.reply_text("\n".join(lines)[:4000], parse_mode="Markdown")


async def savebots_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    owner_ok = str(update.effective_user.id if update.effective_user else "") == OWNER_ID
    if not owner_ok and (not user or user["role"] != "admin"):
        await update.effective_message.reply_text("⛔ Admin only command.")
        return
    msg = await update.effective_message.reply_text("📦 Scanning hosting data and creating a verified MongoDB backup…")
    try:
        ok = backup.sync_accounts_to_mongo()
        await msg.edit_text("✅ Account credential hashes synced to MongoDB. Project files/logs are NOT stored in MongoDB; use GitHub source recovery and persistent storage." if ok else "❌ Account sync failed or MongoDB is not configured. Check server logs.")
    except Exception as exc:
        log.exception("/savebots command failed")
        await msg.edit_text("❌ Backup failed: " + str(exc)[:300])


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    data = query.data or ""
    if data == "force:check":
        if await _is_subscribed(update, context):
            await query.answer("Verified!")
            await _send_welcome(update, context)
        else:
            await query.answer("Please join @drama_fonts first.", show_alert=True)
        return
    await query.answer()
    if data.startswith("admin:"):
        user = _linked(update)
        owner_ok = str(update.effective_user.id if update.effective_user else "") == OWNER_ID
        if not owner_ok and (not user or user["role"] != "admin"):
            await query.message.reply_text("⛔ Admin only."); return
        _, action, raw_id = data.split(":", 2)
        if not raw_id.isdigit(): return
        bot = db.get_bot(int(raw_id))
        if not bot:
            await query.message.reply_text("Bot not found."); return
        if action == "approve" and bot["entry_point"]:
            db.set_bot_status(int(raw_id), "setup")
            notify_user(int(bot["user_id"]), f"✅ Your bot '{bot['name']}' has been approved.")
            await query.message.reply_text(f"✅ Approved {bot['name']}.")
        elif action == "reject":
            botmanager.stop(bot); db.set_bot_status(int(raw_id), "rejected")
            notify_user(int(bot["user_id"]), f"⚠️ Your bot '{bot['name']}' was rejected. Contact support if you need help.")
            await query.message.reply_text(f"❌ Rejected {bot['name']}.")
        return
    if data.startswith("manage:"):
        user = _linked(update)
        if not user:
            await query.message.reply_text("🔐 Please /start and login first.")
            return
        parts = data.split(":", 2)
        action = parts[1] if len(parts) > 1 else "list"
        if action == "list":
            bots = db.list_bots(user["id"])
            rows = [[InlineKeyboardButton(f"{b['name']} · ID {b['id']}", callback_data=f"manage:open:{b['id']}")] for b in bots[:25]]
            await query.message.reply_text("🖥️ Choose a deployment:", reply_markup=InlineKeyboardMarkup(rows) if rows else None)
            return
        if len(parts) < 3 or not parts[2].isdigit():
            await query.message.reply_text("Invalid deployment ID.")
            return
        bot = db.get_bot(int(parts[2]), user["id"])
        if not bot:
            await query.message.reply_text("Bot not found or access denied.")
            return
        if action == "open":
            await _send_bot_manage_menu(query.message, bot)
        elif action == "status":
            seconds = botmanager.uptime_seconds(bot)
            await query.message.reply_text(f"📊 {bot['name']}\nStatus: {bot['status']}\nUptime: {botmanager.format_uptime(seconds) if seconds is not None else 'Offline'}\nRestarts: {bot['restarts']}\nPID: {bot['pid'] or '-'}")
        elif action == "logs":
            content = botmanager.read_log(int(bot['id']), tail_lines=35) or "No logs yet."
            await query.message.reply_text(("📜 Recent logs · " + bot['name'] + "\n\n" + content)[-3900:])
        elif action == "files":
            files = botmanager.list_bot_files(bot)
            lines = [f"📁 Files · {bot['name']}"] + [f"• {f['name']} · {botmanager.human_size(f['size'])}" for f in files[:45]]
            await query.message.reply_text("\n".join(lines)[:3900] if files else "No files found.")
        elif action in ("start", "stop", "restart"):
            if action == "start" and bot["status"] in ("pending", "rejected"):
                await query.message.reply_text("⏳ This deployment needs admin approval before it can start.")
                return
            if action == "start":
                ok, msg, _ = await asyncio.to_thread(botmanager.start, bot)
            elif action == "stop":
                ok, msg = botmanager.stop(bot)
            else:
                ok, msg, _ = await asyncio.to_thread(botmanager.restart, bot)
            await query.message.reply_text(("✅ " if ok else "⚠️ ") + msg)
            refreshed = db.get_bot(int(bot['id']), user['id'])
            if refreshed:
                await _send_bot_manage_menu(query.message, refreshed)
        return
    if data.startswith("uptime:"):
        user = _linked(update)
        if not user:
            await query.message.reply_text("🔐 Please /start and Login first.")
            return
        action = data.split(":", 1)[1]
        monitors = db.list_uptime_monitors(user["id"])
        if action.startswith("pause:") or action.startswith("check:"):
            mode, raw_id = action.split(":", 1)
            if not raw_id.isdigit():
                await query.message.reply_text("Invalid monitor ID.")
                return
            monitor = db.get_uptime_monitor(int(raw_id), user["id"])
            if not monitor:
                await query.message.reply_text("Monitor not found.")
                return
            if mode == "pause":
                db.set_uptime_enabled(int(raw_id), user["id"], not bool(monitor["enabled"]))
                await query.message.reply_text("▶️ Monitoring resumed." if not monitor["enabled"] else "⏸ Monitoring paused.")
            else:
                result = uptime_monitor.check_monitor(int(raw_id))
                await query.message.reply_text(f"{'🟢' if result.get('ok') else '🔴'} {monitor['name']}: {result.get('status', result.get('message'))} · {result.get('response_ms', '—')} ms")
        elif action == "add":
            context.user_data["uptime_state"] = "add_url"
            await query.message.reply_text("🔗 Send the website URL to monitor (example: https://example.com). Private/local IPs are blocked for safety.")
        elif action == "list":
            if not monitors:
                await query.message.reply_text("No URLs yet. Tap Add URL from /uptime.")
            else:
                lines = ["📋 *YOUR MONITORED URLS*"]
                buttons = []
                for m in monitors[:25]:
                    lines.append(f"\n{'🟢' if m['last_status']=='up' else '🔴' if m['last_status']=='down' else '⚪'} *{m['name']}*\n`{m['url']}`\nID: `{m['id']}` · {m['last_status']} · {'active' if m['enabled'] else 'paused'}")
                    buttons.append([InlineKeyboardButton("⏸ Pause" if m['enabled'] else "▶️ Resume", callback_data=f"uptime:pause:{m['id']}"), InlineKeyboardButton("🔄 Check", callback_data=f"uptime:check:{m['id']}")])
                await query.message.reply_text("\n".join(lines)[:4000], parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(buttons))
        elif action == "dashboard":
            await _send_uptime_dashboard(query.message, user)
        elif action == "checkall":
            await query.message.reply_text("🔄 Checking your URLs now…")
            results = []
            for m in monitors:
                if m["enabled"]:
                    result = uptime_monitor.check_monitor(int(m["id"]))
                    results.append(f"{'🟢' if result.get('ok') else '🔴'} {m['name']}: {result.get('status', result.get('message'))} · {result.get('response_ms', '—')} ms")
            await query.message.reply_text("\n".join(results)[:4000] if results else "No active URLs to check.")
        elif action == "analytics":
            lines = ["📈 *UPTIME ANALYTICS · LAST 30 DAYS*"]
            for m in monitors[:40]:
                summary = db.uptime_summary(int(m["id"]))
                lines.append(f"{m['name']}: *{summary['uptime']}%* · avg {summary['avg_ms'] or '—'} ms · {summary['checks']} checks")
            await query.message.reply_text("\n".join(lines)[:4000], parse_mode="Markdown")
        elif action == "settings":
            context.user_data["uptime_state"] = "alert_template"
            await query.message.reply_text("⚙️ Send your alert message template. Variables: {name}, {url}, {status}, {code}, {response_time}, {checked_at}, {error}, {uptime}, {status_emoji}. Send `default` to clear and use the standard alert.")
        elif action == "account":
            await query.message.reply_text(f"👤 Account: {user['username']}\nMonitors: {len(monitors)}\nMaximum: {os.environ.get('MAX_UPTIME_MONITORS_PER_USER', '20')}")
        elif action == "help":
            await query.message.reply_text("Send a URL using Add URL. Checks run at your selected interval. You receive a Telegram message when a URL changes between DOWN and UP. Use /uptime to reopen the menu.")
        return
    if data in ("welcome:expand", "welcome:collapse"):
        first = update.effective_user.first_name if update.effective_user else "USER"
        expanded = data == "welcome:expand"
        await query.message.edit_text(
            _full_welcome(first) if expanded else _compact_welcome(first),
            reply_markup=_welcome_keyboard(expanded, _linked(update) is not None),
        )
        return
    if not await _require_subscription(update, context):
        return
    if data == "auth:login":
        await _ask_username(query, context, "login")
    elif data == "auth:signup":
        await _ask_username(query, context, "signup")
    elif data == "help":
        await help_cmd(update, context)
    elif data == "user:bots":
        await bots_cmd(update, context)
    elif data == "user:uptime":
        user = _linked(update)
        if user:
            await _send_uptime_menu(query.message, user)
    elif data == "user:upload":
        await upload_cmd(update, context)


async def auth_text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uptime_state = context.user_data.get("uptime_state")
    if uptime_state:
        user = _linked(update)
        value = (update.effective_message.text or "").strip()
        if not user:
            context.user_data.pop("uptime_state", None)
            await update.effective_message.reply_text("🔐 Please /start and Login first.")
            return
        if uptime_state == "add_url":
            try:
                url = uptime_monitor.validate_public_url(value)
                if len(db.list_uptime_monitors(user["id"])) >= int(os.environ.get("MAX_UPTIME_MONITORS_PER_USER", "20")):
                    raise ValueError("Your URL limit has been reached.")
                db.create_uptime_monitor(user["id"], url, url, 300)
                context.user_data.pop("uptime_state", None)
                await update.effective_message.reply_text(f"✅ URL added!\n{url}\nChecks run every 5 minutes. Use /uptime to manage it.")
            except Exception as exc:
                await update.effective_message.reply_text("❌ " + str(exc) + "\nSend another URL or /cancel.")
            return
        if uptime_state == "alert_template":
            template = "" if value.lower() == "default" else value
            db.update_uptime_template_for_user(user["id"], template)
            context.user_data.pop("uptime_state", None)
            await update.effective_message.reply_text("✅ Alert template saved for your monitors. Use /uptime to continue.")
            return
    state = context.user_data.get("auth_state")
    if not state:
        return
    value = (update.effective_message.text or "").strip()
    if not value:
        return

    if state == WAIT_USERNAME:
        if not USERNAME_RE.fullmatch(value):
            await update.effective_message.reply_text(
                "⚠️ Username 3–32 characters ka hona chahiye. "
                "Letters, numbers, dot, underscore aur hyphen use karo."
            )
            return
        context.user_data["auth_username"] = value
        context.user_data["auth_state"] = WAIT_PASSWORD
        mode = context.user_data.get("auth_mode")
        label = "Create a strong password" if mode == "signup" else "Enter your password"
        await update.effective_message.reply_text(
            f"🔑 *{label}*\n\nPassword yahin send karo. "
            "Security ke liye bot ise process karne ke baad message delete karne ki koshish karega.",
            parse_mode="Markdown",
        )
        return

    if state == WAIT_PASSWORD:
        # Best-effort removal of the password message from the chat.
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        username = context.user_data.get("auth_username", "")
        mode = context.user_data.get("auth_mode")
        context.user_data.pop("auth_state", None)
        context.user_data.pop("auth_mode", None)
        context.user_data.pop("auth_username", None)

        if len(value) < 6:
            await update.effective_chat.send_message(
                "⚠️ Password kam se kam 6 characters ka hona chahiye. "
                "Dobara /start karke try karo."
            )
            return

        if mode == "signup":
            if db.get_user_by_name(username) is not None:
                await update.effective_chat.send_message(
                    "⚠️ Ye username pehle se registered hai. Login button use karo."
                )
                return
            try:
                user_id = db.create_user(username, value)
            except Exception:
                log.exception("Telegram signup failed")
                user_id = None
            if not user_id:
                await update.effective_chat.send_message(
                    "❌ Account create nahi ho paya. Thodi der baad try karo."
                )
                return
            user = db.get_user(user_id)
        else:
            user = db.verify_user(username, value)
            if user is None:
                await update.effective_chat.send_message(
                    "❌ Username ya password galat hai, ya account disabled hai.\n"
                    "Dobara /start karke Login try karo."
                )
                return

        db.link_telegram_account(user["id"], update.effective_chat.id)
        await update.effective_chat.send_message(
            f"🎉 *{ 'Account Created' if mode == 'signup' else 'Login Successful' }!*\n\n"
            f"Welcome to 『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆, *{username}* 💗\n\n"
            "Your Telegram account is now connected with your 『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 account.\n"
            "You can now upload and manage your bots from here. 🚀",
            parse_mode="Markdown",
            reply_markup=_user_keyboard(),
        )


async def link_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Backward compatibility for users who already generated a website pairing code.
    if len(context.args) != 1:
        await update.effective_message.reply_text(
            "Use /start and choose Login, or send /link YOUR_CODE."
        )
        return
    user_id = db.consume_telegram_pair_code(
        context.args[0].strip().upper(), update.effective_chat.id
    )
    if not user_id:
        await update.effective_message.reply_text(
            "Pairing code invalid or expired. Use /start → Login instead."
        )
        return
    user = db.get_user(user_id)
    await update.effective_message.reply_text(
        f"✅ Account connected: {user['username']}\nUse /bots to view your bots."
    )


async def unlink_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    db.unlink_telegram_chat(update.effective_chat.id)
    await update.effective_message.reply_text("🔓 Telegram account unlinked.")


async def bots_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user:
        await update.effective_message.reply_text("🔐 Connect your hosting account first with /start.")
        return
    bots = db.list_bots(user["id"])
    if not bots:
        await update.effective_message.reply_text(
            "◈  MY DEPLOYMENTS\n━━━━━━━━━━━━━━━━━━━━\n"
            "No deployments yet.\nUse /upload to send a .py or .zip project.",
            reply_markup=_user_keyboard(),
        )
        return
    rows = []
    lines = ["◈  MY DEPLOYMENTS", "━━━━━━━━━━━━━━━━━━━━"]
    for item in bots[:25]:
        status = str(item.get("status", "unknown")).lower()
        marker = "🟢" if status == "running" else "🟠" if status == "pending" else "⚪"
        lines.append(f"{marker}  {item['name']}  ·  ID {item['id']}  ·  {status.upper()}")
        rows.append([InlineKeyboardButton(
            f"▣  {item['name'][:28]}  ·  #{item['id']}",
            callback_data=f"manage:open:{item['id']}",
        )])
    lines.append("\nSelect a deployment to open its controls.")
    await update.effective_message.reply_text(
        "\n".join(lines)[:3900],
        reply_markup=InlineKeyboardMarkup(rows),
    )

async def upload_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user:
        await update.effective_message.reply_text("🔐 Please /start and Login first.")
        return
    if not db.is_owner_account(int(user["id"])) and not db.has_active_premium(int(user["id"])):
        await update.effective_message.reply_text("💎 Premium approval is required. Open the hosting panel and submit a request from Premium Hosting.")
        return
    if not db.is_owner_account(int(user["id"])) and db.stats(int(user["id"]))["total"] >= int(os.environ.get("MAX_USER_BOTS", "1")):
        await update.effective_message.reply_text("Your plan allows one hosted bot. Delete your existing bot before uploading another.")
        return
    context.user_data["awaiting_upload"] = True
    await update.effective_message.reply_text(
        "📤 *Send your bot file now*\n\n"
        "Accepted formats: `.py` and `.zip`\n"
        f"Maximum size: {_MAX_BYTES // (1024 * 1024)} MB",
        parse_mode="Markdown",
    )


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    doc = update.effective_message.document
    if not user:
        await update.effective_message.reply_text("🔐 Please /start and Login first.")
        return
    replace_target = context.user_data.pop("replace_target", None)
    if replace_target:
        bot = db.get_bot(int(replace_target["bot_id"]), user["id"])
        target = botmanager.file_for_download(bot, replace_target["path"]) if bot else None
        if not target or os.path.basename(target).startswith("_sc_launcher_"):
            await update.effective_message.reply_text("❌ Target file is no longer available."); return
        if doc.file_size and doc.file_size > _MAX_BYTES:
            await update.effective_message.reply_text("❌ Replacement exceeds the upload limit."); return
        tg_file = await doc.get_file(); payload = await tg_file.download_as_bytearray()
        if len(payload) > _MAX_BYTES:
            await update.effective_message.reply_text("❌ Replacement exceeds the upload limit."); return
        temp_path = target + ".telegram-tmp"
        with open(temp_path, "wb") as output: output.write(payload)
        os.replace(temp_path, target)
        restarted = ""
        if botmanager.is_running(bot["id"]):
            ok, msg, _pid = await asyncio.to_thread(botmanager.restart, bot); restarted = " Bot restarted." if ok else f" Restart failed: {msg}"
        await update.effective_message.reply_text(f"✅ File replaced: {replace_target['path']}.{restarted}")
        return
    if not context.user_data.get("awaiting_upload"):
        await update.effective_message.reply_text("Send /upload or /replacefile before attaching a file.")
        return
    if not db.is_owner_account(int(user["id"])) and (not db.has_active_premium(int(user["id"])) or db.stats(int(user["id"]))["total"] >= int(os.environ.get("MAX_USER_BOTS", "1"))):
        context.user_data["awaiting_upload"] = False
        await update.effective_message.reply_text("Premium is required and your plan allows one bot. Please check /premium in the hosting panel.")
        return
    context.user_data["awaiting_upload"] = False
    filename = doc.file_name or ""
    if not filename.lower().endswith((".py", ".zip")):
        await update.effective_message.reply_text("❌ Only .py and .zip files are accepted.")
        return
    if doc.file_size and doc.file_size > _MAX_BYTES:
        await update.effective_message.reply_text("❌ File exceeds the configured upload limit.")
        return
    tg_file = await doc.get_file()
    payload = await tg_file.download_as_bytearray()
    if len(payload) > _MAX_BYTES:
        await update.effective_message.reply_text("❌ File exceeds the configured upload limit.")
        return
    stream = io.BytesIO(payload)
    try:
        name, uid, dir_name = botmanager.save_upload(user["id"], filename, stream, len(payload))
        taken = {b["name"] for b in db.list_bots(user["id"])}
        final_name = name
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        counter = 2
        while final_name in taken:
            final_name = f"{stem} ({counter}){('.' + ext) if ext else ''}"
            counter += 1
        bot_id = db.create_bot(user["id"], final_name, uid, dir_name)
        bot = db.get_bot(bot_id, user["id"])
        botmanager.collapse_single_dir(botmanager.bot_root(bot))
        entry, confidence = botmanager.detect_entry(bot)
        if entry and confidence in ("exact", "single"):
            db.set_entry_point(bot_id, entry, "pending")
            if db.is_owner_account(int(user["id"])):
                db.set_bot_status(bot_id, "setup")
            status = "setup" if db.is_owner_account(int(user["id"])) else "pending (admin approval required)"
        else:
            db.set_bot_status(bot_id, "setup" if db.is_owner_account(int(user["id"])) else "pending")
            status = "setup required — choose entry file on website; admin approval required"
        if not db.is_owner_account(int(user["id"])):
            notify_admins(f"🆕 New bot deployment needs approval: {final_name} (ID {bot_id}) from {user['username']}. Review with /pending.")
        await update.effective_message.reply_text(
            f"✅ *Upload Complete!*\n\nID: `{bot_id}`\nName: {final_name}\n"
            f"Entry file: {entry or 'Not detected'}\nStatus: {status}\n\n"
            "Open your panel to finish setup if needed.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🌐 Open Hosting Panel", url=PANEL_URL)
            ]]),
        )
    except Exception as exc:
        log.exception("Telegram upload failed")
        await update.effective_message.reply_text(f"❌ Upload failed: {str(exc)[:250]}")


async def replacefile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) < 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /replacefile BOT_ID relative/path.py"); return
    bot = db.get_bot(int(context.args[0]), user["id"])
    relpath = " ".join(context.args[1:])
    target = botmanager.file_for_download(bot, relpath) if bot else None
    if not target or os.path.basename(target).startswith("_sc_launcher_"):
        await update.effective_message.reply_text("Bot/file not found or path is not editable."); return
    context.user_data["replace_target"] = {"bot_id": int(bot["id"]), "path": relpath}
    await update.effective_message.reply_text(f"📎 Send the replacement file for `{relpath}` now. Send /cancel to stop.", parse_mode="Markdown")


async def deletefile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) < 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /deletefile BOT_ID relative/path"); return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found."); return
    ok, msg = botmanager.delete_file(bot, " ".join(context.args[1:]))
    await update.effective_message.reply_text(("✅ " if ok else "⚠️ ") + msg)


async def deletebot_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /deletebot BOT_ID"); return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found."); return
    ok, msg = botmanager.delete(bot)
    await update.effective_message.reply_text(("🗑️ " if ok else "⚠️ ") + msg)


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /status BOT_ID (login first)")
        return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found.")
        return
    uptime = botmanager.format_uptime(botmanager.uptime_seconds(bot))
    await update.effective_message.reply_text(
        f"{bot['name']}\nStatus: {bot['status']}\nPID: {bot['pid'] or '-'}\nUptime: {uptime}"
    )


async def control_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    action = update.effective_message.text.split()[0].split("@")[0].lstrip("/")
    aliases = {"startbot": "start", "stopbot": "stop", "restartbot": "restart"}
    if not user or len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text(f"Usage: /{action} BOT_ID — login first if not authenticated")
        return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found or it belongs to another account.")
        return
    act = aliases[action]
    if act == "start":
        if bot["status"] in ("pending", "rejected"):
            await update.effective_message.reply_text("This bot is not approved or is rejected.")
            return
        ok, msg, pid = await asyncio.to_thread(botmanager.start, bot)
    elif act == "stop":
        ok, msg = botmanager.stop(bot)
    else:
        ok, msg, pid = await asyncio.to_thread(botmanager.restart, bot)
    await update.effective_message.reply_text(("✅ " if ok else "❌ ") + msg)


async def logs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /logs BOT_ID (login first)")
        return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found.")
        return
    content = botmanager.read_log(int(bot["id"]), tail_lines=50) or "No logs yet."
    await update.effective_message.reply_text(content[-3800:])


async def files_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) != 1 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /files BOT_ID (login first)")
        return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found.")
        return
    files = botmanager.list_bot_files(bot)
    lines = [f"Files for {bot['name']}:"] + [
        f"{f['name']} · {botmanager.human_size(f['size'])}" for f in files[:60]
    ]
    await update.effective_message.reply_text("\n".join(lines)[:4000])


async def getfile_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = _linked(update)
    if not user or len(context.args) < 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /getfile BOT_ID relative/path.py (login first)")
        return
    bot = db.get_bot(int(context.args[0]), user["id"])
    if not bot:
        await update.effective_message.reply_text("Bot not found.")
        return
    relpath = " ".join(context.args[1:])
    target = botmanager.file_for_download(bot, relpath)
    if not target:
        await update.effective_message.reply_text("File not found or invalid path.")
        return
    if os.path.getsize(target) > 45 * 1024 * 1024:
        await update.effective_message.reply_text("File is too large to send through Telegram.")
        return
    with open(target, "rb") as fh:
        await update.effective_message.reply_document(document=fh, filename=os.path.basename(target))


async def premium_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "💎 Premium hosting is manually approved. Submit your request from the hosting panel.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Open Premium Hosting", url=PANEL_URL.rstrip("/") + "/premium")]]),
    )


async def support_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    support = os.environ.get("SUPPORT_URL", "https://t.me/+XinwhTorHMQ5MjJh")
    updates = os.environ.get("UPDATES_URL", "https://t.me/DramaxAbout")
    await update.effective_message.reply_text(
        "🛟 『 𝐃𝐑Λ𝐌Λ 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 Support\nSupport group: " + support + "\nUpdates: " + updates
    )


def start_telegram_bot(flask_app) -> None:
    """Start polling in a daemon thread when TELEGRAM_BOT_TOKEN is configured."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        log.info("TELEGRAM_BOT_TOKEN not set; Telegram control bot disabled")
        return
    global _APP
    if _APP is not None:
        return
    db.init_telegram_tables()

    async def runner():
        global _BOT_APPLICATION, _BOT_LOOP
        _BOT_LOOP = asyncio.get_running_loop()
        application = Application.builder().token(token).build()
        _BOT_APPLICATION = application
        application.add_handler(CommandHandler("start", start_cmd))
        application.add_handler(CommandHandler("menu", menu_cmd))
        application.add_handler(CommandHandler("help", help_cmd))
        application.add_handler(CommandHandler("pannel", pannel_cmd))
        application.add_handler(CommandHandler("panel", pannel_cmd))
        application.add_handler(CommandHandler("link", link_cmd))
        application.add_handler(CommandHandler("unlink", unlink_cmd))
        application.add_handler(CommandHandler("bots", bots_cmd))
        application.add_handler(CommandHandler("manage", manage_cmd))
        application.add_handler(CommandHandler("upload", upload_cmd))
        application.add_handler(CommandHandler("premium", premium_cmd))
        application.add_handler(CommandHandler("support", support_cmd))
        application.add_handler(CommandHandler("status", status_cmd))
        application.add_handler(CommandHandler(["startbot", "stopbot", "restartbot"], control_cmd))
        application.add_handler(CommandHandler("logs", logs_cmd))
        application.add_handler(CommandHandler("files", files_cmd))
        application.add_handler(CommandHandler("getfile", getfile_cmd))
        application.add_handler(CommandHandler("uptime", uptime_cmd))
        application.add_handler(CommandHandler("setvar", setvar_cmd))
        application.add_handler(CommandHandler("pending", pending_cmd))
        application.add_handler(CommandHandler("approve", approve_cmd))
        application.add_handler(CommandHandler("reject", reject_cmd))
        application.add_handler(CommandHandler("replacefile", replacefile_cmd))
        application.add_handler(CommandHandler("deletefile", deletefile_cmd))
        application.add_handler(CommandHandler("deletebot", deletebot_cmd))
        application.add_handler(CommandHandler("savebots", savebots_cmd))
        application.add_handler(CommandHandler("cancel", cancel_cmd))
        application.add_handler(CallbackQueryHandler(callback_handler))
        application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, auth_text_handler))
        application.add_handler(MessageHandler(filters.Document.ALL, document_handler))
        await application.initialize()
        await application.start()
        await application.updater.start_polling(drop_pending_updates=True)
        try:
            await asyncio.Event().wait()
        finally:
            await application.updater.stop()
            await application.stop()
            await application.shutdown()

    def thread_main():
        with flask_app.app_context():
            try:
                asyncio.run(runner())
            except Exception:
                log.exception("Telegram bot stopped")

    thread = threading.Thread(target=thread_main, name="gxhost-telegram", daemon=True)
    thread.start()
    _APP = thread


def notify_admins(message: str) -> None:
    """Send new-deployment review alerts to linked admins and configured owner."""
    if _BOT_APPLICATION is None or _BOT_LOOP is None:
        return
    chat_ids = set()
    try:
        for account in db.list_users():
            if account["role"] == "admin":
                chat_ids.update(db.linked_chat_ids(int(account["id"])))
    except Exception:
        log.exception("Could not resolve linked admin chats")
    if OWNER_ID.isdigit():
        chat_ids.add(int(OWNER_ID))
    async def send_all():
        for chat_id in chat_ids:
            try:
                await _BOT_APPLICATION.bot.send_message(
                    chat_id=chat_id,
                    text="◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 ADMIN ALERT\n━━━━━━━━━━━━━━━━━━━━\n" + str(message)[:3500],
                    disable_web_page_preview=True,
                )
            except Exception:
                log.exception("Could not send admin deployment alert to chat %s", chat_id)
    try:
        asyncio.run_coroutine_threadsafe(send_all(), _BOT_LOOP)
    except Exception:
        log.exception("Could not queue admin deployment alert")


def notify_user(user_id: int, message: str) -> None:
    """Queue a Telegram message to a linked panel user, if the bot is online."""
    if _BOT_APPLICATION is None or _BOT_LOOP is None:
        return
    chats = db.linked_chat_ids(user_id)
    async def send_all():
        for chat_id in chats:
            try:
                await _BOT_APPLICATION.bot.send_message(
                    chat_id=chat_id,
                    text="◈  『 𝐃𝐑Λ𝐌𝐀 』 𝐇𝐎𝐒𝐓𝐈𝐍𝐆 NOTIFICATION\n━━━━━━━━━━━━━━━━━━━━\n" + str(message)[:3500],
                    disable_web_page_preview=True,
                )
            except Exception:
                log.exception("Could not send hosting notification to Telegram chat %s", chat_id)
    try:
        asyncio.run_coroutine_threadsafe(send_all(), _BOT_LOOP)
    except Exception:
        log.exception("Could not queue Telegram hosting notification")

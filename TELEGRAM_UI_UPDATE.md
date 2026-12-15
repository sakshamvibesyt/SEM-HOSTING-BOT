# Telegram UI update (v2.2)

This update focuses on the Telegram hosting-control bot.

## Changes
- Cleaner GXHOST welcome and compact welcome messages.
- Refined inline keyboard labels and menu grouping.
- Added `/menu` as a quick route to the main control center.
- Added `/help` with a grouped command reference.
- `/bots` now shows compact deployment status rows with buttons to open each deployment.
- Deployment control messages show clearer status, entry point, and next actions.
- `/cancel` clears pending authentication, upload, file replacement, and uptime conversation states.
- Admin and user notifications now use a consistent GXHOST header and suppress link previews.

## Telegram button appearance limitation
Telegram's native inline keyboard buttons are rendered by the Telegram client. The Bot API used by this project (`python-telegram-bot==21.7`) does not let a bot force transparent button backgrounds, custom fonts, or arbitrary button colors. This update therefore improves button labels, spacing, grouping, and message typography while retaining native Telegram button rendering.

## Deployment
Replace `telegram_bot.py` in the existing repository with the version in this archive. No database migration or new environment variable is required. Keep the existing `requirements.txt` and all other project files unchanged for this Telegram UI-only update.

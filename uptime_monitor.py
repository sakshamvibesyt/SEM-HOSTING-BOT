"""Persistent HTTP uptime monitoring with bounded checks and transition alerts."""
from __future__ import annotations
import ipaddress, json, logging, os, socket, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPHandler, HTTPSHandler, HTTPRedirectHandler
import urllib.request
import db

log = logging.getLogger("gx.uptime")
_worker = None
_stop = threading.Event()
_lock = threading.RLock()
_last_run: dict[int, float] = {}
_pool = ThreadPoolExecutor(max_workers=max(2, min(16, int(os.environ.get("UPTIME_WORKERS", "8")))))

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def validate_public_url(value: str) -> str:
    value = (value or "").strip()
    parsed = urlsplit(value if "://" in value else "https://" + value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Enter a valid http:// or https:// URL.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing embedded credentials are not allowed.")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError("Private/local network URLs cannot be monitored.")
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
        except Exception as exc:
            raise ValueError("The hostname could not be resolved.") from exc
    if not addresses or any(not addr.is_global for addr in addresses):
        raise ValueError("Only publicly routable internet URLs can be monitored.")
    return value if "://" in value else "https://" + value

def check_url(url: str) -> tuple[str, int | None, int | None, str | None]:
    started = time.monotonic()
    try:
        safe_url = validate_public_url(url)
        request = Request(safe_url, headers={"User-Agent": "GXHost-Uptime/1.0", "Accept": "*/*"}, method="GET")
        opener = build_opener(_NoRedirect())
        try:
            with opener.open(request, timeout=12) as response:
                code = int(response.status)
                response.read(1024)
        except HTTPError as exc:
            code = int(exc.code)
        elapsed = int((time.monotonic() - started) * 1000)
        return ("up" if 200 <= code < 400 else "down", code, elapsed, None if 200 <= code < 400 else f"HTTP {code}")
    except Exception as exc:
        elapsed = int((time.monotonic() - started) * 1000)
        return "down", None, elapsed, str(exc)[:400]

def _send_alert(monitor, status: str, code, response_ms, error):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    user_id = int(monitor["user_id"])
    template = (monitor["alert_template"] or "").strip()
    default = "{status_emoji} Uptime alert\n\n{name}\nURL: {url}\nStatus: {status}\nHTTP: {code}\nResponse: {response_time} ms\nTime: {checked_at}\nDetails: {error}"
    template = template or default
    values = {
        "status_emoji": "🟢" if status == "up" else "🔴", "name": monitor["name"],
        "url": monitor["url"], "status": status.upper(), "code": code or "—",
        "response_time": response_ms if response_ms is not None else "—",
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "error": error or "—", "uptime": db.uptime_summary(int(monitor["id"]))["uptime"],
    }
    try:
        message = template.format_map(values)[:3900]
    except Exception:
        message = default.format_map(values)[:3900]
    for chat_id in db.linked_chat_ids(user_id):
        try:
            req = Request(f"https://api.telegram.org/bot{token}/sendMessage", data=json.dumps({"chat_id": chat_id, "text": message, "disable_web_page_preview": True}).encode(), headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=8).read(1024)
        except Exception:
            log.exception("Could not deliver uptime alert to chat %s", chat_id)

def check_monitor(monitor_id: int) -> dict:
    monitor = db.get_uptime_monitor(monitor_id)
    if not monitor or not monitor["enabled"]:
        return {"ok": False, "message": "Monitor not found or paused."}
    status, code, response_ms, error = check_url(monitor["url"])
    old = monitor["last_status"]
    db.record_uptime_check(monitor_id, status, code, response_ms, error)
    if (old != status and status == "down") or (old == "down" and status == "up"):
        _send_alert(monitor, status, code, response_ms, error)
    return {"ok": status == "up", "status": status, "code": code, "response_ms": response_ms, "error": error}

def _loop():
    while not _stop.wait(15):
        try:
            now = time.monotonic()
            for monitor in db.list_uptime_monitors():
                mid = int(monitor["id"])
                if not monitor["enabled"]:
                    continue
                if now - _last_run.get(mid, 0) < max(60, int(monitor["interval_seconds"])):
                    continue
                _last_run[mid] = now
                future = _pool.submit(check_monitor, mid)
                future.add_done_callback(lambda done, monitor_id=mid: log.error("Uptime check task failed for monitor %s", monitor_id) if done.exception() else None)
        except Exception:
            log.exception("Uptime monitor cycle failed")

def start():
    global _worker
    with _lock:
        if _worker and _worker.is_alive():
            return
        _stop.clear()
        _worker = threading.Thread(target=_loop, name="gx-uptime-monitor", daemon=True)
        _worker.start()
        log.info("Uptime monitor worker started")

def stop():
    _stop.set()
    if _worker and _worker.is_alive():
        _worker.join(timeout=3)
    _pool.shutdown(wait=False, cancel_futures=True)

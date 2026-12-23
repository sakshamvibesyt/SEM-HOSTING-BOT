"""MongoDB account-only persistence. Project files/backups are never written to MongoDB.

User passwords are stored only as Werkzeug password hashes. Bot source files stay
on the service filesystem; durable project recovery requires the configured GitHub
repository URL and a persistent Render disk or an external Git provider.
"""
from __future__ import annotations
import logging, os, sqlite3, threading
from datetime import datetime, timezone
from typing import Optional
from pymongo import MongoClient, UpdateOne

log = logging.getLogger('drama.backup')
_data_dir: Optional[str] = None
_worker: Optional[threading.Thread] = None
_stop = threading.Event()
_wake = threading.Event()


def _settings():
    return ((os.environ.get('MONGODB_URI') or os.environ.get('MONGO_URL') or '').strip(),
            (os.environ.get('MONGODB_DATABASE') or 'gx_hosting').strip())


def restore_if_needed(data_dir: str) -> bool:
    """Restore only user credential hashes from MongoDB when local panel.db is absent."""
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, 'panel.db')
    if os.path.isfile(path) and os.path.getsize(path):
        return False
    uri, name = _settings()
    if not uri:
        return False
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
    try:
        client.admin.command('ping')
        docs = list(client[name]['hosting_users'].find({}, {'_id': 0}))
        if not docs:
            return False
        con = sqlite3.connect(path)
        try:
            con.execute('''CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', is_banned INTEGER NOT NULL DEFAULT 0,
                is_admin INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL)''')
            for d in docs:
                if d.get('username') and d.get('password_hash'):
                    con.execute('INSERT OR IGNORE INTO users(id,username,password_hash,role,is_banned,is_admin,created_at) VALUES(?,?,?,?,?,?,?)',
                        (d.get('local_user_id'), d['username'], d['password_hash'], d.get('role','user'), int(bool(d.get('is_banned'))), int(bool(d.get('is_admin'))), str(d.get('created_at') or datetime.now(timezone.utc).isoformat())))
            con.commit()
        finally: con.close()
        return True
    finally: client.close()


def restore_assets_if_missing(data_dir: str) -> bool:
    # Deliberately no MongoDB file restore. GitHub source URLs are handled separately.
    return False


def sync_accounts_to_mongo() -> bool:
    uri, name = _settings()
    if not uri: return False
    import db as panel_db
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
    try:
        client.admin.command('ping')
        col = client[name]['hosting_users']
        users = panel_db.list_users()
        ops = [UpdateOne({'local_user_id': int(u['id'])}, {'$set': {
            'local_user_id': int(u['id']), 'username': u['username'],
            'password_hash': u['password_hash'], 'role': u['role'],
            'is_banned': bool(u['is_banned']), 'is_admin': bool(u['is_admin']),
            'created_at': u['created_at'], 'synced_at': datetime.now(timezone.utc)
        }}, upsert=True) for u in users]
        if ops: col.bulk_write(ops, ordered=False)
        ids = [int(u['id']) for u in users]
        if ids: col.delete_many({'local_user_id': {'$nin': ids}})
        else: col.delete_many({})
        col.create_index('local_user_id', unique=True)
        return True
    finally: client.close()


def create_snapshot() -> bool:
    return sync_accounts_to_mongo()


def create_full_snapshot() -> bool:
    # Removed intentionally: MongoDB is account-only; never upload files or archives.
    return False


def save_new_bot_files() -> dict:
    return {'saved': 0, 'skipped': 0, 'bytes': 0, 'disabled': True}


def request_backup() -> None:
    _wake.set()


def _backup_loop(interval: int):
    while not _stop.is_set():
        _wake.wait(interval); _wake.clear()
        if _stop.is_set(): break
        try: sync_accounts_to_mongo()
        except Exception: log.exception('MongoDB account sync failed; local panel remains available')


def start(data_dir: str):
    global _data_dir, _worker
    _data_dir = data_dir
    if not _settings()[0]:
        log.warning('MongoDB account sync disabled: MONGODB_URI is not configured'); return
    if _worker and _worker.is_alive(): return
    _stop.clear()
    interval = max(60, int(os.environ.get('BACKUP_INTERVAL_SECONDS', '300')))
    _worker = threading.Thread(target=_backup_loop, args=(interval,), name='account-sync', daemon=True)
    _worker.start()


def stop():
    _stop.set(); _wake.set()
    if _worker and _worker.is_alive(): _worker.join(timeout=10)


def mongo_stats() -> dict:
    uri, name = _settings()
    if not uri: return {'configured': False, 'connected': False, 'status': 'not_configured', 'gridfs_files': 0, 'gridfs_mb': 0}
    client = None
    try:
        client = MongoClient(uri, serverSelectionTimeoutMS=3000, connectTimeoutMS=3000)
        started = datetime.now(timezone.utc); client.admin.command('ping')
        stats = client[name].command('dbStats', scale=1024*1024)
        server = client.admin.command('serverStatus')
        return {'configured': True, 'connected': True, 'status': 'healthy', 'database': name,
            'latency_ms': round((datetime.now(timezone.utc)-started).total_seconds()*1000,2),
            'data_mb': round(float(stats.get('dataSize',0)),2), 'storage_mb': round(float(stats.get('storageSize',0)),2),
            'index_mb': round(float(stats.get('indexSize',0)),2), 'collections': int(stats.get('collections',0)),
            'objects': int(stats.get('objects',0)), 'gridfs_files': 0, 'gridfs_mb': 0,
            'server_version': str(server.get('version','unknown')), 'uptime_seconds': int(server.get('uptime',0)),
            'checked_at': datetime.now(timezone.utc).isoformat(), 'note': 'MongoDB stores account credentials/hashes only; project files are not stored here.'}
    except Exception as exc:
        return {'configured': True, 'connected': False, 'status': 'error', 'error': str(exc)[:240], 'gridfs_files': 0, 'gridfs_mb': 0}
    finally:
        if client: client.close()

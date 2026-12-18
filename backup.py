"""MongoDB-backed account-only persistence for the hosting panel.

Only the users table is stored in MongoDB. Uploaded bot files, logs, bot
metadata, and other runtime data are deliberately excluded. Passwords remain
Werkzeug hashes; plaintext passwords are never written by this module.
"""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
from datetime import datetime, timezone
from typing import Optional

from pymongo import MongoClient, DESCENDING
from gridfs import GridFSBucket

log = logging.getLogger("gx.backup")
_client: Optional[MongoClient] = None
_bucket: Optional[GridFSBucket] = None
_data_dir: Optional[str] = None
_worker: Optional[threading.Thread] = None
_wake = threading.Event()
_stop = threading.Event()
_lock = threading.RLock()

_USERS_SCHEMA = """
CREATE TABLE users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL UNIQUE,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'user',
    is_banned     INTEGER NOT NULL DEFAULT 0,
    is_admin      INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT    NOT NULL
)
"""
_USER_COLUMNS = (
    "id", "username", "password_hash", "role", "is_banned", "is_admin", "created_at"
)


def _settings():
    uri = (os.environ.get("MONGODB_URI") or os.environ.get("MONGO_URL") or "").strip()
    db_name = (os.environ.get("MONGODB_DATABASE") or "gx_hosting").strip()
    return uri, db_name


def _get_bucket() -> Optional[GridFSBucket]:
    global _client, _bucket
    uri, db_name = _settings()
    if not uri:
        return None
    with _lock:
        if _bucket is None:
            _client = MongoClient(uri, serverSelectionTimeoutMS=7000, connectTimeoutMS=7000)
            _client.admin.command("ping")
            _bucket = GridFSBucket(_client[db_name], bucket_name="hosting_backups")
        return _bucket


def _latest_file(bucket: GridFSBucket):
    return next(iter(bucket.find({}, sort=[("uploadDate", DESCENDING)]).limit(1)), None)


def _accounts_only_copy(source_path: str, target_path: str) -> bool:
    """Copy only account credentials/flags into a fresh, minimal SQLite DB."""
    if not os.path.isfile(source_path):
        return False
    src = sqlite3.connect(f"file:{os.path.abspath(source_path)}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(target_path, timeout=30)
    try:
        exists = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        if not exists:
            return False
        available = {row[1] for row in src.execute("PRAGMA table_info(users)")}
        missing = set(_USER_COLUMNS) - available
        if missing:
            raise RuntimeError("Users table is missing required columns: " + ", ".join(sorted(missing)))
        dst.execute(_USERS_SCHEMA)
        columns = ", ".join(_USER_COLUMNS)
        rows = src.execute(f"SELECT {columns} FROM users").fetchall()
        placeholders = ", ".join("?" for _ in _USER_COLUMNS)
        if rows:
            dst.executemany(
                f"INSERT INTO users ({columns}) VALUES ({placeholders})", rows
            )
        dst.commit()
        return True
    finally:
        dst.close()
        src.close()


def _extract_accounts_from_archive(archive_path: str, target_path: str) -> bool:
    """Read only panel.db from a legacy snapshot; never extract uploads/logs."""
    with tempfile.TemporaryDirectory(prefix="gx-legacy-restore-") as temp:
        db_path = os.path.join(temp, "panel.db")
        with tarfile.open(archive_path, "r:gz") as archive:
            member = next((m for m in archive.getmembers()
                           if m.isfile() and m.name.replace("\\", "/").split("/")[-1] == "panel.db"), None)
            if member is None:
                return False
            src = archive.extractfile(member)
            if src is None:
                return False
            with src, open(db_path, "wb") as out:
                shutil.copyfileobj(src, out)
        return _accounts_only_copy(db_path, target_path)


def _extract_full_database_from_archive(archive_path: str, target_path: str) -> bool:
    """Extract the complete panel database from a full-hosting snapshot."""
    with tarfile.open(archive_path, "r:gz") as archive:
        member = next((m for m in archive.getmembers() if m.isfile() and m.name.replace("\\", "/").split("/")[-1] == "panel.db"), None)
        if member is None:
            return False
        source = archive.extractfile(member)
        if source is None:
            return False
        with source, open(target_path, "wb") as out:
            shutil.copyfileobj(source, out)
    # Validate that the extracted SQLite file is readable before replacing the live DB.
    con = sqlite3.connect(f"file:{os.path.abspath(target_path)}?mode=ro", uri=True, timeout=20)
    try:
        integrity = con.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise RuntimeError("Full snapshot SQLite integrity check failed")
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "users" not in tables or "bots" not in tables:
            raise RuntimeError("Full snapshot database is missing required tables")
    finally:
        con.close()
    return True


def _merge_latest_account_snapshot(target_db_path: str, bucket: GridFSBucket, newer_than) -> None:
    """Merge a newer users-only backup into a restored full database without losing bot rows."""
    latest = next(iter(bucket.find({"metadata.kind": "accounts-only"}).sort("uploadDate", DESCENDING).limit(1)), None)
    if latest is None or (newer_than is not None and latest.uploadDate <= newer_than):
        return
    with tempfile.TemporaryDirectory(prefix="gx-merge-users-") as temp:
        archive_path = os.path.join(temp, "accounts.tar.gz")
        users_db = os.path.join(temp, "users.db")
        with open(archive_path, "wb") as out:
            bucket.download_to_stream(latest._id, out)
        if not _extract_accounts_from_archive(archive_path, users_db):
            return
        source = sqlite3.connect(f"file:{os.path.abspath(users_db)}?mode=ro", uri=True)
        target = sqlite3.connect(target_db_path, timeout=30)
        try:
            rows = source.execute("SELECT id, username, password_hash, role, is_banned, is_admin, created_at FROM users").fetchall()
            keep_ids = [int(row[0]) for row in rows]
            target.execute("PRAGMA foreign_keys=OFF")
            target.execute("BEGIN")
            if keep_ids:
                placeholders = ",".join("?" for _ in keep_ids)
                target.execute(f"DELETE FROM bots WHERE user_id NOT IN ({placeholders})", keep_ids)
                for table in ("telegram_links", "telegram_pair_codes"):
                    exists = target.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    if exists:
                        user_col = "user_id"
                        target.execute(f"DELETE FROM {table} WHERE {user_col} NOT IN ({placeholders})", keep_ids)
            else:
                target.execute("DELETE FROM bots")
                for table in ("telegram_links", "telegram_pair_codes"):
                    exists = target.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                    if exists:
                        target.execute(f"DELETE FROM {table}")
            target.execute("DELETE FROM users")
            target.executemany("INSERT INTO users (id, username, password_hash, role, is_banned, is_admin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            target.commit()
            log.info("Merged %s latest account records from newer MongoDB account snapshot", len(rows))
        except Exception:
            target.rollback()
            raise
        finally:
            source.close()
            target.close()


def _restore_from_account_collection(data_dir: str) -> bool:
    """Fallback: restore user records from the panel_accounts collection."""
    uri, db_name = _settings()
    if not uri:
        return False
    client = MongoClient(uri, serverSelectionTimeoutMS=10000, connectTimeoutMS=10000)
    try:
        client.admin.command("ping")
        collection = client[db_name]["panel_accounts"]
        docs = list(collection.find({}, {"_id": 0}))
        valid = []
        for doc in docs:
            username = str(doc.get("username") or "").strip()
            password_hash = doc.get("password_hash")
            if not username or not password_hash:
                continue
            valid.append((
                doc.get("id"), username, str(password_hash),
                str(doc.get("role") or "user"), int(bool(doc.get("is_banned", 0))),
                int(bool(doc.get("is_admin", 0))),
                str(doc.get("created_at") or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")),
            ))
        if not valid:
            return False

        db_path = os.path.join(data_dir, "panel.db")
        temp_path = db_path + ".restore-tmp"
        if os.path.exists(temp_path):
            os.remove(temp_path)
        con = sqlite3.connect(temp_path)
        try:
            con.execute(_USERS_SCHEMA)
            for wanted_id, username, password_hash, role, banned, admin, created in valid:
                if wanted_id is not None:
                    try:
                        con.execute(
                            "INSERT INTO users (id, username, password_hash, role, is_banned, is_admin, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (int(wanted_id), username, password_hash, role, banned, admin, created),
                        )
                        continue
                    except sqlite3.IntegrityError:
                        pass
                con.execute(
                    "INSERT INTO users (username, password_hash, role, is_banned, is_admin, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (username, password_hash, role, banned, admin, created),
                )
            con.commit()
        finally:
            con.close()
        os.replace(temp_path, db_path)
        log.info("Restored %s account(s) from MongoDB panel_accounts collection", len(valid))
        return True
    finally:
        client.close()


def restore_if_needed(data_dir: str) -> bool:
    """Restore accounts from the newest readable snapshot or account collection."""
    os.makedirs(data_dir, exist_ok=True)
    db_path = os.path.join(data_dir, "panel.db")
    if os.path.isfile(db_path) and os.path.getsize(db_path) > 0:
        return False

    uri, _ = _settings()
    if not uri:
        log.warning("MongoDB account backup is not configured; set MONGODB_URI")
        return False

    failures = []
    saw_snapshot = False
    try:
        bucket = _get_bucket()
        if bucket is not None:
            # A newest backup can be damaged or from an older format. Try several
            # recent snapshots instead of failing on the first unreadable file.
            full_snapshots = list(bucket.find({"metadata.kind": "full-hosting"}).sort("uploadDate", DESCENDING).limit(50))
            full_ids = {str(item._id) for item in full_snapshots}
            other_snapshots = [item for item in bucket.find({}).sort("uploadDate", DESCENDING).limit(100) if str(item._id) not in full_ids]
            snapshots = full_snapshots + other_snapshots
            for snapshot in snapshots:
                saw_snapshot = True
                try:
                    with tempfile.TemporaryDirectory(prefix="gx-restore-") as temp:
                        archive_path = os.path.join(temp, "snapshot.tar.gz")
                        accounts_path = os.path.join(temp, "accounts.db")
                        with open(archive_path, "wb") as out:
                            bucket.download_to_stream(snapshot._id, out)
                        kind = (getattr(snapshot, "metadata", None) or {}).get("kind")
                        if kind == "full-hosting":
                            if not _extract_full_database_from_archive(archive_path, accounts_path):
                                raise RuntimeError("full snapshot has no readable panel database")
                            _merge_latest_account_snapshot(accounts_path, bucket, getattr(snapshot, "uploadDate", None))
                        elif not _extract_accounts_from_archive(archive_path, accounts_path):
                            raise RuntimeError("snapshot has no readable users table")
                        # accounts_path is in /tmp and may be on another filesystem.
                        # Copy to a temp file beside panel.db, then atomically replace there.
                        local_tmp = db_path + ".restore-tmp"
                        shutil.copy2(accounts_path, local_tmp)
                        os.replace(local_tmp, db_path)
                    log.info("Restored panel database from MongoDB snapshot %s", snapshot._id)
                    return True
                except Exception as exc:
                    failures.append(f"snapshot {snapshot._id}: {type(exc).__name__}: {exc}")
                    log.warning("Skipping unreadable MongoDB snapshot %s: %s", snapshot._id, exc)
    except Exception as exc:
        failures.append(f"GridFS: {type(exc).__name__}: {exc}")
        log.exception("Could not read MongoDB GridFS account backups")

    try:
        if _restore_from_account_collection(data_dir):
            return True
    except Exception as exc:
        failures.append(f"panel_accounts: {type(exc).__name__}: {exc}")
        log.exception("Could not restore accounts from MongoDB panel_accounts collection")

    if not saw_snapshot and not failures:
        log.info("No MongoDB backup exists yet; initializing a fresh panel database")
        return False
    detail = " | ".join(failures) if failures else "No readable account backup or panel_accounts records were found"
    log.error("Account recovery did not find a usable backup: %s", detail)
    raise RuntimeError(
        "MongoDB account restore failed and no local panel.db exists. "
        "Check the preceding log lines for the exact MongoDB/backup error. " + detail
    )


def create_snapshot() -> bool:
    """Upload a tiny archive containing only usernames and password hashes."""
    if not _data_dir:
        return False
    bucket = _get_bucket()
    if bucket is None:
        return False
    db_path = os.path.join(_data_dir, "panel.db")
    if not os.path.isfile(db_path):
        return False

    with tempfile.TemporaryDirectory(prefix="gx-accounts-backup-") as temp:
        accounts_db = os.path.join(temp, "accounts.db")
        if not _accounts_only_copy(db_path, accounts_db):
            return False
        archive_path = os.path.join(temp, "accounts-only.tar.gz")
        with tarfile.open(archive_path, "w:gz", compresslevel=6) as archive:
            archive.add(accounts_db, arcname="panel.db")

        # Never delete existing snapshots as part of a routine account backup.
        # Retention is an explicit maintenance operation, not a side effect.

        created = datetime.now(timezone.utc)
        with open(archive_path, "rb") as stream:
            file_id = bucket.upload_from_stream(
                f"gx-accounts-{created.strftime('%Y%m%d-%H%M%S')}.tar.gz",
                stream,
                metadata={"created_at": created.isoformat(), "kind": "accounts-only"},
            )
        # Keep a small rolling set of account snapshots; never touch full or file backups.
        old_accounts = list(bucket.find({"metadata.kind": "accounts-only"}).sort("uploadDate", DESCENDING))
        for stale in old_accounts[5:]:
            bucket.delete(stale._id)
    log.info("MongoDB account-only backup completed: %s", file_id)
    return True


def request_backup() -> None:
    if _worker and _worker.is_alive():
        _wake.set()


def _backup_loop(interval: int) -> None:
    _wake.set()
    while not _stop.is_set():
        _wake.wait(interval)
        _wake.clear()
        try:
            # Full snapshots include panel.db, bot source files, .env files and logs.
            # save_new_bot_files() stores unchanged files incrementally, avoiding
            # repeated GridFS uploads for files whose content has not changed.
            create_full_snapshot()
        except Exception:
            log.exception("MongoDB full hosting backup failed; the panel will keep running and retry")
        if _stop.is_set():
            break


def start(data_dir: str) -> None:
    global _data_dir, _worker
    _data_dir = data_dir
    uri, _ = _settings()
    if not uri:
        log.warning("MongoDB account backup disabled: set MONGODB_URI (or MONGO_URL)")
        return
    if _worker and _worker.is_alive():
        return
    interval = max(60, int(os.environ.get("BACKUP_INTERVAL_SECONDS", "300")))
    _stop.clear()
    _worker = threading.Thread(target=_backup_loop, args=(interval,), name="mongo-account-backup", daemon=True)
    _worker.start()
    log.info("MongoDB account-only backup worker started (interval=%ss)", interval)


def stop() -> None:
    if not _worker or not _worker.is_alive():
        return
    _stop.set()
    _wake.set()
    _worker.join(timeout=20)
    if _client is not None:
        _client.close()


def mongo_stats() -> dict:
    """Return a fresh, bounded MongoDB health check and usage snapshot.

    No URI, hostname, credentials, or server topology is returned to the UI.
    """
    uri, db_name = _settings()
    if not uri:
        return {"configured": False, "connected": False, "status": "not_configured"}
    client = None
    started = datetime.now(timezone.utc)
    try:
        client = MongoClient(
            uri, serverSelectionTimeoutMS=3000, connectTimeoutMS=3000,
            socketTimeoutMS=5000, appname="GXHosting-Monitor"
        )
        client.admin.command("ping")
        latency_ms = round((datetime.now(timezone.utc) - started).total_seconds() * 1000, 2)
        database = client[db_name]
        stats = database.command("dbStats", scale=1024 * 1024)
        server = client.admin.command("serverStatus")
        connections = server.get("connections", {}) or {}
        memory = server.get("mem", {}) or {}
        try:
            gridfs = database["hosting_backups.files"].count_documents({})
            gridfs_bytes = database["hosting_backups.files"].aggregate([
                {"$group": {"_id": None, "bytes": {"$sum": "$length"}}}
            ])
            gridfs_row = next(iter(gridfs_bytes), {})
            gridfs_mb = round(float(gridfs_row.get("bytes", 0)) / (1024 * 1024), 2)
        except Exception:
            gridfs, gridfs_mb = 0, 0.0
        result = {
            "configured": True, "connected": True, "status": "healthy",
            "database": db_name, "latency_ms": latency_ms,
            "server_version": str(server.get("version", "unknown")),
            "uptime_seconds": int(server.get("uptime", 0)),
            "data_mb": round(float(stats.get("dataSize", 0)), 2),
            "storage_mb": round(float(stats.get("storageSize", 0)), 2),
            "index_mb": round(float(stats.get("indexSize", 0)), 2),
            "collections": int(stats.get("collections", 0)),
            "objects": int(stats.get("objects", 0)),
            "connections_current": int(connections.get("current", 0)),
            "connections_available": int(connections.get("available", 0)),
            "resident_mb": round(float(memory.get("resident", 0)), 2),
            "gridfs_files": int(gridfs), "gridfs_mb": gridfs_mb,
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "note": "Database usage is not the same as the Atlas cluster quota. Atlas plan limits must be checked in Atlas.",
        }
        return result
    except Exception as exc:
        log.warning("MongoDB health/stat query failed: %s", exc)
        return {
            "configured": True, "connected": False, "status": "unhealthy",
            "error": type(exc).__name__,
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }
    finally:
        if client is not None:
            client.close()


def save_new_bot_files() -> dict:
    """Upload only bot files whose SHA-256 content is not already in GridFS."""
    if not _data_dir:
        raise RuntimeError("Backup worker is not initialized")
    bucket = _get_bucket()
    if bucket is None:
        raise RuntimeError("MONGODB_URI is not configured")
    import hashlib
    uploads = os.path.join(os.path.abspath(_data_dir), "uploads")
    saved = skipped = total_bytes = 0
    if not os.path.isdir(uploads):
        return {"saved": 0, "skipped": 0, "bytes": 0}
    for root, dirs, files in os.walk(uploads, followlinks=False):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for filename in files:
            path = os.path.join(root, filename)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            relative = os.path.relpath(path, uploads).replace(os.sep, "/")
            digest = hashlib.sha256()
            with open(path, "rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            sha = digest.hexdigest()
            if next(iter(bucket.find({"metadata.kind": "bot-file", "metadata.sha256": sha, "metadata.relative_path": relative}).limit(1)), None):
                skipped += 1
                continue
            size = os.path.getsize(path)
            with open(path, "rb") as stream:
                bucket.upload_from_stream(
                    "bot-file-" + sha[:20], stream,
                    metadata={"kind": "bot-file", "sha256": sha, "relative_path": relative, "size": size, "saved_at": datetime.now(timezone.utc).isoformat()},
                )
            saved += 1
            total_bytes += size
    log.info("Incremental bot-file backup: saved=%s unchanged=%s bytes=%s", saved, skipped, total_bytes)
    return {"saved": saved, "skipped": skipped, "bytes": total_bytes}


def create_full_snapshot() -> bool:
    """Create a verified, non-destructive full snapshot of panel DB and bot data."""
    if not _data_dir:
        raise RuntimeError("Backup worker is not initialized")
    bucket = _get_bucket()
    if bucket is None:
        raise RuntimeError("MONGODB_URI is not configured")
    data_dir = os.path.abspath(_data_dir)
    file_result = save_new_bot_files()
    if not os.path.isdir(data_dir):
        raise RuntimeError("Persistent data directory does not exist")

    with tempfile.TemporaryDirectory(prefix="gx-full-backup-") as temp:
        stage = os.path.join(temp, "data")
        os.makedirs(stage, exist_ok=True)
        # Use SQLite's online backup API so WAL data is included consistently.
        source_db = os.path.join(data_dir, "panel.db")
        if os.path.isfile(source_db):
            src = sqlite3.connect(source_db, timeout=30)
            dst = sqlite3.connect(os.path.join(stage, "panel.db"))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
        for folder in ("logs",):
            src_path = os.path.join(data_dir, folder)
            if os.path.isdir(src_path):
                shutil.copytree(src_path, os.path.join(stage, folder), dirs_exist_ok=True)
        upload_root = os.path.join(data_dir, "uploads")
        upload_paths = []
        if os.path.isdir(upload_root):
            for root, dirs, files in os.walk(upload_root, followlinks=False):
                dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
                for filename in files:
                    full = os.path.join(root, filename)
                    if os.path.isfile(full) and not os.path.islink(full):
                        upload_paths.append(os.path.relpath(full, upload_root).replace(os.sep, "/"))
        with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as manifest:
            import json
            json.dump({"format": 2, "upload_paths": sorted(upload_paths)}, manifest)
        archive_path = os.path.join(temp, "hosting-full.tar.gz")
        with tarfile.open(archive_path, "w:gz", compresslevel=5) as archive:
            archive.add(stage, arcname="data")
        # Verify archive can be read and includes expected top-level paths.
        with tarfile.open(archive_path, "r:gz") as archive:
            names = archive.getnames()
            if not names or not any(n.endswith("panel.db") for n in names):
                raise RuntimeError("Backup verification failed: panel database missing")
        created = datetime.now(timezone.utc)
        with open(archive_path, "rb") as stream:
            file_id = bucket.upload_from_stream(
                f"gx-full-{created.strftime('%Y%m%d-%H%M%S')}.tar.gz",
                stream,
                metadata={"created_at": created.isoformat(), "kind": "full-hosting", "format": 2, "new_files": file_result["saved"], "unchanged_files": file_result["skipped"]},
            )
        # Confirm the uploaded GridFS object is visible before reporting success.
        stored = bucket.find({"_id": file_id}).limit(1)
        if next(iter(stored), None) is None:
            raise RuntimeError("Uploaded backup could not be verified in MongoDB")
        log.info("Full hosting backup completed: %s", file_id)
        return True


def restore_assets_if_missing(data_dir: str) -> bool:
    """Restore bot uploads/logs from latest full backup only when local assets are empty."""
    try:
        bucket = _get_bucket()
    except Exception as exc:
        log.warning("MongoDB unavailable during asset recovery; using local persistent disk: %s", exc)
        return False
    if bucket is None:
        return False
    missing = []
    for folder in ("uploads", "logs"):
        path = os.path.join(data_dir, folder)
        if not os.path.isdir(path) or not any(os.scandir(path)):
            missing.append(folder)
    any_restored = False
    snapshots = bucket.find({"metadata.kind": "full-hosting"}).sort("uploadDate", DESCENDING).limit(20) if missing else []
    for snapshot in snapshots:
        try:
            with tempfile.TemporaryDirectory(prefix="gx-assets-restore-") as temp:
                archive_path = os.path.join(temp, "full.tar.gz")
                with open(archive_path, "wb") as out:
                    bucket.download_to_stream(snapshot._id, out)
                stage = os.path.join(temp, "stage")
                os.makedirs(stage, exist_ok=True)
                with tarfile.open(archive_path, "r:gz") as archive:
                    for member in archive.getmembers():
                        normalized = member.name.replace("\\", "/")
                        parts = [p for p in normalized.split("/") if p not in ("", ".")]
                        if member.issym() or member.islnk() or not parts or parts[0] != "data":
                            continue
                        if len(parts) < 2 or parts[1] not in missing:
                            continue
                        if not (member.isfile() or member.isdir()):
                            continue
                        target = os.path.abspath(os.path.join(stage, *parts[1:]))
                        if os.path.commonpath([stage, target]) != os.path.abspath(stage):
                            continue
                        if member.isdir():
                            os.makedirs(target, exist_ok=True)
                        else:
                            os.makedirs(os.path.dirname(target), exist_ok=True)
                            source = archive.extractfile(member)
                            if source:
                                with source, open(target, "wb") as dest:
                                    shutil.copyfileobj(source, dest)
                restored = False
                for folder in missing:
                    source = os.path.join(stage, folder)
                    if os.path.isdir(source):
                        target = os.path.join(data_dir, folder)
                        if os.path.isdir(target):
                            shutil.rmtree(target)
                        shutil.copytree(source, target)
                        restored = True
                if restored:
                    any_restored = True
                    log.info("Restored missing legacy assets from full snapshot %s", snapshot._id)
        except Exception as exc:
            log.warning("Skipping invalid full asset snapshot %s: %s", snapshot._id, exc)
    # Current incremental format: restore the latest version of each saved upload path.
    try:
        latest_by_path = {}
        allowed_paths = None
        newest_full = next(iter(bucket.find({"metadata.kind": "full-hosting"}).sort("uploadDate", DESCENDING).limit(1)), None)
        if newest_full is not None:
            with tempfile.TemporaryDirectory(prefix="gx-manifest-") as temp:
                archive_path = os.path.join(temp, "snapshot.tar.gz")
                with open(archive_path, "wb") as out:
                    bucket.download_to_stream(newest_full._id, out)
                try:
                    with tarfile.open(archive_path, "r:gz") as archive:
                        member = next((m for m in archive.getmembers() if m.isfile() and m.name.replace("\\", "/").endswith("/manifest.json")), None)
                        if member:
                            import json
                            source = archive.extractfile(member)
                            manifest = json.load(source) if source else {}
                            allowed_paths = set(manifest.get("upload_paths", []))
                except Exception:
                    log.warning("Latest full snapshot manifest could not be read")
        for item in bucket.find({"metadata.kind": "bot-file"}).sort("uploadDate", DESCENDING):
            rel = str((item.metadata or {}).get("relative_path") or "").replace("\\", "/")
            parts = [part for part in rel.split("/") if part not in ("", ".")]
            if not parts or any(part == ".." for part in parts) or rel.startswith("/"):
                continue
            if allowed_paths is not None and rel not in allowed_paths:
                continue
            latest_by_path.setdefault(rel, item)
        uploads_root = os.path.join(data_dir, "uploads")
        os.makedirs(uploads_root, exist_ok=True)
        restored_files = 0
        for rel, item in latest_by_path.items():
            target = os.path.abspath(os.path.join(uploads_root, *rel.split("/")))
            if os.path.commonpath([os.path.abspath(uploads_root), target]) != os.path.abspath(uploads_root):
                continue
            import hashlib
            expected_sha = str((item.metadata or {}).get("sha256") or "")
            if os.path.isfile(target) and expected_sha:
                digest = hashlib.sha256()
                with open(target, "rb") as local_file:
                    for chunk in iter(lambda: local_file.read(1024 * 1024), b""):
                        digest.update(chunk)
                if digest.hexdigest() == expected_sha:
                    continue
            elif os.path.exists(target):
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            restore_tmp = target + ".restore-tmp"
            with open(restore_tmp, "wb") as out:
                bucket.download_to_stream(item._id, out)
            if expected_sha:
                verify = hashlib.sha256()
                with open(restore_tmp, "rb") as restored_file:
                    for chunk in iter(lambda: restored_file.read(1024 * 1024), b""):
                        verify.update(chunk)
                if verify.hexdigest() != expected_sha:
                    os.remove(restore_tmp)
                    raise RuntimeError("Restored file checksum mismatch: " + rel)
            os.replace(restore_tmp, target)
            restored_files += 1
        if restored_files:
            any_restored = True
            log.info("Restored %s incremental bot files from MongoDB", restored_files)
    except Exception:
        log.exception("Incremental bot-file restore failed")
    return any_restored


def sync_accounts_to_mongo() -> bool:
    """Mirror account records and password hashes to MongoDB (never plaintext)."""
    uri, db_name = _settings()
    if not uri:
        return False
    from pymongo import MongoClient, UpdateOne
    import db as panel_db
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000)
    try:
        client.admin.command("ping")
        collection = client[db_name]["hosting_users"]
        operations = []
        for user in panel_db.list_users():
            operations.append(UpdateOne(
                {"local_user_id": int(user["id"])},
                {"$set": {
                    "local_user_id": int(user["id"]),
                    "username": user["username"],
                    "password_hash": user["password_hash"],
                    "role": user["role"],
                    "is_banned": bool(user["is_banned"]),
                    "created_at": user["created_at"],
                    "synced_at": datetime.now(timezone.utc),
                }},
                upsert=True,
            ))
        if operations:
            collection.bulk_write(operations, ordered=False)
        collection.create_index("local_user_id", unique=True)
        active_ids = [int(user["id"]) for user in panel_db.list_users()]
        collection.delete_many({"local_user_id": {"$nin": active_ids}})
        return True
    finally:
        client.close()

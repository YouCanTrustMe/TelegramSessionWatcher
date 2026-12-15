import asyncio
import hashlib
import os
from collections import defaultdict
from contextlib import asynccontextmanager
from pyrogram import Client
from core.config import API_ID, API_HASH, SESSIONS_DIR, ARCHIVE_DIR
from core.devices import load_device

_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_restoring = False


def account_lock(name: str) -> asyncio.Lock:
    return _locks[name]


def make_client(session_path: str) -> Client:
    return Client(session_path, api_id=API_ID, api_hash=API_HASH, **load_device(session_path))


def find_session(name: str) -> tuple[str, bool] | None:
    for base, archived in ((SESSIONS_DIR, False), (ARCHIVE_DIR, True)):
        path = os.path.join(base, name)
        if os.path.exists(f"{path}.session"):
            return path, archived
    return None


@asynccontextmanager
async def restore_guard():
    global _restoring
    _restoring = True
    try:
        while any(lock.locked() for lock in list(_locks.values())):
            await asyncio.sleep(1)
        yield
    finally:
        _restoring = False


def name_key(name: str) -> str:
    return hashlib.sha1(name.encode()).hexdigest()[:12]


def name_from_key(key: str) -> str | None:
    for base in (SESSIONS_DIR, ARCHIVE_DIR):
        if not os.path.isdir(base):
            continue
        for f in os.listdir(base):
            if f.endswith(".session") and name_key(f[:-8]) == key:
                return f[:-8]
    return None


@asynccontextmanager
async def open_account(name: str):
    if _restoring:
        raise RuntimeError("Backup restore in progress, try again in a minute")
    async with account_lock(name):
        found = find_session(name)
        if not found:
            raise FileNotFoundError(f"Session {name} not found in sessions/ or archive/")
        client = make_client(found[0])
        await client.connect()
        try:
            yield client
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

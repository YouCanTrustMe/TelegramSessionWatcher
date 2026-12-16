import asyncio
import hashlib
import os
import re
from collections import defaultdict
from contextlib import asynccontextmanager
from pyrogram import Client, enums
from core.config import API_ID, API_HASH, SESSIONS_DIR, ARCHIVE_DIR, INVALID_DIR
from core.devices import load_device

_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_restoring = False


def account_lock(name: str) -> asyncio.Lock:
    return _locks[name]


def make_client(session_path: str) -> Client:
    return Client(session_path, api_id=API_ID, api_hash=API_HASH, **load_device(session_path))


CODE_VIA = {
    enums.SentCodeType.APP: "in the Telegram app (chat «Telegram» on the account's other sessions)",
    enums.SentCodeType.SMS: "by SMS",
    enums.SentCodeType.CALL: "by phone call",
    enums.SentCodeType.FLASH_CALL: "by flash call",
    enums.SentCodeType.MISSED_CALL: "by missed call (the code is the last digits of the calling number)",
    enums.SentCodeType.FRAGMENT_SMS: "via Fragment",
    enums.SentCodeType.EMAIL_CODE: "by email",
}


def normalize_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", (text or "").replace("(0)", ""))
    if digits.startswith("00"):
        digits = digits[2:]
    return digits if 7 <= len(digits) <= 15 else None


def build_session_name(phone: str, first: str | None, last: str | None) -> str:
    full = re.sub(r'[\s/\\:*?"<>|]', "", f"{first or ''}{last or ''}")
    return f"{phone}_{full}" if full else phone


def find_by_phone(phone: str) -> str | None:
    for base in (SESSIONS_DIR, ARCHIVE_DIR, INVALID_DIR):
        for f in os.listdir(base) if os.path.isdir(base) else []:
            name = f[:-8]
            if (f.endswith(".session") and not name.endswith("_invalid_done")
                    and normalize_phone(name.split("_", 1)[0]) == phone):
                return name
    return None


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

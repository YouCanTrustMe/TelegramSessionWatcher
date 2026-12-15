import asyncio
import os
from pyrogram import Client
from pyrogram.errors import SessionPasswordNeeded, PhoneCodeInvalid, PhoneCodeExpired
from core.config import API_ID, API_HASH, SESSIONS_DIR, DAILY_AUTH_LIMIT
from core import store
from core.devices import random_device, save_device
from core.logger import get_logger

log = get_logger(__name__)

async def add_account():
    store.init_db()
    if store.logins_today() >= DAILY_AUTH_LIMIT:
        print(f"⛔ Daily login limit reached ({DAILY_AUTH_LIMIT}). Try again tomorrow.")
        return
    phone = input("Phone number (with country code, e.g. +380XXXXXXXXX): ").strip()

    session_path = os.path.join(SESSIONS_DIR, phone)

    device = random_device()
    log.info(f"Auth device: {device['device_model']} / {device['system_version']}")
    client = Client(session_path, api_id=API_ID, api_hash=API_HASH, **device)

    await client.connect()

    try:
        sent = await client.send_code(phone)
        log.info(f"[{phone}] Code sent")
    except Exception as e:
        log.error(f"[{phone}] Failed to send code: {e}")
        await client.disconnect()
        return

    code = input("Enter the code from Telegram: ").strip()

    try:
        await client.sign_in(phone, sent.phone_code_hash, code)
    except PhoneCodeInvalid:
        log.error("Invalid code")
        await client.disconnect()
        return
    except PhoneCodeExpired:
        log.error("Code expired")
        await client.disconnect()
        return
    except SessionPasswordNeeded:
        password = input("Enter 2FA password: ").strip()
        try:
            await client.check_password(password)
        except Exception as e:
            log.error(f"Invalid 2FA password: {e}")
            await client.disconnect()
            return

    me = await client.get_me()
    first = me.first_name or ""
    last = me.last_name or ""
    full_name = f"{first}{last}".strip()

    await client.disconnect()

    phone_clean = phone.lstrip("+")
    new_name = f"{phone_clean}_{full_name}" if full_name else phone_clean
    new_base = os.path.join(SESSIONS_DIR, new_name)
    os.rename(f"{session_path}.session", f"{new_base}.session")
    save_device(new_base, device)

    store.add_account(new_name)
    store.record_login(new_name)
    log.info(f"Account saved: {new_name}.session")
    print(f"\n✅ Account added: {new_name}")

if __name__ == "__main__":
    asyncio.run(add_account())
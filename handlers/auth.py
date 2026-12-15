import os
import glob
import asyncio
from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery
from pyrogram.errors import SessionPasswordNeeded, PhoneCodeInvalid, PhoneCodeExpired, PasswordHashInvalid
from core.bot import bot, owner_filter
from core.config import API_ID, API_HASH, SESSIONS_DIR, OWNER_ID, DAILY_AUTH_LIMIT
from core.logger import get_logger
from handlers.common import pending_auth, pending_note, CANCEL_MARKUP, set_backup_task, move_session_files
from core.devices import random_device, save_device
from core import store
from services.security import apply_account_ttl

log = get_logger(__name__)

async def cleanup_pending(user_id: int):
    state = pending_auth.pop(user_id, None)
    if not state:
        return
    client = state.get("client")
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass
    session_path = state.get("session_path")
    if session_path:
        for ext in (".session", ".session-journal", ".device.json"):
            path = f"{session_path}{ext}"
            if os.path.exists(path):
                os.remove(path)
                log.info(f"Removed incomplete session file: {path}")


async def start_code_request(
    message: Message,
    phone: str,
    success_text: str,
    error_suffix: str = "",
    extra_state: dict | None = None,
) -> bool:
    session_path = os.path.join(SESSIONS_DIR, phone)

    done_today = store.logins_today()
    if done_today >= DAILY_AUTH_LIMIT:
        await cleanup_pending(OWNER_ID)
        await message.reply(
            f"⛔ Daily login limit reached: {done_today}/{DAILY_AUTH_LIMIT} accounts logged in today.\n"
            "Many logins from one server in a day look suspicious to Telegram — try again tomorrow.\n"
            "The limit is DAILY_AUTH_LIMIT in .env."
        )
        return False

    try:
        device = random_device()
        log.info(f"Auth device: {device['device_model']} / {device['system_version']}")
        auth_client = Client(session_path, api_id=API_ID, api_hash=API_HASH, **device)
        state = {"step": "phone", "client": auth_client, "session_path": session_path, "device": device}
        if extra_state:
            state.update(extra_state)
        pending_auth[OWNER_ID] = state
        await auth_client.connect()
        sent = await auth_client.send_code(phone)
        pending_auth[OWNER_ID].update({
            "step": "code",
            "phone": phone,
            "hash": sent.phone_code_hash,
        })
        await message.reply(success_text, reply_markup=CANCEL_MARKUP)
        return True
    except Exception as e:
        await cleanup_pending(OWNER_ID)
        await message.reply(f"❌ Error sending code: {e}{error_suffix}")
        return False


@bot.on_message(filters.command("add") & owner_filter)
async def add_account_cmd(client: Client, message: Message):
    if OWNER_ID in pending_auth:
        await cleanup_pending(OWNER_ID)
    pending_note.pop(OWNER_ID, None)
    await message.reply("Send phone number (e.g. +XXXXXXXXXXX):", reply_markup=CANCEL_MARKUP)
    pending_auth[OWNER_ID] = {"step": "phone"}


@bot.on_callback_query(filters.regex(r'^auth:cancel$'))
async def handle_auth_cancel(client: Client, callback: CallbackQuery):
    if OWNER_ID in pending_auth:
        await cleanup_pending(OWNER_ID)
        await callback.message.edit_text("❌ Cancelled. Incomplete session files removed.")
    elif OWNER_ID in pending_note:
        pending_note.pop(OWNER_ID, None)
        await callback.message.edit_text("❌ Note cancelled.")
    else:
        await callback.message.edit_text("Nothing to cancel.")
    await callback.answer()


@bot.on_message(owner_filter & filters.text & ~filters.regex(r'^/'))
async def handle_auth_input(client: Client, message: Message):
    if OWNER_ID not in pending_auth:
        from pyrogram import ContinuePropagation
        raise ContinuePropagation

    state = pending_auth[OWNER_ID]

    if state["step"] == "phone":
        phone = message.text.strip()
        phone_clean = phone.lstrip("+")
        existing = glob.glob(os.path.join(SESSIONS_DIR, f"{phone_clean}*.session"))
        if existing:
            name = os.path.basename(existing[0]).replace(".session", "")
            await message.reply(
                f"⚠️ Account with this number already exists: `{name}`\n\nArchive or delete it first.",
                reply_markup=CANCEL_MARKUP,
            )
            return
        await start_code_request(
            message,
            phone,
            success_text="Code sent. Enter the code from Telegram:",
            error_suffix="\n\nUse /add to try again.",
        )

    elif state["step"] == "code":
        code = message.text.strip()
        auth_client = state["client"]

        try:
            await auth_client.sign_in(state["phone"], state["hash"], code)
            await finish_auth(message, auth_client, state)
        except SessionPasswordNeeded:
            from pyrogram.raw.functions.account import GetPassword
            pwd_info = await auth_client.invoke(GetPassword())
            hint = pwd_info.hint or ""
            hint_text = f"\nHint: {hint}" if hint else ""
            pending_auth[OWNER_ID]["step"] = "2fa"
            await message.reply(f"Enter 2FA password:{hint_text}", reply_markup=CANCEL_MARKUP)
        except (PhoneCodeInvalid, PhoneCodeExpired):
            await message.reply("❌ Invalid or expired code. Please enter the code again:", reply_markup=CANCEL_MARKUP)
        except Exception as e:
            await cleanup_pending(OWNER_ID)
            await message.reply(f"❌ Error: {e}\n\nUse /add to try again.")

    elif state["step"] == "2fa":
        password = message.text.strip()
        auth_client = state["client"]

        try:
            await auth_client.check_password(password)
            await finish_auth(message, auth_client, state)
        except PasswordHashInvalid:
            await message.reply("❌ Wrong password. Try again:", reply_markup=CANCEL_MARKUP)
        except Exception as e:
            await cleanup_pending(OWNER_ID)
            await message.reply(f"❌ Error: {e}\n\nUse /add to try again.")


async def finish_auth(message: Message, auth_client: Client, state: dict):
    from handlers.backup import schedule_backup_after_add
    me = await auth_client.get_me()
    first = me.first_name or ""
    last = me.last_name or ""
    full_name = f"{first}{last}".strip()

    try:
        ttl_days = await apply_account_ttl(auth_client)
    except Exception as e:
        log.warning(f"Account TTL not set during auth: {e}")
        ttl_days = None

    await auth_client.disconnect()

    old_base = state["session_path"]
    phone = state["phone"]
    phone_clean = phone.lstrip("+")
    new_name = f"{phone_clean}_{full_name}" if full_name else phone_clean
    new_base = os.path.join(SESSIONS_DIR, new_name)
    move_session_files(old_base, new_base)

    device = state.get("device")
    if device:
        save_device(new_base, device)

    reauth_source = state.get("reauth_source")
    if reauth_source:
        move_session_files(reauth_source, f"{reauth_source}_done")
        log.info(f"Reauth complete, marked as done: {reauth_source}")
        store.mark_reauth(new_name)
    else:
        store.add_account(new_name)

    store.record_login(new_name)
    del pending_auth[OWNER_ID]
    log.info(f"Account added via bot: {new_name} ({store.logins_today()}/{DAILY_AUTH_LIMIT} today)")
    ttl_line = f"\n🗓 Inactivity TTL: {ttl_days}d" if ttl_days else "\n⚠️ TTL not set"
    limit_line = f"\n📊 Logins today: {store.logins_today()}/{DAILY_AUTH_LIMIT}"
    await message.reply(f"✅ Account added: `{new_name}`{ttl_line}{limit_line}\n⏳ Backup in 3 minutes...")

    set_backup_task(asyncio.create_task(schedule_backup_after_add()))
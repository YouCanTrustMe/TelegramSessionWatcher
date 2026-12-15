import html
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.raw.functions.account import ResetAuthorization, DeclinePasswordReset
from core.bot import bot, owner_filter
from core.logger import get_logger
from core import store
from services.security import apply_privacy
from services.tg import name_from_key, open_account

log = get_logger(__name__)


def _without_button(markup: InlineKeyboardMarkup | None, data: str) -> InlineKeyboardMarkup | None:
    if not markup:
        return None
    rows = [row for row in markup.inline_keyboard if not any(b.callback_data == data for b in row)]
    return InlineKeyboardMarkup(rows) if rows else None


async def _resolve(callback: CallbackQuery, key: str) -> str | None:
    name = name_from_key(key)
    if not name:
        await callback.answer("Account not found in sessions/ or archive/", show_alert=True)
    return name


async def _reply(callback: CallbackQuery, text: str):
    await callback.message.reply(text, parse_mode=ParseMode.HTML, quote=True)


@bot.on_callback_query(filters.regex(r"^sec_priv:") & owner_filter)
async def cb_apply_privacy(client: Client, callback: CallbackQuery):
    name = await _resolve(callback, callback.data.split(":", 1)[1])
    if not name:
        return
    await callback.answer("Applying privacy…")
    try:
        async with open_account(name) as acc:
            await apply_privacy(acc)
    except Exception as e:
        log.error(f"[{name}] Apply privacy failed: {e}")
        await _reply(callback, f"❌ Privacy not applied for <b>{html.escape(name)}</b>: {html.escape(str(e))}")
        return

    sec = store.get_security(name)
    sec["flags"]["privacy_ok"] = True
    store.save_security(name, sec["known_auths"], sec["flags"], sec["profile"], audited=False)
    log.info(f"[{name}] Privacy applied via button")
    await callback.message.edit_reply_markup(_without_button(callback.message.reply_markup, callback.data))
    await _reply(callback, f"✅ Privacy applied for <b>{html.escape(name)}</b>")


@bot.on_callback_query(filters.regex(r"^sec_kill:") & owner_filter)
async def cb_kill_ask(client: Client, callback: CallbackQuery):
    _, key, auth_hash = callback.data.split(":", 2)
    name = await _resolve(callback, key)
    if not name:
        return
    await callback.answer()
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Yes, terminate", callback_data=f"sec_killok:{key}:{auth_hash}"),
        InlineKeyboardButton("❌ No", callback_data="sec_cancel"),
    ]])
    await callback.message.reply(
        f"Terminate this session on <b>{html.escape(name)}</b>?\n"
        "If it was you logging in, press No.",
        parse_mode=ParseMode.HTML, quote=True, reply_markup=markup,
    )


@bot.on_callback_query(filters.regex(r"^sec_killok:") & owner_filter)
async def cb_kill_confirm(client: Client, callback: CallbackQuery):
    _, key, auth_hash = callback.data.split(":", 2)
    name = await _resolve(callback, key)
    if not name:
        return
    await callback.answer("Terminating…")
    try:
        async with open_account(name) as acc:
            await acc.invoke(ResetAuthorization(hash=int(auth_hash)))
    except Exception as e:
        hint = ""
        if "FRESH_RESET_AUTHORISATION_FORBIDDEN" in str(e):
            hint = "\nTelegram does not allow a session younger than 24h to terminate others."
        log.error(f"[{name}] Terminate session failed: {e}")
        await callback.message.edit_text(
            f"❌ Could not terminate the session on <b>{html.escape(name)}</b>: "
            f"{html.escape(str(e))}{hint}",
            parse_mode=ParseMode.HTML,
        )
        return
    log.info(f"[{name}] Foreign session {auth_hash} terminated via button")
    await callback.message.edit_text(
        f"✅ Session terminated on <b>{html.escape(name)}</b>", parse_mode=ParseMode.HTML
    )


@bot.on_callback_query(filters.regex(r"^sec_cancel$") & owner_filter)
async def cb_cancel(client: Client, callback: CallbackQuery):
    await callback.answer()
    await callback.message.edit_text("Cancelled — the session was kept.")


@bot.on_callback_query(filters.regex(r"^sec_noreset:") & owner_filter)
async def cb_decline_reset(client: Client, callback: CallbackQuery):
    name = await _resolve(callback, callback.data.split(":", 1)[1])
    if not name:
        return
    await callback.answer("Declining…")
    try:
        async with open_account(name) as acc:
            await acc.invoke(DeclinePasswordReset())
    except Exception as e:
        log.error(f"[{name}] Decline 2FA reset failed: {e}")
        await _reply(callback, f"❌ Could not decline the 2FA reset on <b>{html.escape(name)}</b>: "
                               f"{html.escape(str(e))}")
        return
    log.info(f"[{name}] 2FA reset declined via button")
    await callback.message.edit_reply_markup(_without_button(callback.message.reply_markup, callback.data))
    await _reply(callback, f"✅ 2FA reset declined for <b>{html.escape(name)}</b> — the password stays.")

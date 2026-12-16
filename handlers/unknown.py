from pyrogram import Client, filters
from pyrogram.types import Message, BotCommand
from core.bot import bot, owner_filter
from core.logger import get_logger

log = get_logger(__name__)

BOT_COMMANDS = [
    ("status", "Status & batches"),
    ("list", "Accounts"),
    ("add", "Add account"),
    ("log", "Today's log"),
    ("load", "Server load"),
    ("cooldown", "Pause checks"),
    ("backup", "Backup now"),
    ("restore", "Restore backup"),
    ("exit", "Stop bot"),
]
KNOWN_COMMANDS = {c for c, _ in BOT_COMMANDS}


async def set_bot_commands():
    try:
        await bot.set_bot_commands([BotCommand(c, d) for c, d in BOT_COMMANDS])
    except Exception as e:
        log.warning(f"Could not set bot commands: {e}")


async def _is_unknown_command(_, __, message: Message) -> bool:
    text = message.text or ""
    if not text.startswith("/"):
        return False
    cmd = text.split(maxsplit=1)[0][1:].split("@", 1)[0].lower()
    return bool(cmd) and cmd not in KNOWN_COMMANDS


unknown_command_filter = filters.create(_is_unknown_command)


@bot.on_message(owner_filter & unknown_command_filter)
async def unknown_command(client: Client, message: Message):
    cmds = ", ".join(f"/{c}" for c, _ in BOT_COMMANDS)
    await message.reply(f"❓ Unknown command.\n\nAvailable: {cmds}")

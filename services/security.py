import hashlib
import html
from datetime import datetime, timedelta
from pyrogram import Client
from pyrogram.errors import AuthKeyUnregistered, SessionRevoked, UserDeactivated, UserDeactivatedBan, FloodWait
from pyrogram.raw import types as rt
from pyrogram.raw.functions.account import (
    GetAuthorizations, GetPassword, GetPrivacy, SetPrivacy, GetAccountTTL, SetAccountTTL,
)
from pyrogram.raw.functions.help import GetAppConfig
from pyrogram.raw.functions.users import GetFullUser
from core.bot import send_html_notification
from core.logger import get_logger
from core import store
from services.tg import name_key

log = get_logger(__name__)

AUDIT_INTERVAL = timedelta(days=7)
TTL_DAYS_CANDIDATES = (730, 548, 365)
TTL_MIN_DAYS = 365
REPORT_CHUNK = 3900

_BASE_LABEL = {"all": "Everybody", "contacts": "My contacts", "nobody": "Nobody"}
_BASE_RULE = {
    "all": rt.InputPrivacyValueAllowAll,
    "contacts": rt.InputPrivacyValueAllowContacts,
    "nobody": rt.InputPrivacyValueDisallowAll,
}

PRIVACY_TARGET = (
    ("Last seen", rt.InputPrivacyKeyStatusTimestamp, "nobody"),
    ("Phone number", rt.InputPrivacyKeyPhoneNumber, "nobody"),
    ("Find me by number", rt.InputPrivacyKeyAddedByPhone, "contacts"),
    ("Profile photo", rt.InputPrivacyKeyProfilePhoto, "all"),
    ("Group invites", rt.InputPrivacyKeyChatInvite, "all"),
)

_PASSTHROUGH = (AuthKeyUnregistered, SessionRevoked, UserDeactivated, UserDeactivatedBan, FloodWait)


class _Report:
    def __init__(self):
        self.items: list[str] = []
        self.buttons: list[list[dict]] = []
        self.loud = False

    def add(self, text: str, loud: bool = True):
        self.items.append(text)
        self.loud = self.loud or loud

    def button(self, text: str, data: str):
        self.buttons.append([{"text": text, "callback_data": data}])


DORMANT_DAYS = 30


def _title(name: str) -> str:
    if "_" in name:
        phone, display = name.split("_", 1)
        return f"🔐 <b>{html.escape(display)}</b> (+{phone})"
    return f"🔐 <b>+{html.escape(name)}</b>"


def _ts(unix: int | None) -> str:
    return datetime.fromtimestamp(unix).strftime("%d.%m.%Y %H:%M") if unix else "?"


def _json(v):
    if isinstance(v, rt.JsonObject):
        return {item.key: _json(item.value) for item in v.value}
    if isinstance(v, rt.JsonArray):
        return [_json(x) for x in v.value]
    if isinstance(v, (rt.JsonString, rt.JsonNumber, rt.JsonBool)):
        return v.value
    return None


def _rules_base(rules) -> tuple[str, bool]:
    names = {type(r).__name__ for r in rules}
    exceptions = bool(names & {"PrivacyValueAllowUsers", "PrivacyValueDisallowUsers",
                               "PrivacyValueAllowChatParticipants", "PrivacyValueDisallowChatParticipants"})
    if "PrivacyValueAllowAll" in names:
        return "all", exceptions
    if "PrivacyValueAllowContacts" in names:
        return "contacts", exceptions
    return "nobody", exceptions


def _format_auth(a) -> str:
    app = f"{a.app_name} {a.app_version}".strip()
    if not a.official_app:
        app += " ⚠️ unofficial app"
    place = ", ".join(x for x in (a.country, a.region) if x)
    lines = [
        f"📱 {html.escape(a.device_model)} · {html.escape(a.platform)} {html.escape(a.system_version)}".rstrip(),
        f"💬 {html.escape(app)}",
        f"🌍 {html.escape(place or '?')} · {html.escape(a.ip or '?')}",
        f"🕒 last active {_ts(a.date_active)} · logged in {_ts(a.date_created)}",
    ]
    if a.password_pending:
        lines.append("🚨 <b>Waiting for the 2FA password — they already have the login code!</b>")
    return "\n".join(lines)


async def apply_account_ttl(client: Client, current: int = 0) -> int | None:
    for days in TTL_DAYS_CANDIDATES:
        if days <= current:
            break
        try:
            await client.invoke(SetAccountTTL(ttl=rt.AccountDaysTTL(days=days)))
            log.info(f"Account self-destruct TTL set to {days} days")
            return days
        except _PASSTHROUGH:
            raise
        except Exception as e:
            log.warning(f"SetAccountTTL({days}) rejected: {e}")
    return None


async def apply_privacy(client: Client):
    for _, key_cls, base in PRIVACY_TARGET:
        await client.invoke(SetPrivacy(key=key_cls(), rules=[_BASE_RULE[base]()]))


async def _step(name: str, label: str, coro):
    try:
        return await coro
    except _PASSTHROUGH:
        raise
    except Exception as e:
        log.warning(f"[{name}] security step '{label}' failed: {e}")
        return None


async def _frozen_info(client: Client) -> dict | None:
    cfg = await client.invoke(GetAppConfig(hash=0))
    data = _json(getattr(cfg, "config", None))
    if not isinstance(data, dict) or not data.get("freeze_since_date"):
        return {}
    return {
        "since": data.get("freeze_since_date"),
        "until": data.get("freeze_until_date"),
        "appeal": data.get("freeze_appeal_url"),
    }


def _check_flag(r: _Report, flags: dict, key: str, value: bool, on: str, off: str):
    old = flags.get(key)
    if value and not old:
        r.add(on)
    elif not value and old:
        r.add(off, loud=False)
    flags[key] = value


async def run(client: Client, name: str, me, full: bool):
    sec = store.get_security(name)
    flags = dict(sec["flags"])
    profile = dict(sec["profile"])
    known = sec["known_auths"]
    key = name_key(name)
    r = _Report()

    restriction = ", ".join(f"{x.platform}: {x.reason}" for x in (me.restrictions or []))
    _check_flag(r, flags, "restricted", bool(me.is_restricted),
                      f"⛔ <b>Account RESTRICTED by Telegram</b> {html.escape(restriction)}".rstrip(),
                      "✅ Restriction lifted")
    _check_flag(r, flags, "scam", bool(me.is_scam),
                      "⛔ <b>Telegram marked the account as SCAM</b>", "✅ SCAM mark removed")
    _check_flag(r, flags, "fake", bool(me.is_fake),
                      "⛔ <b>Telegram marked the account as FAKE</b>", "✅ FAKE mark removed")

    frozen = await _step(name, "frozen", _frozen_info(client))
    if frozen is not None:
        detail = ""
        if frozen:
            detail = f"\nsince {_ts(frozen['since'])}, until {_ts(frozen['until'])}"
            if frozen.get("appeal"):
                detail += f"\nAppeal: {html.escape(frozen['appeal'])}"
        _check_flag(r, flags, "frozen", bool(frozen),
                          f"🧊 <b>Account FROZEN by Telegram</b>{detail}", "✅ Account is no longer frozen")

    pwd = await _step(name, "password", client.invoke(GetPassword()))
    if pwd is not None:
        old_has = flags.get("has_2fa")
        if not pwd.has_password:
            if old_has:
                r.add("🚨 <b>2FA password was REMOVED</b>")
            elif old_has is None:
                r.add("⚠️ No 2FA password — the account is easy to hijack", loud=False)
        elif old_has is False:
            r.add("✅ 2FA password enabled", loud=False)
        flags["has_2fa"] = bool(pwd.has_password)

        salt = getattr(pwd.current_algo, "salt1", None) if pwd.has_password else None
        fp = hashlib.sha1(salt).hexdigest()[:12] if salt else None
        if fp and flags.get("pwd_fp") and fp != flags["pwd_fp"]:
            r.add("🚨 <b>2FA password was CHANGED</b>")
        flags["pwd_fp"] = fp

        old_rec = flags.get("has_recovery")
        if old_rec is not None and bool(pwd.has_recovery) != old_rec:
            r.add("🚨 <b>2FA recovery email was ADDED</b>" if pwd.has_recovery
                  else "🔐 2FA recovery email was removed")
        flags["has_recovery"] = bool(pwd.has_recovery)

        if pwd.pending_reset_date:
            r.add(f"🚨 <b>2FA reset requested</b> — the password will be dropped on "
                  f"{_ts(pwd.pending_reset_date)}. Someone may be taking over the account.")
            r.button("🛑 Decline 2FA reset", f"sec_noreset:{key}")
        elif flags.get("reset_pending"):
            r.add("✅ 2FA reset request is gone", loud=False)
        flags["reset_pending"] = bool(pwd.pending_reset_date)

    auth_details = None
    auths = await _step(name, "authorizations", client.invoke(GetAuthorizations()))
    if auths is not None:
        others = [a for a in auths.authorizations if not a.current]
        if known is None:
            if others:
                r.add(f"ℹ️ Other active sessions besides TSW: {len(others)}", loud=False)
                for a in others:
                    r.add(_format_auth(a), loud=False)
        prev_details = store.get_account_auth_details(name)
        prev_active = {s.get("hash"): s.get("active") for s in prev_details.get("sessions", [])}
        prev_checked = datetime.fromisoformat(prev_details["checked"]).timestamp() if prev_details else 0
        if known is not None:
            for a in others:
                if a.hash not in known:
                    r.add(f"🚨 <b>New login to the account</b>\n{_format_auth(a)}")
                    r.button(f"🚫 Terminate {a.device_model}"[:60], f"sec_kill:{key}:{a.hash}")
                    continue
                prev = prev_active.get(a.hash)
                if (prev and a.date_active and a.date_active > prev
                        and prev_checked - prev >= DORMANT_DAYS * 86400):
                    idle = (a.date_active - prev) // 86400
                    r.add(f"⚠️ <b>Dormant session became active</b> after {idle} days\n{_format_auth(a)}")
                    r.button(f"🚫 Terminate {a.device_model}"[:60], f"sec_kill:{key}:{a.hash}")
        moved = [a for a in others if prev_active.get(a.hash) != a.date_active]
        for a in moved:
            log.info(f"[{name}] session {a.device_model} ({a.country}) last active {_ts(a.date_active)}")
        known = [a.hash for a in others]
        flags["other_sessions"] = len(others)
        auth_details = {
            "checked": datetime.now().isoformat(timespec="minutes"),
            "sessions": [
                {
                    "device": a.device_model, "platform": f"{a.platform} {a.system_version}".strip(),
                    "app": f"{a.app_name} {a.app_version}".strip(), "official": bool(a.official_app),
                    "place": ", ".join(x for x in (a.country, a.region) if x), "ip": a.ip,
                    "created": a.date_created, "active": a.date_active, "hash": a.hash,
                }
                for a in sorted(others, key=lambda x: x.date_active or 0, reverse=True)
            ],
        }

    current = {
        "name": " ".join(x for x in (me.first_name, me.last_name) if x),
        "username": me.username or "",
    }

    if full:
        ttl = await _step(name, "ttl", client.invoke(GetAccountTTL()))
        if ttl is not None:
            days = ttl.days
            if days < TTL_DAYS_CANDIDATES[0]:
                new_days = await _step(name, "set ttl", apply_account_ttl(client, current=days))
                if new_days:
                    r.add(f"🗓 Inactivity self-destruct: {days} → {new_days} days", loud=False)
                    days = new_days
                elif days < TTL_MIN_DAYS:
                    r.add(f"⚠️ Inactivity self-destruct is only {days} days and could not be raised")
            flags["ttl_days"] = days

        diffs = []
        for label, key_cls, base in PRIVACY_TARGET:
            rules = await _step(name, f"privacy {label}", client.invoke(GetPrivacy(key=key_cls())))
            if rules is None:
                continue
            cur_base, exceptions = _rules_base(rules.rules)
            if cur_base != base:
                cur = _BASE_LABEL[cur_base] + (" (+exceptions)" if exceptions else "")
                diffs.append(f"• {label}: {cur} → <b>{_BASE_LABEL[base]}</b>")
        if diffs:
            r.add("🛡 Privacy differs from the target:\n" + "\n".join(diffs), loud=False)
            r.button("✅ Apply privacy", f"sec_priv:{key}")
        flags["privacy_ok"] = not diffs

        full_user = await _step(name, "bio", client.invoke(GetFullUser(id=rt.InputUserSelf())))
        if full_user is not None:
            current["bio"] = full_user.full_user.about or ""
        photos = await _step(name, "photos", client.get_chat_photos_count("me"))
        if photos is not None:
            current["photos"] = photos

    labels = {"name": "Name", "username": "Username", "bio": "Bio", "photos": "Avatars"}
    changes = [
        f"• {labels[k]}: {html.escape(str(profile[k]) or '—')} → <b>{html.escape(str(v) or '—')}</b>"
        for k, v in current.items() if k in profile and profile[k] != v
    ]
    if changes:
        r.add("✏️ <b>Profile changed</b> (not by TSW):\n" + "\n".join(changes))
    profile.update(current)

    if r.items and not await _send_report(name, r):
        log.error(f"[{name}] security report not delivered, state kept for the next check")
        return
    store.save_security(name, known, flags, profile, audited=full, auth_details=auth_details)
    if auth_details:
        store.log_auth_activity(name, [s for s in auth_details["sessions"]
                                       if prev_active.get(s["hash"]) != s["active"]])


async def _send_report(name: str, r: _Report) -> bool:
    log.info(f"[{name}] security report: {len(r.items)} item(s)")
    chunks, current = [], _title(name)
    for item in r.items:
        if len(current) + len(item) + 2 > REPORT_CHUNK:
            chunks.append(current)
            current = _title(name) + " (cont.)"
        current += "\n\n" + item
    chunks.append(current)
    markup = {"inline_keyboard": r.buttons} if r.buttons else None
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        silent = not r.loud or i > 0
        if not await send_html_notification(chunk, silent=silent, reply_markup=markup if last else None):
            return False
    return True


def _day(unix: int | None) -> str:
    return datetime.fromtimestamp(unix).strftime("%Y-%m-%d %H:%M") if unix else "?"


def build_sessions_report(accounts: list[tuple[str, str]]) -> str:
    details = store.get_auth_details()
    out = [f"TSW sessions report — {datetime.now().strftime('%Y-%m-%d %H:%M')}",
           "Sessions other than TSW itself, most recently active first.", ""]
    for name, folder in accounts:
        phone, display = name.split("_", 1) if "_" in name else (name, "")
        out.append(f"+{phone}  {display}  [{folder}]")
        d = details.get(name)
        if not d:
            out.append("   no data yet (appears after the next check)")
        elif not d["sessions"]:
            out.append(f"   only TSW is logged in (checked {d['checked'].replace('T', ' ')})")
        else:
            for s in d["sessions"]:
                app = s["app"] + ("" if s["official"] else " (unofficial)")
                out.append(f"   • {s['device']} · {s['platform']} · {app}")
                out.append(f"     last active {_day(s['active'])} · logged in {_day(s['created'])} · "
                           f"{s['place'] or '?'} {s['ip'] or ''}".rstrip())
                history = store.get_auth_activity(name, s["hash"]) if s.get("hash") else []
                if len(history) > 1:
                    out.append("     seen active: " + ", ".join(_day(t) for t in history))
            out.append(f"   (checked {d['checked'].replace('T', ' ')})")
        out.append("")
    return "\n".join(out)


def last_known_state(name: str) -> str:
    sec = store.get_security(name)
    f = sec["flags"]
    details = store.get_account_auth_details(name)
    acc = store.get_account(name) or {}
    lines = []
    if details:
        lines.append(f"Last OK check: {details['checked'].replace('T', ' ')}")
    if acc.get("last_unread"):
        lines.append(f"Last unread: {str(acc['last_unread']).replace('T', ' ')[:16]}")
    marks = [label for k, label in (("frozen", "frozen"), ("restricted", "restricted"),
                                    ("scam", "scam"), ("fake", "fake")) if f.get(k)]
    if f:
        lines.append("Before that: " + (", ".join(marks) if marks else "no Telegram restrictions seen")
                     + f", other sessions: {f.get('other_sessions', '?')}")
    return "\n".join(lines)


def info_lines(name: str) -> list[str]:
    sec = store.get_security(name)
    f = sec["flags"]
    if not f:
        return []
    marks = [label for k, label in (("frozen", "🧊 frozen"), ("restricted", "⛔ restricted"),
                                    ("scam", "⛔ scam"), ("fake", "⛔ fake"),
                                    ("reset_pending", "🚨 2FA reset pending")) if f.get(k)]
    two_fa = "✅" if f.get("has_2fa") else "❌"
    lines = [f"2FA: {two_fa} · Other sessions: `{f.get('other_sessions', '?')}`"]
    if "ttl_days" in f:
        lines.append(f"Self-destruct TTL: `{f['ttl_days']}d` · Privacy: {'✅' if f.get('privacy_ok') else '⚠️'}")
    if marks:
        lines.append("Status: " + ", ".join(marks))
    if sec["last_audit"]:
        lines.append(f"Last audit: `{sec['last_audit'].strftime('%Y-%m-%d %H:%M')}`")
    return lines

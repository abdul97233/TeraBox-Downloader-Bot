import asyncio
import json
import logging
import os
import subprocess
import sys
import time
import datetime
from uuid import uuid4

import redis
import telethon
import telethon.tl.types
from telethon import TelegramClient, events
from telethon import Button
from telethon.tl.functions.messages import ForwardMessagesRequest
from telethon.types import Message, UpdateNewMessage

from cansend import CanSend
from utils.jobs import (
    register_job, unregister_job, sweep_finished,
    claim_inflight, release_inflight, add_waiter, pop_waiters,
)
from config import *
from terabox import get_files, get_fallback_files

# Fallback defaults if config.py is missing new variables
if "FREE_DOWNLOAD_LIMIT" not in globals():
    FREE_DOWNLOAD_LIMIT = 3
if "PREMIUM_DOWNLOAD_LIMIT" not in globals():
    PREMIUM_DOWNLOAD_LIMIT = 0
if "MAX_FILES_PER_REQUEST" not in globals():
    MAX_FILES_PER_REQUEST = 1
if "FREE_MAX_FILE_SIZE_MB" not in globals():
    FREE_MAX_FILE_SIZE_MB = 200
if "DOWNLOAD_COOLDOWN_SECONDS" not in globals():
    DOWNLOAD_COOLDOWN_SECONDS = 10

# --- Round-robin load balancer for TG_API_BASES ---
if "TG_API_BASES" not in globals():
    # Fallback to single base if not configured
    TG_API_BASES = [TG_API_BASE] if "TG_API_BASE" in globals() else []
from tools import set_ttl_bases
set_ttl_bases(TG_API_BASES)


def apply_free_download_limit(value):
    """Set the global free hourly download limit (0 = unlimited)."""
    global FREE_DOWNLOAD_LIMIT
    value = int(value)
    FREE_DOWNLOAD_LIMIT = value
    try:
        import config
        config.FREE_DOWNLOAD_LIMIT = value
    except Exception:
        pass
    try:
        db.set("free_download_limit", value)
    except Exception:
        pass
    return value


def apply_free_max_file_size_mb(value):
    """Set the free-tier per-file size limit in MB."""
    global FREE_MAX_FILE_SIZE_MB
    value = int(value)
    FREE_MAX_FILE_SIZE_MB = value
    try:
        import config
        config.FREE_MAX_FILE_SIZE_MB = value
    except Exception:
        pass
    try:
        db.set("free_max_file_size_mb", value)
    except Exception:
        pass
    return value


def apply_max_files(value):
    """Set how many files a free user may request per link (1 = one at a time)."""
    global MAX_FILES_PER_REQUEST
    value = int(value)
    MAX_FILES_PER_REQUEST = value
    try:
        import config
        config.MAX_FILES_PER_REQUEST = value
    except Exception:
        pass
    try:
        db.set("max_files_per_request", value)
    except Exception:
        pass
    return value


from tools import (
    add_watermark,
    bytesio_from_file,
    caption_name,
    convert_seconds,
    download_file,
    download_image_to_bytesio,
    escape_markdown,
    extract_code_from_url,
    get_formatted_size,
    get_video_info,
    get_urls_from_string,
    is_user_on_chat,
    send_document_via_api,
    VIDEO_EXTENSIONS,
    PHOTO_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
)

bot = TelegramClient("tele", API_ID, API_HASH)

LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("bot")

db = redis.Redis(
    host=HOST,
    port=PORT,
    password=PASSWORD,
    decode_responses=True,
)

# Persisted free-tier limits (survive restarts + /update)
for _limit_key, _limit_setter in (
    ("free_download_limit", apply_free_download_limit),
    ("free_max_file_size_mb", apply_free_max_file_size_mb),
    ("max_files_per_request", apply_max_files),
):
    try:
        _saved_limit = db.get(_limit_key)
        if _saved_limit is not None:
            _limit_setter(int(_saved_limit))
    except Exception:
        pass

# Persisted storage-chat override (/setstorage) — survives restarts + /update.
CHAT_ID_DEFAULT = PRIVATE_CHAT_ID
try:
    _saved_storage = db.get("storage_chat_id")
    if _saved_storage:
        PRIVATE_CHAT_ID = int(_saved_storage)
except Exception as e:
    try:
        log.warning(f"storage override not applied: {e}")
    except Exception:
        pass

PREMIUM_SET_KEY = "premium_users"       # Redis SET — legacy, kept for /demote_all_premium
PREMIUM_EXPIRY_KEY = "premium_expiry"   # Redis HASH — user_id → expiry timestamp
BANNED_USERS_KEY = "banned_users"       # Redis SET — banned user IDs
HISTORY_KEY = "download_history"        # Redis HASH — user_id → JSON list of downloads
STATS_KEY = "bot_stats"                 # Redis HASH — total_downloads, total_users
BANNED_SET_KEY = "banned_users_set"
AUDIT_LOG_KEY = "audit_log"            # Redis LIST — recent admin actions
MAINTENANCE_KEY = "maintenance_mode"    # Redis STRING — "1" = maintenance on
COOLDOWN_KEY = "download_cooldown"     # Redis STRING — user_id → timestamp
DYNAMIC_ADMINS_KEY = "dynamic_admins"  # Redis SET — dynamically added admin IDs
CUSTOM_TAGS_KEY = "custom_tags"        # Redis HASH — user_id → custom tag
GC_USED_KEY = "gc_used"                # Redis HASH — code → "user_id:timestamp:days"
PARALLEL_DOWNLOADS = 5
download_semaphore = asyncio.Semaphore(PARALLEL_DOWNLOADS)

# ---- Modular packages (multi-file layout; safe fallbacks if missing) ----
try:
    from utils.tags import (
        resolve_custom_tag as _resolve_custom_tag,
        clear_tag_entry as _clear_tag_entry,
    )
    from utils.premium import revoke_premium_entry as _revoke_premium_entry
    from commands.user_status import fetch_user_stats as _fetch_user_stats
    _MODULAR_UTILS = True
except Exception as _mod_err:
    _MODULAR_UTILS = False
    _mod_err = _mod_err  # kept for debugging via logs if needed


# ==================== DYNAMIC ADMIN SYSTEM ====================

def is_admin(user_id):
    """Check if user is admin (config + dynamic)."""
    uid = int(user_id)
    if uid in ADMINS:
        return True
    return db.sismember(DYNAMIC_ADMINS_KEY, str(uid))


def get_all_admins():
    """Return all admin IDs (config + dynamic)."""
    dynamic = db.smembers(DYNAMIC_ADMINS_KEY)
    all_admins = set(ADMINS)
    for uid in dynamic:
        all_admins.add(int(uid))
    return all_admins


def add_admin(user_id):
    """Add admin dynamically."""
    db.sadd(DYNAMIC_ADMINS_KEY, str(user_id))


def remove_admin(user_id):
    """Remove dynamic admin (can't remove config admins)."""
    db.srem(DYNAMIC_ADMINS_KEY, str(user_id))


def grant_premium(user_id, days):
    """Grant premium to user for N days from now."""
    import time as _time
    expiry = int(_time.time()) + (days * 86400)
    db.hset(PREMIUM_EXPIRY_KEY, str(user_id), expiry)
    db.sadd(PREMIUM_SET_KEY, str(user_id))
    for _flag in ("reminder_3d", "reminder_1d", "reminder_expired"):
        try:
            db.delete(f"{_flag}:{user_id}")
        except Exception:
            pass


def revoke_premium(user_id):
    """Revoke premium from user (also clears gift-card tag)."""
    if _MODULAR_UTILS:
        try:
            _revoke_premium_entry(
                db, PREMIUM_EXPIRY_KEY, PREMIUM_SET_KEY, user_id,
                custom_tags_key=CUSTOM_TAGS_KEY, owner_id=OWNER_ID,
                is_admin_fn=is_admin,
            )
            return
        except Exception:
            pass
    db.hdel(PREMIUM_EXPIRY_KEY, str(user_id))
    db.srem(PREMIUM_SET_KEY, str(user_id))
    # End-to-end tag cleanup: never leave a stale gift-card tag behind.
    try:
        if int(user_id) != int(OWNER_ID) and not is_admin(user_id):
            db.hdel(CUSTOM_TAGS_KEY, str(user_id))
    except Exception:
        pass


def is_premium_user(user_id):
    """Check if user has active premium (not expired)."""
    import time as _time
    uid = str(user_id)
    if not db.hexists(PREMIUM_EXPIRY_KEY, uid):
        return False
    expiry = int(db.hget(PREMIUM_EXPIRY_KEY, uid) or 0)
    if _time.time() >= expiry:
        revoke_premium(user_id)
        return False
    return True


def get_premium_remaining(user_id):
    """Return remaining premium seconds, or 0."""
    import time as _time
    uid = str(user_id)
    expiry = int(db.hget(PREMIUM_EXPIRY_KEY, uid) or 0)
    remaining = expiry - int(_time.time())
    return max(remaining, 0)


def get_all_premium_users():
    """Return list of active premium user IDs."""
    return db.smembers(PREMIUM_SET_KEY)


def get_custom_tag(user_id):
    """Get custom tag for a user. Auto-sets owner/admin tags.
    Auto-removes tag if premium expired (delegates to utils/tags.py)."""
    if _MODULAR_UTILS:
        try:
            return _resolve_custom_tag(
                db, CUSTOM_TAGS_KEY, user_id, owner_id=OWNER_ID,
                is_admin_fn=is_admin, is_premium_fn=is_premium_user,
            )
        except Exception:
            pass
    uid = str(user_id)
    is_prem = is_premium_user(user_id)
    if user_id == OWNER_ID:
        tag = db.hget(CUSTOM_TAGS_KEY, uid) or "OWNER"
        db.hset(CUSTOM_TAGS_KEY, uid, tag)
        return tag
    if is_admin(user_id):
        tag = db.hget(CUSTOM_TAGS_KEY, uid) or "ADMIN"
        db.hset(CUSTOM_TAGS_KEY, uid, tag)
        return tag
    if not is_prem:
        db.hdel(CUSTOM_TAGS_KEY, uid)
        return ""
    tag = db.hget(CUSTOM_TAGS_KEY, uid)
    return tag if tag else ""


def set_custom_tag(user_id, tag):
    """Set custom tag for a user."""
    db.hset(CUSTOM_TAGS_KEY, str(user_id), tag)


def log_audit(action, admin_id, details=""):
    """Log admin action to Redis audit trail."""
    import json as _json
    entry = _json.dumps({
        "action": action,
        "admin": admin_id,
        "details": details,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    db.lpush(AUDIT_LOG_KEY, entry)
    db.ltrim(AUDIT_LOG_KEY, 0, 999)  # keep last 1000 entries


def is_maintenance():
    """Check if bot is in maintenance mode."""
    return db.get(MAINTENANCE_KEY) == "1"


def check_cooldown(user_id):
    """Check if user is on cooldown. Returns remaining seconds or 0."""
    try:
        last = db.get(f"{COOLDOWN_KEY}_{user_id}")
        if not last:
            return 0
        elapsed = time.time() - float(last)
    except Exception:
        return 0
    if elapsed < DOWNLOAD_COOLDOWN_SECONDS:
        return int(DOWNLOAD_COOLDOWN_SECONDS - elapsed)
    return 0


def set_cooldown(user_id):
    """Set download cooldown for user."""
    db.set(f"{COOLDOWN_KEY}_{user_id}", time.time(), ex=DOWNLOAD_COOLDOWN_SECONDS + 5)


try:
    _NO_BUTTONS = telethon.tl.types.ReplyInlineMarkup(rows=[])
except Exception:
    _NO_BUTTONS = None


def _note_flood(e):
    """Record a FloodWait so all progress edits back off account-wide."""
    try:
        if type(e).__name__ == "FloodWaitError":
            from utils.flood import note_flood
            note_flood(getattr(e, "seconds", 60))
    except Exception:
        pass


def _edits_paused():
    try:
        from utils.flood import edits_blocked
        return edits_blocked()
    except Exception:
        return False


def _record_dl(uid, size, link, ok=True):
    """Stats hook: analytics pack when loaded, minimal fallback otherwise."""
    try:
        fn = globals().get("_track_dl")
        if callable(fn):
            fn(db, uid, size, link, ok)
        elif ok:
            db.hincrby(f"user_stats_{uid}", "total", 1)
    except Exception:
        pass

# Define /info and /id commands to display user information
@bot.on(
    events.NewMessage(
        pattern="/info",
        incoming=True,
        outgoing=False,
    )
)
@bot.on(
    events.NewMessage(
        pattern="/id",
        incoming=True,
        outgoing=False,
    )
)
async def user_info(m: UpdateNewMessage):
    import time as _time
    from datetime import datetime

    user_id = m.sender_id
    name = m.sender.first_name
    username = m.sender.username if m.sender.username else "-"

    if is_premium_user(user_id):
        remaining = get_premium_remaining(user_id)
        if remaining > 9000000:
            plan = "⭐ Premium (Permanent)"
        else:
            days = remaining // 86400
            hours = (remaining % 86400) // 3600
            mins = (remaining % 3600) // 60
            expiry_ts = int(_time.time()) + remaining
            expiry_str = datetime.fromtimestamp(expiry_ts).strftime("%d %b %Y, %I:%M %p")
            plan = f"⭐ Premium ({days}d {hours}h {mins}m left)\nExpires: {expiry_str}"
    else:
        plan = "🆓 Free"

    tag = get_custom_tag(user_id)
    tag_line = f"**Tag:** {tag}\n" if tag else ""

    info_text = (
        f"**Name:** {name}\n"
        f"**Username:** @{username}\n"
        f"**User ID:** `{user_id}`\n"
        f"{tag_line}"
        f"**Plan:** {plan}"
    )
    await m.reply(info_text, parse_mode="markdown", link_preview=False)


# Define /cmds or /help command to describe all available commands
# @bot.on(
#     events.NewMessage(
#         pattern="/cmds|/help",
#         incoming=True,
#         outgoing=False,
#         func=lambda x: x.is_private,
#     )
# )
# async def command_help(m: UpdateNewMessage):
#     help_text = """
# ┏━━━━━━━━━━⍟
# ┃ 𝘼𝙫𝙖𝙞𝙡𝙖𝙗𝙡𝙚 𝘾𝙤𝙢𝙢𝙖𝙣𝙙𝙨
# ┗━━━━━━━━━━━━━━━━━⍟

# /start - Start the bot and receive a welcome message.
# /info or /id - Get your user information.
# /redeem <gift_code> - Redeem a gift code for premium access.
# /cmds, or /help to view available cmds 
# /plan - To check availabe plan

# Directly share me the link i will share you the video with direct link

# For premium contact @abdul97233
# """
#     await m.reply(help_text)


def _main_menu_buttons(uid):
    """Build the main menu button layout (emoji-rich, grouped)."""
    is_adm = uid in ADMINS if isinstance(ADMINS, list) else uid == ADMINS
    rows = [
        [
            Button.inline("📥 How to Use", data="menu_howto"),
            Button.inline("📋 My Info", data="menu_info"),
        ],
        [
            Button.inline("⭐ Premium", data="menu_premium"),
            Button.inline("🎁 Redeem Card", data="menu_redeem"),
        ],
    ]
    if not is_premium_user(uid) and not is_admin(uid):
        rows.append([
            Button.url("🛒 Buy Premium — @abdul97233", "https://t.me/abdul97233")
        ])
    if is_adm:
        rows.append([Button.inline("⚙️ Admin Panel", data="menu_admin")])
    rows += [
        [
            Button.inline("🛠 Tools", data="menu_tools"),
            Button.inline("🌐 Language", data="menu_lang"),
        ],
        [
            Button.inline("👥 Referral", data="menu_referral"),
            Button.inline("📊 My Stats", data="menu_mystats"),
        ],
        [
            Button.url("📣 Channel", url="https://t.me/NTMpro"),
            Button.url("💬 Group", url="https://t.me/NTmchat"),
            Button.url("💻 GitHub", url="https://github.com/abdul97233/TeraBox-Downloader-Bot"),
        ],
    ]
    return rows
@bot.on(
    events.NewMessage(
        pattern="/cmds|/help",
        incoming=True,
        outgoing=False,
    )
)
async def command_help(m: UpdateNewMessage):
    text = WELCOME_TEXT.format(name=m.sender.first_name, free_limit=FREE_DOWNLOAD_LIMIT, max_size=FREE_MAX_FILE_SIZE_MB, max_files=MAX_FILES_PER_REQUEST)
    buttons = _main_menu_buttons(m.sender_id)

    await m.reply(
        text,
        link_preview=False,
        parse_mode="markdown",
        buttons=buttons,
    )

    

# Define /ping command to check bot's latency
@bot.on(
    events.NewMessage(
        pattern="/ping",
        incoming=True,
        outgoing=False,
        # func=lambda x: x.is_private,
    )
)
async def ping_pong(m: UpdateNewMessage):
    start_time = time.time()
    message = await m.reply("🖥️ Connection Status\nCommand: `/ping`\nResponse Time: Calculating...")
    end_time = time.time()
    latency = end_time - start_time  # Calculate latency in seconds
    latency_str = "{:.2f}".format(latency)  # Format latency with two decimal places
    await message.edit(f"🖥️ Connection Status\nCommand: `/ping`\nResponse Time: {latency_str} seconds")

# ==================== /gen — GENERATE GIFT CARDS ====================
# Usage: /gen <duration> [count] [tag]
# Example: /gen 7d 5 VIP → generates 5 gift codes for 7 days with VIP tag

GC_REDIS_KEY = "gift_cards"  # HASH: code → duration_days
GC_TAGS_KEY = "gc_tags"      # HASH: code → custom_tag

DURATION_MAP_GC = {
    "1d": 1, "2d": 2, "3d": 3, "5d": 5, "7d": 7,
    "1w": 7, "2w": 14, "1m": 30, "1mo": 30,
    "unlimited": 0, "perm": 0,
}

@bot.on(
    events.NewMessage(
        pattern=r"/gen\s+(\S+)(?:\s+(\d+))?(?:\s+(.+))?",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def generate_gc(m: UpdateNewMessage):
    duration_str = m.pattern_match.group(1).lower()
    count = int(m.pattern_match.group(2) or 1)
    tag = (m.pattern_match.group(3) or "").strip()

    if count > 50:
        return await m.reply("Max 50 codes at once.")

    if duration_str not in DURATION_MAP_GC:
        valid = ", ".join(DURATION_MAP_GC.keys())
        return await m.reply(
            f"Invalid duration: `{duration_str}`\n\n"
            f"Valid: `{valid}`\n\n"
            f"**Usage:** `/gen <duration> [count] [tag]`\n"
            f"Examples:\n"
            f"- `/gen 7d 5` — 5 cards, 7 days\n"
            f"- `/gen 7d 5 VIP` — 5 cards, 7 days, VIP tag\n"
            f"- `/gen unlimited 1 PREMIUM` — 1 card, permanent, PREMIUM tag"
        )

    days = DURATION_MAP_GC[duration_str]
    codes = []
    for _ in range(count):
        code = f"NTM-{str(uuid4())[:8].upper()}"
        db.hset(GC_REDIS_KEY, code, days)
        if tag:
            db.hset(GC_TAGS_KEY, code, tag)
        codes.append(code)

    duration_label = f"{days} day(s)" if days > 0 else "Permanent (Unlimited)"

    # Build redeem codes with /redeem prefix for easy copy
    redeem_lines = []
    for c in codes:
        if tag:
            redeem_lines.append(f"`/redeem {c}` (Tag: {tag})")
        else:
            redeem_lines.append(f"`/redeem {c}`")

    tag_info = f"\nTag: **{tag}**" if tag else ""

    try:
        from commands.ux import giftcard_buttons as _gc_buttons
        _gc_rows = _gc_buttons(codes)
    except Exception:
        _gc_rows = None
    await m.reply(
        f"**{count} Gift Card(s) Generated**\n\n"
        f"Duration: **{duration_label}**{tag_info}\n\n"
        f"**Send these to users:**\n" + "\n".join(redeem_lines),
        parse_mode="markdown",
        buttons=_gc_rows,
    )


# ==================== /gclist — LIST ALL GIFT CARDS (WITH BUTTONS) ====================

GC_LIST_PER_PAGE = 10

@bot.on(
    events.NewMessage(
        pattern="/gclist",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def list_gc(m: UpdateNewMessage):
    unused = db.hgetall(GC_REDIS_KEY)
    used = db.hgetall(GC_USED_KEY)

    if not unused and not used:
        return await m.reply("No gift cards found.")

    # Build combined list: unused first, then used
    items = []
    for code, days in unused.items():
        try:
            days = int(days)
        except (TypeError, ValueError):
            continue
        label = "Permanent" if days == 0 else f"{days}d"
        items.append({"code": code, "status": "available", "label": label})

    for code, val in used.items():
        parts = str(val or "").split(":")
        uid = parts[0] if len(parts) > 0 else "?"
        ts = parts[1] if len(parts) > 1 else "?"
        try:
            days = int(parts[2]) if len(parts) > 2 else 0
        except (TypeError, ValueError):
            days = 0
        label = "Permanent" if days == 0 else f"{days}d"
        items.append({"code": code, "status": "used", "label": label, "user": uid, "time": ts})

    total = len(items)
    total_pages = max(1, (total + GC_LIST_PER_PAGE - 1) // GC_LIST_PER_PAGE)
    page = 1

    await _send_gc_list(m, items, page, total_pages, total)


async def _send_gc_list(m, items, page, total_pages, total):
    start = (page - 1) * GC_LIST_PER_PAGE
    end = start + GC_LIST_PER_PAGE
    page_items = items[start:end]

    unused_count = sum(1 for i in items if i["status"] == "available")
    used_count = total - unused_count

    lines = []
    for i, item in enumerate(page_items, start=start + 1):
        if item["status"] == "available":
            lines.append(f"{i}. `/redeem {item['code']}` — {item['label']} [Available]")
        else:
            user = item.get("user", "?")
            lines.append(f"{i}. `{item['code']}` — {item['label']} [Used by `{user}`]")

    text = (
        f"**Gift Cards** ({total} total)\n"
        f"Available: {unused_count} | Used: {used_count}\n"
        f"Page {page}/{total_pages}\n\n" +
        "\n".join(lines)
    )

    buttons = []
    nav = []
    if page > 1:
        nav.append(Button.inline("◀️ Prev", data=f"gcpage_{page - 1}_{total}"))
    if page < total_pages:
        nav.append(Button.inline("Next ▶️", data=f"gcpage_{page + 1}_{total}"))
    if nav:
        buttons.append(nav)
    buttons.append([Button.inline("Refresh", data=f"gcpage_{page}_{total}")])

    await m.reply(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"gcpage_")))
async def gc_page_cb(e):
    if not is_admin(e.sender_id):
        try:
            await e.answer("Access denied!", alert=True)
        except Exception:
            pass
        return
    try:
        parts = e.data.decode().split("_")
        page = int(parts[1])
        total = int(parts[2])
    except Exception:
        return await e.answer("Invalid callback data.", alert=True)

    unused = db.hgetall(GC_REDIS_KEY)
    used = db.hgetall(GC_USED_KEY)
    tags = db.hgetall(GC_TAGS_KEY)

    items = []
    for code, days in unused.items():
        try:
            days = int(days)
        except (TypeError, ValueError):
            continue
        label = "Permanent" if days == 0 else f"{days}d"
        tag = tags.get(code, "")
        items.append({"code": code, "status": "available", "label": label, "tag": tag})
    for code, val in used.items():
        parts = str(val or "").split(":")
        uid = parts[0] if len(parts) > 0 else "?"
        try:
            days = int(parts[2]) if len(parts) > 2 else 0
        except (TypeError, ValueError):
            days = 0
        label = "Permanent" if days == 0 else f"{days}d"
        tag = tags.get(code, "")
        items.append({"code": code, "status": "used", "label": label, "user": uid, "tag": tag})

    total_pages = max(1, (len(items) + GC_LIST_PER_PAGE - 1) // GC_LIST_PER_PAGE)
    page = min(page, total_pages)
    start = (page - 1) * GC_LIST_PER_PAGE
    end = start + GC_LIST_PER_PAGE
    page_items = items[start:end]

    unused_count = sum(1 for i in items if i["status"] == "available")
    used_count = len(items) - unused_count

    lines = []
    for i, item in enumerate(page_items, start=start + 1):
        tag_str = f" ({item.get('tag', '')})" if item.get('tag') else ""
        if item["status"] == "available":
            lines.append(f"{i}. `/redeem {item['code']}` — {item['label']}{tag_str} [Available]")
        else:
            user = item.get("user", "?")
            lines.append(f"{i}. `{item['code']}` — {item['label']}{tag_str} [Used by `{user}`]")

    text = (
        f"**Gift Cards** ({len(items)} total)\n"
        f"Available: {unused_count} | Used: {used_count}\n"
        f"Page {page}/{total_pages}\n\n" +
        "\n".join(lines)
    )

    buttons = []
    nav = []
    if page > 1:
        nav.append(Button.inline("◀️ Prev", data=f"gcpage_{page - 1}_{len(items)}"))
    if page < total_pages:
        nav.append(Button.inline("Next ▶️", data=f"gcpage_{page + 1}_{len(items)}"))
    if nav:
        buttons.append(nav)
    buttons.append([Button.inline("Refresh", data=f"gcpage_{page}_{len(items)}")])

    await e.edit(text, parse_mode="markdown", buttons=buttons)


# ==================== /gcdel — DELETE A GIFT CARD ====================

@bot.on(
    events.NewMessage(
        pattern=r"/gcdel\s+(\S+)",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def delete_gc(m: UpdateNewMessage):
    code = m.pattern_match.group(1).upper()
    if db.hdel(GC_REDIS_KEY, code):
        await m.reply(f"Deleted `{code}`.")
    else:
        await m.reply(f"Code `{code}` not found.")


# ==================== /gctrack — TRACK GIFT CARD USAGE ====================

@bot.on(
    events.NewMessage(
        pattern=r"/gctrack(?:\s+(\S+))?",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def track_gc(m: UpdateNewMessage):
    filter_type = m.pattern_match.group(1)

    used = db.hgetall(GC_USED_KEY)
    if not used:
        return await m.reply("No redeemed gift cards found.")

    now = int(time.time())
    results = []

    for code, val in used.items():
        parts = str(val or "").split(":")
        uid = parts[0] if len(parts) > 0 else "?"
        try:
            ts = int(parts[1]) if len(parts) > 1 else 0
        except (TypeError, ValueError):
            ts = 0
        try:
            days = int(parts[2]) if len(parts) > 2 else 0
        except (TypeError, ValueError):
            days = 0

        age_hours = (now - ts) / 3600 if ts else 0
        label = "Permanent" if days == 0 else f"{days}d"
        from datetime import datetime
        try:
            time_str = datetime.fromtimestamp(ts).strftime("%d %b %Y, %I:%M %p") if ts else "?"
        except (TypeError, ValueError, OSError):
            time_str = "?"

        entry = {
            "code": code, "user": uid, "days": label,
            "time": time_str, "age_hours": round(age_hours, 1),
        }

        if filter_type == "1h" and age_hours > 1:
            continue
        elif filter_type == "24h" and age_hours > 24:
            continue
        elif filter_type == "7d" and age_hours > 168:
            continue
        elif filter_type and filter_type.isdigit():
            if uid != filter_type:
                continue
        elif filter_type:
            if code.upper() != filter_type.upper():
                continue

        results.append(entry)

    if not results:
        return await m.reply("No matching gift cards found.")

    lines = []
    for r in results:
        lines.append(
            f"`{r['code']}` — {r['days']}\n"
            f"  User: `{r['user']}`\n"
            f"  Time: {r['time']} ({r['age_hours']}h ago)"
        )

    text = f"**Gift Card Usage** ({len(results)} found)\n\n" + "\n\n".join(lines)
    if len(text) > 3000:
        text = text[:3000] + "\n\n... (truncated)"

    buttons = [
        [Button.inline("Last 1h", data="gctrack_1h"),
         Button.inline("Last 24h", data="gctrack_24h"),
         Button.inline("Last 7d", data="gctrack_7d")],
        [Button.inline("All", data="gctrack_all")],
    ]

    await m.reply(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"gctrack_")))
async def gctrack_cb(e):
    if not is_admin(e.sender_id):
        try:
            await e.answer("Access denied!", alert=True)
        except Exception:
            pass
        return
    try:
        filter_type = e.data.decode().split("_", 1)[1]
    except Exception:
        return await e.answer("Invalid callback data.", alert=True)

    used = db.hgetall(GC_USED_KEY)
    now = int(time.time())
    results = []

    for code, val in used.items():
        parts = str(val or "").split(":")
        uid = parts[0] if len(parts) > 0 else "?"
        try:
            ts = int(parts[1]) if len(parts) > 1 else 0
        except (TypeError, ValueError):
            ts = 0
        try:
            days = int(parts[2]) if len(parts) > 2 else 0
        except (TypeError, ValueError):
            days = 0

        age_hours = (now - ts) / 3600 if ts else 0
        label = "Permanent" if days == 0 else f"{days}d"
        from datetime import datetime
        try:
            time_str = datetime.fromtimestamp(ts).strftime("%d %b %Y, %I:%M %p") if ts else "?"
        except (TypeError, ValueError, OSError):
            time_str = "?"

        if filter_type == "1h" and age_hours > 1:
            continue
        elif filter_type == "24h" and age_hours > 24:
            continue
        elif filter_type == "7d" and age_hours > 168:
            continue

        results.append({
            "code": code, "user": uid, "days": label,
            "time": time_str, "age_hours": round(age_hours, 1),
        })

    if not results:
        return await e.answer("No results for this filter.", alert=True)

    lines = []
    for r in results:
        lines.append(
            f"`{r['code']}` — {r['days']}\n"
            f"  User: `{r['user']}`\n"
            f"  Time: {r['time']} ({r['age_hours']}h ago)"
        )

    text = f"**Gift Card Usage** ({len(results)} found)\n\n" + "\n\n".join(lines)
    if len(text) > 3000:
        text = text[:3000] + "\n\n... (truncated)"

    buttons = [
        [Button.inline("Last 1h", data="gctrack_1h"),
         Button.inline("Last 24h", data="gctrack_24h"),
         Button.inline("Last 7d", data="gctrack_7d")],
        [Button.inline("All", data="gctrack_all")],
    ]

    await e.edit(text, parse_mode="markdown", buttons=buttons)


# ==================== /redeem — REDEEM GIFT CARD ====================

@bot.on(
    events.NewMessage(
        pattern=r"/redeem\s+(\S+)",
        incoming=True,
        outgoing=False,
    )
)
async def redeem_gc(m: UpdateNewMessage):
    from commands.redeem_core import redeem_code as _core, identity_block as _iblock
    ok, text, info = await _core(
        db=db, gc_key=GC_REDIS_KEY, gc_tags_key=GC_TAGS_KEY, gc_used_key=GC_USED_KEY,
        code=m.pattern_match.group(1), user_id=m.sender_id,
        grant_premium_fn=grant_premium, set_tag_fn=set_custom_tag,
        is_premium_fn=is_premium_user,
    )
    try:
        user = await bot.get_entity(m.sender_id)
        name = user.first_name or "-"
        last = getattr(user, "last_name", None)
        username = user.username if user.username else "-"
    except Exception:
        name, last, username = "-", None, "-"
    if ok:
        text += _iblock(name, last, username if username != "-" else None, m.sender_id)
    await m.reply(text, parse_mode="markdown")
    if not (ok and info):
        return
    # Notify admins
    tag_msg = f"\nTag: {info['tag']}" if info.get("tag") else ""
    for admin_id in get_all_admins():
        try:
            await bot.send_message(
                admin_id,
                f"Gift Card Redeemed!\nUser: {name} (@{username})\nID: `{m.sender_id}`\nCode: `{info['code']}`\nDuration: {info['days']}d{tag_msg}"
            )
        except Exception:
            pass


# ==================== /allowredeem — OWNER RESETS USER GC REDEMPTION ====================

@bot.on(
    events.NewMessage(
        pattern=r"/allowredeem\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def allow_redeem(m: UpdateNewMessage):
    user_id = m.pattern_match.group(1)
    db.delete(f"gc_redeemed_{user_id}")
    log_audit("ALLOW_REDEEM", m.sender_id, f"Reset GC redemption for {user_id}")
    await m.reply(f"User `{user_id}` can now redeem another gift card.")


# ==================== /settag — SET CUSTOM TAG ====================

@bot.on(
    events.NewMessage(
        pattern=r"/settag\s+(\d+)\s+(.+)",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def set_tag_cmd(m: UpdateNewMessage):
    user_id = int(m.pattern_match.group(1))
    tag = m.pattern_match.group(2).strip()
    set_custom_tag(user_id, tag)
    log_audit("SET_TAG", m.sender_id, f"Set tag '{tag}' for {user_id}")
    await m.reply(f"Tag set!\nUser: `{user_id}`\nTag: **{tag}**", parse_mode="markdown")


# ==================== /tag — VIEW YOUR TAG ====================

@bot.on(
    events.NewMessage(
        pattern="/tag",
        incoming=True,
        outgoing=False,
    )
)
async def view_tag_cmd(m: UpdateNewMessage):
    tag = get_custom_tag(m.sender_id)
    if tag:
        await m.reply(f"Your tag: **{tag}**", parse_mode="markdown")
    else:
        await m.reply("You have no custom tag.\nAdmins can set one with `/settag <user_id> <tag>`")


@bot.on(
    events.NewMessage(
        pattern="/broadcast_legacy",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def broadcast_message(m: UpdateNewMessage):
    broadcast_text = m.text.split("/broadcast_legacy", 1)[1].strip()
    if not broadcast_text:
        return await m.reply(
            "**Usage:** `/broadcast_legacy <message>`\n"
            "Send a message to channel members (legacy). Use /broadcast for all users."
        )

    status = await m.reply("Broadcasting...")

    all_users = await bot.get_participants(-1001336746488)
    total = len(all_users)
    sent = 0
    failed = 0

    for user in all_users:
        try:
            await bot.send_message(user.id, broadcast_text)
            sent += 1
        except Exception:
            failed += 1

    await status.edit(
        f"**Broadcast Complete**\n\n"
        f"Total users: **{total}**\n"
        f"Sent: **{sent}**\n"
        f"Failed: **{failed}**",
        parse_mode="markdown",
    )


# Define start command to check user's plan and send welcome message accordingly
# @bot.on(
#     events.NewMessage(
#         pattern="/start",
#         incoming=True,
#         outgoing=False,
#     )
# )
# async def start(m: UpdateNewMessage):
#     user_id = m.sender_id
#     if db.sismember(PREMIUM_USERS_KEY, user_id):
#         # Premium user
#         reply_text = """
# ┏━━━━━━━━━━⍟
# ┃ 𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫 𝐁𝐨𝐭
# ┗━━━━━━━━━━━━━━━━━⍟
# ╔══════════⍟
# ┃🌟 Welcome! 🌟
# ┃
# ┃Excited to introduce Tera Box video downloader bot! 🤖 
# ┃Simply share the terabox link, and voila! 
# ┃Your desired video will swiftly start downloading. 
# ┃It's that easy! 🚀
# ╚═════════════════⍟
# Do /help or /cmds - Display available commands.

# [『 𝗡⋆𝗧⋆𝗠 』](https://t.me/NTMpro) 
# """
#     else:
#         # Free user
#         reply_text = """
# ┏━━━━━━━━━━⍟
# ┃ 𝐅𝐑𝐄𝐄 𝐔𝐒𝐄𝐑 
# ┗━━━━━━━━━━━━━━━━━⍟
# ╔══════════⍟ 
# ┃ As a free user, 
# ┃ you're not approved to access the full capabilities of this bot.
# ┃
# ┃ Upgrade to premium or utilize /id, /cmds, or /help to view available details. 
# ┃
# ┃ To check availabe plan do /plan in chat group @NTMchat
# ╚═════════════════⍟
# For subscription inquiries, contact @abdul97233.
# """

#     # Send the welcome message
#     check_if = await is_user_on_chat(bot, "@NTMpro", m.peer_id)
#     if not check_if:
#         return await m.reply("Please join @NTMpro then send me the link again.")
#     await m.reply(reply_text, link_preview=False, parse_mode="markdown")

# ==================== /start — MODERN BUTTON MENU ====================

WELCOME_TEXT = """
┏━━━━━━━━━━━━━━━━━⍟
┃  𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫
┗━━━━━━━━━━━━━━━━━━━━━⍟

👋 Welcome **{name}**!

Simply send me a **TeraBox link** and I'll download the video for you instantly.

⚡ Free: {free_limit} downloads/hour
📦 Free: {max_size} MB max • {max_files} file at a time
⭐ Premium: Unlimited + no limits
🛒 Buy Premium: @abdul97233

Choose an option below 👇
"""

@bot.on(
    events.NewMessage(
        pattern="/start",
        incoming=True,
        outgoing=False,
    )
)
async def start(m: UpdateNewMessage):
    user_id = m.sender_id
    user = await bot.get_entity(user_id)
    name = user.first_name

    # Referral capture: /start ref_NTM-{tg_id} (deep link). No self-refs, one-time.
    try:
        from commands.referral import parse_start_referral, record_referral, _resolve_code, check_and_grant_reward
        _ref_code = parse_start_referral(m.text)
        if _ref_code:
            _referrer = _resolve_code(db, _ref_code)
            if _referrer:
                _new = record_referral(db, _referrer, user_id)
                if _new:
                    try:
                        _granted, _days = check_and_grant_reward(db, _referrer, grant_premium)
                        if _granted:
                            log.info(f"Referral reward: {_referrer} +{_days}d")
                    except Exception:
                        pass
    except Exception:
        pass

    # Notify admins (skip when the starter is an admin themselves)
    if user_id not in get_all_admins():
        # Use tg:// deep link for tap-to-contact when no username
        username_display = f"@{user.username}" if user.username else "No username"
        user_link = f"[{name}](tg://user?id={user_id})"
        admin_message = (
            f"👤 **New user started bot**\n"
            f"Name: {user_link}\n"
            f"Username: {username_display}\n"
            f"ID: `{user_id}`"
        )
        for admin_id in get_all_admins():
            try:
                await bot.send_message(admin_id, admin_message, parse_mode="markdown")
            except Exception:
                pass

    plan = "⭐ Premium" if is_premium_user(user_id) else "🆓 Free"
    remaining = ""
    if is_premium_user(user_id):
        rem = get_premium_remaining(user_id)
        if rem > 9000000:
            remaining = " ♾️ Permanent"
        else:
            days = rem // 86400
            hours = (rem % 86400) // 3600
            remaining = f" ({days}d {hours}h left)"

    text = WELCOME_TEXT.format(name=name, free_limit=FREE_DOWNLOAD_LIMIT, max_size=FREE_MAX_FILE_SIZE_MB, max_files=MAX_FILES_PER_REQUEST)

    buttons = _main_menu_buttons(user_id)

    await m.reply(
        text,
        link_preview=False,
        parse_mode="markdown",
        buttons=buttons,
    )


# ==================== CALLBACK HANDLERS ====================

@bot.on(events.CallbackQuery(data=b"menu_howto"))
async def cb_howto(e):
    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  📥 𝐇𝐨𝐰 𝐭𝐨 𝐔𝐬𝐞
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Step 1:** Join our Channel & Group
**Step 2:** Send me any TeraBox link
**Step 3:** Wait for the magic! ✨

**Supported formats:**
mp4, mkv, webm, mov, avi, flv, wmv, m4v, mpg, mpeg, 3gp, ts, and more...

**Commands:**
`/dl <link>` — Download original
`/dl 720p <link>` — Download + compress 720p
`/dl 480p <link>` — Download + compress 480p
`/folder <link>` — Download entire folder
`/quick <link>` — Fast single-file download
`/preview <link>` — Preview first 3 files
`/mystatus` — Your premium/tag/stats
`/mp3` — Reply to video → extract audio
`/compress` — Reply to video → compress
"""
    buttons = [[Button.inline("◀️ Back", data="menu_main")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_info"))
async def cb_info(e):
    user_id = e.sender_id
    user = await bot.get_entity(user_id)
    name = user.first_name
    username = user.username or "-"

    if is_premium_user(user_id):
        rem = get_premium_remaining(user_id)
        if rem > 9000000:
            plan = "⭐ Premium (Permanent)"
        else:
            days = rem // 86400
            hours = (rem % 86400) // 3600
            mins = (rem % 3600) // 60
            plan = f"⭐ Premium ({days}d {hours}h {mins}m)"
    else:
        plan = "🆓 Free"

    downloads = int(db.hget(STATS_KEY, "total_downloads") or 0)

    text = f"""
┏━━━━━━━━━━━━━━━━━⍟
┃  📋 𝐌𝐲 𝐈𝐧𝐟𝐨
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Name:** {name}
**Username:** @{username}
**User ID:** `{user_id}`
**Plan:** {plan}
"""
    buttons = [
        [Button.inline("📜 Download History", data="menu_history")],
        [Button.inline("◀️ Back", data="menu_main")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_history"))
async def cb_history(e):
    import json as _json
    raw = db.get(f"history_{e.sender_id}")
    if not raw:
        text = "📭 No download history yet."
    else:
        history = _json.loads(raw)
        lines = []
        for i, entry in enumerate(reversed(history[-10:]), 1):
            en = _json.loads(entry)
            lines.append(f"{i}. `{en['file'][:30]}` ({en['size']})")
        text = f"**📜 Last {len(lines)} Downloads:**\n\n" + "\n".join(lines)

    buttons = [[Button.inline("◀️ Back", data="menu_info")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_premium"))
async def cb_premium(e):
    from commands.plans import load_plans, build_plan_card, plan_buttons

    user_id = e.sender_id
    plans = load_plans(db)
    lang = get_lang(user_id)
    try:
        used = int(db.get(f"check_{user_id}") or 0)
    except Exception:
        used = 0
    try:
        custom = db.get("custom_plan_text")
    except Exception:
        custom = None
    text = build_plan_card(
        lang=lang,
        plans=plans,
        free_limit=FREE_DOWNLOAD_LIMIT,
        used=used,
        premium=is_premium_user(user_id),
        remaining=get_premium_remaining(user_id),
        custom_text=custom,
        max_size_mb=FREE_MAX_FILE_SIZE_MB,
        max_files=MAX_FILES_PER_REQUEST,
    )
    await e.edit(text, parse_mode="markdown", link_preview=False,
                 buttons=plan_buttons(plans, lang))


@bot.on(events.CallbackQuery(data=b"menu_redeem"))
async def cb_redeem(e):
    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  🎁 𝐑𝐞𝐝𝐞𝐞𝐦 𝐆𝐢𝐟𝐭 𝐂𝐚𝐫𝐝
┗━━━━━━━━━━━━━━━━━━━━━⍟

Send your gift card code like this:

`/redeem NTM-XXXXXXXX`

You will receive premium instantly!
"""
    buttons = [[Button.inline("◀️ Back", data="menu_main")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_referral"))
async def cb_referral_menu(e):
    try:
        from commands.referral import get_or_create_code
        code = get_or_create_code(db, e.sender_id)
    except Exception:
        code = None
    try:
        me = await bot.get_me()
        username = me.username or "YourBot"
    except Exception:
        username = "YourBot"
    try:
        invited = db.scard(f"ref:invited:{e.sender_id}")
    except Exception:
        invited = 0
    try:
        ok = int(db.hget("ref:ok", str(e.sender_id)) or 0)
    except Exception:
        ok = 0
    link = f"https://t.me/{username}?start=ref_{code}" if code else "Unavailable right now."
    text = (
        "┏━━━━━━━━━━━━━━━━━⍟\n"
        "┃  👥 𝐑𝐞𝐟𝐞𝐫𝐫𝐚𝐥𝐬\n"
        "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
        f"Your link:\n`{link}`\n\n"
        f"Invited: **{invited}** | Successful: **{ok}**\n"
        "Rewards: 5 → 1d Premium, 10 → 3d, 25 → 7d\n\n"
        "Full details: /ref"
    )
    buttons = [[Button.inline("◀️ Back", data="menu_main")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_mystats"))
async def cb_mystats_menu(e):
    uid = e.sender_id
    try:
        h = db.hgetall(f"user_stats_{uid}") or {}
    except Exception:
        h = {}
    def _n(*keys):
        for k in keys:
            try:
                v = int(h.get(k, 0) or 0)
                if v:
                    return v
            except Exception:
                pass
        return 0
    success = _n("success", "total")
    failed = _n("failed")
    try:
        storage = get_formatted_size(int(h.get("storage", 0) or 0))
    except Exception:
        storage = "?"
    last = h.get("last_activity", "Never") or "Never"
    text = (
        "┏━━━━━━━━━━━━━━━━━⍟\n"
        "┃  📊 𝐌𝐲 𝐒𝐭𝐚𝐭𝐬\n"
        "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
        f"Files: **{success}**\n"
        f"Data: **{storage}**\n"
        f"Successful: **{success}** | Failed: **{failed}**\n"
        f"Last activity: **{last}**\n\n"
        "Full details: /mystats"
    )
    buttons = [[Button.inline("◀️ Back", data="menu_main")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_tools"))
async def cb_tools(e):
    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  🛠 𝐓𝐨𝐨𝐥𝐬
┗━━━━━━━━━━━━━━━━━━━━━⍟

**📥 Download Tools:**
`/dl <link>` — Download original
`/dl 720p <link>` — Download + compress 720p
`/dl 480p <link>` — Download + compress 480p
`/folder <link>` — Entire folder (⭐)
`/quick <link>` — Fast single file
`/preview <link>` — Preview folder
`/search <text>` — Search the library
`/mystatus` — Your status

**🎵 Media Tools:**
`/mp3` — Reply to video → Audio
`/compress` — Reply to video → Compress
`/compress low` — Low quality compress

**🎨 Customization:**
`/setthumb` — Set custom thumbnail (⭐)
`/removethumb` — Remove thumbnail
`/lang ne` — Set language (en/ne/hi)
"""
    buttons = [[Button.inline("◀️ Back", data="menu_main")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_lang"))
async def cb_lang(e):
    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  🌐 𝐒𝐞𝐭 𝐋𝐚𝐧𝐠𝐮𝐚𝐠𝐞
┗━━━━━━━━━━━━━━━━━━━━━⍟

Choose your preferred language:
"""
    buttons = [
        [
            Button.inline("English 🇬🇧", data="setlang_en"),
            Button.inline("नेपाली 🇳🇵", data="setlang_ne"),
        ],
        [
            Button.inline("हिन्दी 🇮🇳", data="setlang_hi"),
        ],
        [Button.inline("◀️ Back", data="menu_main")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(pattern=b"setlang_"))
async def cb_setlang(e):
    lang_code = e.data.decode().replace("setlang_", "")
    db.set(f"{LANG_KEY}_{e.sender_id}", lang_code)
    lang_name = LANGUAGES.get(lang_code, "English")
    await e.answer(f"Language set to {lang_name}!", alert=False)
    # Refresh main menu
    user = await bot.get_entity(e.sender_id)
    text = WELCOME_TEXT.format(name=user.first_name, free_limit=FREE_DOWNLOAD_LIMIT, max_size=FREE_MAX_FILE_SIZE_MB, max_files=MAX_FILES_PER_REQUEST)
    buttons = _main_menu_buttons(e.sender_id)
    if is_admin(e.sender_id):
        buttons.insert(2, [Button.inline("⚙️ Admin Panel", data="menu_admin")])
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"menu_main"))
async def cb_main(e):
    user = await bot.get_entity(e.sender_id)
    text = WELCOME_TEXT.format(name=user.first_name, free_limit=FREE_DOWNLOAD_LIMIT, max_size=FREE_MAX_FILE_SIZE_MB, max_files=MAX_FILES_PER_REQUEST)
    buttons = _main_menu_buttons(e.sender_id)
    await e.edit(text, parse_mode="markdown", buttons=buttons)


# ==================== ADMIN PANEL BUTTONS ====================

@bot.on(events.CallbackQuery(data=b"menu_admin"))
async def cb_admin(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  ⚙️ 𝐀𝐝𝐦𝐢𝐧 𝐏𝐚𝐧𝐞𝐥
┗━━━━━━━━━━━━━━━━━━━━━⍟

Choose an admin action 👇
"""
    buttons = [
        [
            Button.inline("📊 Stats", data="admin_stats"),
            Button.inline("💻 Usage", data="admin_usage"),
        ],
        [
            Button.inline("⭐ Premium Mgmt", data="admin_premium"),
            Button.inline("🎁 Gift Cards", data="admin_gc"),
        ],
        [
            Button.inline("🏷 Tags", data="admin_tags"),
            Button.inline("🚫 Ban Users", data="admin_ban"),
        ],
        [
            Button.inline("📝 Logs", data="admin_logs"),
            Button.inline("📢 Broadcast", data="admin_broadcast"),
        ],
        [
            Button.inline("🔧 Maintenance", data="admin_maint"),
        ],
        [
            Button.inline("🩺 API Health", data="admin_api"),
            Button.inline("🧩 Config", data="admin_config"),
        ],
        [
            Button.inline("💾 Backup", data="admin_backup"),
        ],
        [Button.inline("◀️ Back", data="menu_main")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_stats"))
async def cb_admin_stats(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    total_downloads = int(db.hget(STATS_KEY, "total_downloads") or 0)
    total_users = int(db.hget(STATS_KEY, "total_users") or 0)
    premium_count = len(db.smembers(PREMIUM_SET_KEY))
    banned_count = len(db.smembers(BANNED_USERS_KEY))
    gc_count = db.hlen(GC_REDIS_KEY)
    today_key = f"active_{time.strftime('%Y-%m-%d')}"
    active_today = int(db.get(today_key) or 0)

    text = f"""
┏━━━━━━━━━━━━━━━━━⍟
┃  📊 𝐁𝐨𝐭 𝐒𝐭𝐚𝐭𝐢𝐬𝐭𝐢𝐜𝐬
┗━━━━━━━━━━━━━━━━━━━━━⍟

📥 **Total Downloads:** {total_downloads}
👤 **Total Users:** {total_users}
🟢 **Active Today:** {active_today}
⭐ **Premium:** {premium_count}
🚫 **Banned:** {banned_count}
🎁 **Gift Cards:** {gc_count}
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_usage"))
async def cb_admin_usage(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    import shutil
    import platform
    disk = shutil.disk_usage("/")
    disk_used = round(disk.used / (1024**3), 2)
    disk_total = round(disk.total / (1024**3), 2)
    disk_pct = round((disk.used / disk.total) * 100, 1)

    try:
        with open("/proc/meminfo") as f:
            mem = {}
            for line in f:
                parts = line.split()
                if parts[0] in ("MemTotal:", "MemAvailable:"):
                    mem[parts[0]] = int(parts[1]) // 1024
        ram_used = mem.get("MemTotal:", 0) - mem.get("MemAvailable:", 0)
        ram_total = mem.get("MemTotal:", 0)
        ram_pct = round((ram_used / ram_total) * 100, 1) if ram_total else 0
    except Exception:
        ram_used = ram_total = ram_pct = 0

    dl_size = 0
    dl_count = 0
    if os.path.isdir(DOWNLOAD_DIR):
        for f in os.listdir(DOWNLOAD_DIR):
            fp = os.path.join(DOWNLOAD_DIR, f)
            if os.path.isfile(fp):
                dl_size += os.path.getsize(fp)
                dl_count += 1

    text = f"""
┏━━━━━━━━━━━━━━━━━⍟
┃  💻 𝐑𝐞𝐬𝐨𝐮𝐫𝐜𝐞 𝐔𝐬𝐚𝐠𝐞
┗━━━━━━━━━━━━━━━━━━━━━⍟

💾 **Disk:** {disk_used}GB / {disk_total}GB ({disk_pct}%)
🧠 **RAM:** {ram_used}MB / {ram_total}MB ({ram_pct}%)
📁 **Downloads:** {dl_count} files ({round(dl_size/1048576, 1)}MB)
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_premium"))
async def cb_admin_premium(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  ⭐ 𝐏𝐫𝐞𝐦𝐢𝐮𝐦 𝐌𝐚𝐧𝐚𝐠𝐞𝐦𝐞𝐧𝐭
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Quick actions are below.** Full panel: `/premium`

**User commands:**
`/pre <user_id> <duration>` — Promote
`/de <user_id>` — Demote
`/premium_users` — List all
`/demote_all_premium` — Remove all
`/addpremium <id> <days>` — Grant days
`/delpremium <id>` — Revoke
`/renew <id> <days>` — Renew/extend
`/finduser <id>` — Lookup user
`/userstats [id]` — Download stats

**Free-tier limits:**
`/setlimit free <n>` — downloads/hour
`/setmaxsize <mb>` — max file size
`/maxfiles <n>` — files per link

**Plan commands:**
`/planprice <days> <₹>` — Change price
`/planadd <days> <₹>` — Add/update plan
`/planremove <days>` — Remove plan
`/planlabel <days> EN | HI | NE` — Labels
`/planbadge <days> EN | HI | NE` — Badges
`/planreset` — Reset plans
`/setplan <text>` — Custom plan text
`/setplanreset` — Clear custom text

**Duration:** 1d, 2d, 3d, 5d, 7d, 1w, 2w, 1m, unlimited
"""
    buttons = [
        [Button.inline("🆓 Free Tier Limits", data="planfl"),
         Button.inline("👥 Premium Users", data="planusers")],
        [Button.inline("💳 Plans & Prices", data="planplans"),
         Button.inline("📊 Overview", data="planstats")],
        [Button.inline("📋 Preview Plan Card", data="plan_show")],
        [Button.inline("◀️ Back", data="menu_admin")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_gc"))
async def cb_admin_gc(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  🎁 𝐆𝐢𝐟𝐭 𝐂𝐚𝐫𝐝 𝐌𝐚𝐧𝐚𝐠𝐞𝐦𝐞𝐧𝐭
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Commands:**
`/gen <duration> [count]` — Generate cards
`/gclist` — List all cards (with buttons)
`/gctrack` — Track who used cards
`/gctrack 24h` — Cards used last 24h
`/gctrack <user_id>` — Cards used by user
`/gcdel <code>` — Delete a card
`/gcheck <code>` — Validate a card
`/allowredeem <user_id>` — Reset user redemption

**Duration:** 1d, 2d, 3d, 5d, 7d, 1w, 2w, 1m, unlimited
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_tags"))
async def cb_admin_tags(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  🏷 𝐓𝐚𝐠 𝐌𝐚𝐧𝐚𝐠𝐞𝐦𝐞𝐧𝐭
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Commands:**
`/settag <user_id> <tag>` — Set custom tag
`/masstag <id1,id2> <tag>` — Tag many users
`/untag <id1,id2>` — Remove tags
`/tag` — View your own tag

**Auto Tags:**
Owner and Admins get auto-tagged if no custom tag set.
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_ban"))
async def cb_admin_ban(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    banned = db.smembers(BANNED_USERS_KEY)
    if banned:
        lines = []
        for uid in list(banned)[:10]:
            try:
                user = await bot.get_entity(int(uid))
                lines.append(f"• {user.first_name} — `{uid}`")
            except Exception:
                lines.append(f"• Unknown — `{uid}`")
        ban_list = "\n".join(lines)
    else:
        ban_list = "No banned users."

    text = f"""
┏━━━━━━━━━━━━━━━━━⍟
┃  🚫 𝐁𝐚𝐧 𝐔𝐬𝐞𝐫𝐬
┗━━━━━━━━━━━━━━━━━━━━━⍟

**Current banned:**
{ban_list}

**Commands:**
`/finduser <id>` — Lookup user
`/ban <user_id>` — Ban
`/unban <user_id>` — Unban
`/banned_users` — List all
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_logs"))
async def cb_admin_logs(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  📝 𝐋𝐨𝐠𝐬
┗━━━━━━━━━━━━━━━━━━━━━⍟

Use: `/logs` or `/logs 50`
`/errors [n]` — Download failures
`/apihealth` — API status
`/logrotate` — Rotate log now
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_broadcast"))
async def cb_admin_broadcast(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = (
        "┏━━━━━━━━━━━━━━━━━⍟\n"
        "┃  📢 **𝐁𝐫𝐨𝐚𝐝𝐜𝐚𝐬𝐭 𝐂𝐞𝐧𝐭𝐞𝐫**\n"
        "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
        "Choose broadcast type:\n\n"
        "📝 **Text** — plain text message\n"
        "📷 **Media** — photo or video + caption\n"
        "🎭 **Sticker** — send a sticker\n"
        "↩️ **Forward** — forward replied message as-is\n\n"
        "Or use commands:\n"
        "`/broadcast <message>` — quick text\n"
        "Reply + `/broadcast` — forward message"
    )
    buttons = [
        [Button.inline("📝 Text", data="bcast_text"),
         Button.inline("📷 Media", data="bcast_media")],
        [Button.inline("🎭 Sticker", data="bcast_sticker"),
         Button.inline("↩️ Forward", data="bcast_forward")],
        [Button.inline("◀️ Back", data="menu_admin")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_maint"))
async def cb_admin_maint(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)
    try:
        from commands.maintenance import get_maintenance
        is_on, reason = get_maintenance(db, MAINTENANCE_KEY)
    except Exception:
        is_on, reason = False, ""
    text = (
        "🔧 Maintenance Mode\n\n"
        f"Status: **{'ON' if is_on else 'OFF'}**"
        + (f"\nReason: {reason}" if reason else "")
        + "\n\nON blocks new downloads for normal users; admins keep full access."
    )
    buttons = [
        [Button.inline("🔧 Turn ON", data="mt_on"),
         Button.inline("✅ Turn OFF", data="mt_off")],
        [Button.inline("◀️ Back", data="menu_admin")],
    ]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(pattern=rb"mt_(on|off)"))
async def cb_maint_toggle(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)
    action = e.data.decode(errors="ignore").split("_", 1)[1]
    try:
        from commands.maintenance import set_maintenance
        set_maintenance(db, MAINTENANCE_KEY, action == "on", "")
        log_audit(f"MAINTENANCE_{action.upper()}_BTN", e.sender_id, "")
    except Exception:
        pass
    try:
        await e.answer(f"Maintenance {'ON' if action == 'on' else 'OFF'}.", alert=False)
    except Exception:
        pass
    try:
        await e.edit(
            f"🔧 Maintenance Mode\n\nStatus: **{'ON' if action == 'on' else 'OFF'}**",
            parse_mode="markdown",
            buttons=[[Button.inline("◀️ Back", data="menu_admin")]],
        )
    except Exception:
        pass


@bot.on(events.CallbackQuery(data=b"admin_api"))
async def cb_admin_api(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)
    try:
        from commands.analytics import check_api_health
        res = await check_api_health(
            {"primary": TERABOX_API_TEMPLATE, "fallback": TERABOX_FALLBACK_API_TEMPLATE},
            timeout=10,
        )
        lines = ["**API Health**", ""]
        for name, r in res.items():
            state = r.get("state", "UP" if r["ok"] else "DOWN")
            lines.append(f"{state} **{name}**: status={r['status']} {r['latency_ms']}ms")
        text = "\n".join(lines) + "\n\nFull: `/apihealth`"
    except Exception as ex:
        text = f"API check failed: `{ex}`"
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_config"))
async def cb_admin_config(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)
    try:
        from commands.config_editor import build_config_view_text
        text = "**Runtime Config**\n\n" + build_config_view_text(_get_runtime())
        text += "\n\nEdit: `/configset <KEY> <VALUE>` · Reset: `/configreset <KEY>`"
    except Exception as ex:
        text = f"Config view failed: `{ex}`"
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)


@bot.on(events.CallbackQuery(data=b"admin_backup"))
async def cb_admin_backup(e):
    if not is_admin(e.sender_id):
        return await e.answer("Access denied!", alert=True)

    text = """
┏━━━━━━━━━━━━━━━━━⍟
┃  💾 𝐁𝐚𝐜𝐤𝐮𝐩
┗━━━━━━━━━━━━━━━━━━━━━⍟

Use: `/backup`
Full snapshot: premium, bans, tags, gift cards, stats, history, config.
Restore: reply to the file with `/restore`
"""
    buttons = [[Button.inline("◀️ Back", data="menu_admin")]]
    await e.edit(text, parse_mode="markdown", buttons=buttons)
# Handler for when a user joins the chat
@bot.on(events.ChatAction)
async def user_joined(event):
    if event.user_joined:
        user_id = event.user_id
        user = await bot.get_entity(user_id)
        name = user.first_name
        username = user.username if user.username else "-"
        
        admin_message = f"User joined the bot:\nName: {name}\nUsername: @{username}\nUser ID: {user_id}"
        for admin_id in get_all_admins():
            await bot.send_message(admin_id, admin_message)

@bot.on(
    events.NewMessage(
        pattern="/remove (.*)",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def remove(m: UpdateNewMessage):
    user_id = m.pattern_match.group(1)
    if db.get(f"check_{user_id}"):
        db.delete(f"check_{user_id}")
        await m.reply(f"Removed {user_id} from the list.")
    else:
        await m.reply(f"{user_id} is not in the list.")
        

# /plan — decorative premium plans + purchase flow now live in
# commands/plans.py (registered at the bottom of this file).

# ==================== /pre — PROMOTE WITH DURATION ====================
# Usage: /pre <user_id> <duration>
# Duration: 1d, 2d, 3d, 5d, 7d, 14d, 30d, unlimited

DURATION_MAP = {
    "1d": 1, "2d": 2, "3d": 3, "5d": 5, "7d": 7,
    "1w": 7, "2w": 14, "1m": 30, "1mo": 30,
    "unlimited": 0, "0": 0, "perm": 0,
}

@bot.on(
    events.NewMessage(
        pattern=r"/pre\s+(\d+)\s+(\S+)",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def pre(m: UpdateNewMessage):
    user_id = m.pattern_match.group(1)
    duration_str = m.pattern_match.group(2).lower()

    if duration_str not in DURATION_MAP:
        valid = ", ".join(DURATION_MAP.keys())
        return await m.reply(
            f"Invalid duration: `{duration_str}`\n\n"
            f"Valid: `{valid}`\n\n"
            f"**Usage:** `/pre <user_id> <duration>`\n"
            f"Example: `/pre 123456 7d`"
        )

    days = DURATION_MAP[duration_str]

    if days == 0:
        grant_premium(user_id, 99999)
        await m.reply(
            f"✅ **{user_id}** promoted to **permanent premium**."
        )
    else:
        grant_premium(user_id, days)
        import time as _time
        expiry = int(_time.time()) + (days * 86400)
        from datetime import datetime
        expiry_str = datetime.fromtimestamp(expiry).strftime("%d %b %Y, %I:%M %p")
        await m.reply(
            f"✅ **{user_id}** promoted to premium for **{days} day(s)**.\n"
            f"Expires: `{expiry_str}`"
        )


# ==================== /de — REVOKE PREMIUM ====================

@bot.on(
    events.NewMessage(
        pattern=r"/de\s+(\d+)",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def de(m: UpdateNewMessage):
    user_id = m.pattern_match.group(1)
    if is_premium_user(user_id):
        revoke_premium(user_id)
        await m.reply(f"✅ Revoked premium from **{user_id}**.")
    else:
        await m.reply(f"**{user_id}** is not a premium user.")


# ==================== /premium_users — LIST ALL ====================

@bot.on(
    events.NewMessage(
        pattern="/premium_users",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def premium_users_cmd(m: UpdateNewMessage):
    import time as _time
    from datetime import datetime

    all_users = get_all_premium_users()
    if not all_users:
        return await m.reply("No premium users found.")

    lines = []
    for user_id in all_users:
        try:
            user = await bot.get_entity(int(user_id))
            name = user.first_name
            username = user.username if user.username else "-"
        except Exception:
            name = "Unknown"
            username = "-"

        remaining = get_premium_remaining(int(user_id))
        if remaining == 0:
            status = "❌ Expired"
            revoke_premium(user_id)
            continue
        elif remaining > 9000000:
            status = "♾️ Permanent"
        else:
            days = remaining // 86400
            hours = (remaining % 86400) // 3600
            status = f"⏰ {days}d {hours}h left"

        lines.append(
            f"• {name} (@{username})\n"
            f"  ID: `{user_id}`\n"
            f"  Status: {status}"
        )

    await m.reply(
        f"**Premium Users ({len(lines)}):**\n\n" + "\n\n".join(lines),
        parse_mode="markdown",
    )


# ==================== /demote_all_premium ====================

@bot.on(
    events.NewMessage(
        pattern="/demote_all_premium",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def demote_all_premium(m: UpdateNewMessage):
    db.delete(PREMIUM_SET_KEY)
    db.delete(PREMIUM_EXPIRY_KEY)
    await m.reply("All premium users demoted successfully.")


_INFLIGHT_MSGS = 0
_MAX_INFLIGHT_MSGS = 10


@bot.on(
    events.NewMessage(
        incoming=True,
        outgoing=False,
        func=lambda message: message.text
        and not message.text.startswith("/")
        and get_urls_from_string(message.text)
        and message.is_private,
    )
)
async def get_message(m: Message):
    global _INFLIGHT_MSGS
    # Owner bypasses server busy limit
    if int(m.sender_id) != int(OWNER_ID) and _INFLIGHT_MSGS >= _MAX_INFLIGHT_MSGS:
        return await m.reply("⏳ Server busy — please try again in a moment.")
    _INFLIGHT_MSGS += 1
    _t = asyncio.create_task(_handle_all_links(m))

    def _swallow(t):
        global _INFLIGHT_MSGS
        try:
            _INFLIGHT_MSGS = max(_INFLIGHT_MSGS - 1, 0)
        except Exception:
            pass
        try:
            exc = t.exception()
        except asyncio.CancelledError:
            return
        except Exception:
            return
        if exc is not None and not isinstance(exc, asyncio.CancelledError):
            try:
                log.info(f"handle_message failed: {exc}")
            except Exception:
                pass

    _t.add_done_callback(_swallow)


class _ChainReplyMessage:
    """Proxy of a real message that swaps the text only, so extra links in the
    same post reuse the exact same download flow (chat, sender, reply...)."""

    def __init__(self, source, text):
        self._src = source
        self.text = text

    def __getattr__(self, name):
        try:
            src = self.__dict__["_src"]
        except KeyError:
            raise AttributeError(name)
        return getattr(src, name)


async def _handle_all_links(m: Message):
    """Process every TeraBox link in the message ONE BY ONE, sequentially."""
    from tools import get_all_urls_from_string
    try:
        urls = get_all_urls_from_string(m.text)
    except Exception:
        urls = []
    if not urls:
        return
    try:
        await handle_message(m)  # first link — full normal flow
    except Exception as e:
        log.info(f"handle_message failed: {e}")
    for i, link in enumerate(urls[1:], start=2):
        try:
            await bot.send_message(
                m.chat.id,
                f"⬇️ Now downloading link **{i}/{len(urls)}**...",
                parse_mode="markdown",
            )
        except Exception:
            pass
        chained_msg = _ChainReplyMessage(m, link)
        try:
            await handle_message(chained_msg, chained=True)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.info(f"Chain link {i}/{len(urls)} failed: {e}")
            try:
                await bot.send_message(
                    m.chat.id,
                    f"❌ Link {i}/{len(urls)} failed — moving on.",
                    parse_mode="markdown",
                )
            except Exception:
                pass


DL_QUALITY_MAP = {
    "144p": (144, 35), "240p": (240, 31), "360p": (360, 28),
    "480p": (480, 26), "720p": (720, 23), "1080p": (1080, 20),
}


async def _retry_download_via_fallback(url, data, dest, progress_bar):
    """Primary direct_link failed — fetch a fresh URL from fallback API, retry once."""
    try:
        files = await get_fallback_files(url)
    except Exception as e:
        log.info(f"Fallback refresh failed: {e}")
        return False
    if not files:
        return False
    name = (data.get("file_name") or "").lower()
    alt = None
    for f in files:
        if (f.get("file_name") or "").lower() == name and f.get("direct_link") != data.get("direct_link"):
            alt = f["direct_link"]
            break
    if not alt:
        log.info(f"No alternate URL for `{data.get('file_name')}`")
        return False
    log.info(f"Retrying `{data.get('file_name')}` via fallback URL")
    try:
        return await download_file(alt, dest, progress_bar)
    except Exception as e:
        log.info(f"Fallback download failed: {e}")
        return False


async def _fail_single_dl(db, shorturl, hm, text, uid, job_id):
    """Failed download: notify waiters, release claim, unregister, record, edit."""
    try:
        from utils.flood import patient_send as _psf
    except Exception:
        _psf = None
    try:
        for _w in pop_waiters(db, shorturl):
            try:
                if _psf is not None:
                    await _psf(bot, _w, "⏳ The file you were waiting for failed. Please resend the link.")
                else:
                    await bot.send_message(_w, "⏳ The file you were waiting for failed. Please resend the link.")
            except Exception:
                pass
    except Exception:
        pass
    release_inflight(db, shorturl)
    try:
        unregister_job(db, uid, job_id)
    except Exception:
        pass
    _record_dl(uid, 0, shorturl, False)
    try:
        from utils.flood import patient_edit as _pe
        await _pe(hm, text, parse_mode="markdown",
                  **({"buttons": _NO_BUTTONS} if _NO_BUTTONS is not None else {}))
    except Exception:
        pass
    return None


async def handle_message(m: Message, chained: bool = False):

    from tools import get_all_urls_from_string

    urls = get_all_urls_from_string(m.text)
    if not urls:
        from utils.errors import send_user_error as _sue
        return await _sue(m, "unsupported_link")

    # This call processes the FIRST link only. Extra links in the same post
    # are picked up by _handle_all_links and downloaded one-by-one after this.
    url = urls[0]

    # Maintenance mode check
    if is_maintenance():
        return await m.reply("🔧 Bot is currently under maintenance. Please try again later.")

    # Ban check
    if db.sismember(BANNED_USERS_KEY, str(m.sender_id)):
        return await m.reply("🚫 You are banned from using this bot.")

    # Premium users skip cooldown and rate limits
    is_premium = is_premium_user(m.sender_id)
    is_owner = (m.sender_id == OWNER_ID)

    # Anti-spam cooldown check (chained links skip it — accepted at request time)
    if not chained and not is_premium and not is_admin(m.sender_id):
        cooldown = check_cooldown(m.sender_id)
        if cooldown > 0:
            return await m.reply(f"⏳ Please wait **{cooldown} seconds** before downloading again.")

    # Force join checks (chained links skip — validated for the first link)
    if not chained:
        for ch in FORCE_CHANNELS:
            check_if = await is_user_on_chat(bot, ch, m.sender_id)
            if not check_if:
                return await m.reply(f"Please join {ch} then send me the link again.")
        for gr in FORCE_GROUPS:
            check_if = await is_user_on_chat(bot, gr, m.sender_id)
            if not check_if:
                return await m.reply(f"Please join {gr} then send me the link again.")

    # Track active user today
    today_key = f"active_{time.strftime('%Y-%m-%d')}"
    try:
        if db.incr(today_key) == 1:
            db.expire(today_key, 86400)
    except Exception:
        pass
    try:
        db.set(f"member_since:{m.sender_id}", time.strftime("%Y-%m-%d"), nx=True)
    except Exception:
        pass

    # Track total users
    user_set_key = "all_known_users"
    if not db.sismember(user_set_key, str(m.sender_id)):
        db.sadd(user_set_key, str(m.sender_id))
        db.hincrby(STATS_KEY, "total_users", 1)

    hm = await m.reply(
        "Sending you the media wait...",
        buttons=[[Button.inline("❌ Cancel", data="jobx_tap")]],
    )

    count = db.get(f"check_{m.sender_id}")

    # Free user rate limit (configurable)
    # Owner and premium/admins bypass all limits
    if not is_premium and not is_admin(m.sender_id) and not is_owner:
        # Check for custom user limit (0 = unlimited)
        custom_limit = db.get(f"user_limit:{m.sender_id}")
        free_limit = int(custom_limit) if custom_limit is not None else FREE_DOWNLOAD_LIMIT
        if free_limit > 0 and count and int(count) >= free_limit:
            ttl = db.ttl(f"check_{m.sender_id}")
            ttl_text = convert_seconds(ttl) if ttl and ttl > 0 else "1 hour"
            return await hm.edit(
                t(m.sender_id, "rate_limit", limit=free_limit, time=ttl_text),
                buttons=[
                    [Button.url("⭐ Upgrade Premium", "https://t.me/abdul97233")],
                    [Button.inline("📋 View Plans", data="plan_show")],
                ],
            )

    shorturl = extract_code_from_url(url)
    if not shorturl:
        from utils.errors import send_user_error as _sue
        return await _sue(hm, "invalid_link", via="edit")

    files = await get_files(url)
    if not files:
        from utils.errors import send_user_error as _sue
        return await _sue(hm, "api_unavailable", via="edit")

    # Max files per request check (configurable)
    max_files = MAX_FILES_PER_REQUEST
    if len(files) > max_files and not is_premium and not is_owner and not is_admin(m.sender_id):
        return await hm.edit(
            f"⚠️ This link has **{len(files)} files**.\n"
            f"Free users can download max **{max_files}** file{'s' if max_files != 1 else ''} per link.\n"
            f"Upgrade to **Premium** for unlimited.",
            buttons=[
                [Button.url("⭐ Upgrade Premium", "https://t.me/abdul97233")],
                [Button.inline("📋 View Plans", data="plan_show")],
            ],
        )

    # Set cooldown after successful API call (skip for premium/admin/owner)
    if not is_premium and not is_admin(m.sender_id) and not is_owner:
        set_cooldown(m.sender_id)

    # Premium users get all files, free users get only the first one (owner gets all)
    if is_premium or is_owner:
        files_to_process = files
    else:
        files_to_process = files[:1]
    total = len(files_to_process)

    # Free-tier file size limit (applies before the cache path too)
    free_size_limit = int(FREE_MAX_FILE_SIZE_MB) * 1024 * 1024
    if (
        total == 1
        and not is_premium
        and not is_admin(m.sender_id)
        and not is_owner
        and int(files_to_process[0].get("sizebytes", 0) or 0) > free_size_limit
    ):
        return await hm.edit(
            f"Sorry! File is too big.\n"
            f"Free users can download up to **{FREE_MAX_FILE_SIZE_MB} MB** per file.\n"
            f"This file is **{files_to_process[0]['size']}**.\n"
            f"Upgrade to **Premium** for no size limit.",
            buttons=[
                [Button.url("⭐ Upgrade Premium", "https://t.me/abdul97233")],
                [Button.inline("📋 View Plans", data="plan_show")],
            ],
        )

    # Cached forwarding — only for single-file links (with URL verification)
    fileid = db.get(shorturl)
    if fileid and total == 1:
        try:
            # Parse cached data (could be just message IDs or JSON with URL)
            cached_data = None
            try:
                import json as _json
                cached_data = _json.loads(fileid)
            except Exception:
                pass
            
            ids = []
            cached_url = None
            if cached_data and isinstance(cached_data, dict):
                ids = cached_data.get("ids", [])
                cached_url = cached_data.get("url")
            else:
                # Legacy format: just comma-separated message IDs
                ids = [int(x) for x in str(fileid).split(",")]
            
            # Verify URL matches - skip cache if we can't verify
            if cached_url is None:
                log.info(f"Cache has no URL (legacy format), skipping cache for {url}")
                raise Exception("No URL in cache, skipping cache")
            if cached_url != url:
                log.info(f"Cache URL mismatch: cached={cached_url} vs current={url}")
                raise Exception("URL mismatch, skipping cache")
            
            cached_msgs = await bot.get_messages(PRIVATE_CHAT_ID, ids=ids)
            valid_msgs = [msg for msg in cached_msgs if msg and msg.media]
            if valid_msgs:
                data = files_to_process[0]
                user_tag = get_custom_tag(m.sender_id)
                tag_str = f" ({user_tag})" if user_tag else ""
                cached_caption = f"""
┏━━━━━━━━━━⍟
┃ 𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫 𝐁𝐨𝐭
┗━━━━━━━━━━━━━━━━━⍟
╔══════════⍟
╟➣𝙁𝙞𝙡𝙚 𝙉𝙖𝙢𝙚: `{caption_name(data['file_name'])}`
╟➣𝙎𝙞𝙯𝙚: **{data['size']}**
╟➣𝗧𝐞𝐫𝐚𝐁𝐨𝐱 𝗟𝗶𝗻𝗸 : [Original Link]({escape_markdown(url).replace(')', '%29')})
╟➣𝗙𝗶𝗿𝘀𝘁 𝗡𝗮𝗺𝗲: {escape_markdown(m.sender.first_name)}{tag_str}
╟➣𝗨𝘀𝗲𝗿𝗻𝗮𝗺𝗲: @{escape_markdown(m.sender.username or '-')}
╚═════════════════⍟
         @NTMpro
"""
                if len(valid_msgs) == 1:
                    await bot.send_file(
                        m.chat.id,
                        file=valid_msgs[0].media,
                        caption=cached_caption,
                        supports_streaming=True,
                    )
                else:
                    for cm in valid_msgs:
                        await bot.send_file(
                            m.chat.id,
                            file=cm.media,
                            supports_streaming=True,
                        )
                _record_dl(m.sender_id, 0, shorturl, True)
                await hm.delete()
                db.set(
                    f"check_{m.sender_id}",
                    int(count) + 1 if count else 1,
                    ex=3600,
                )
                return
        except Exception as e:
            log.info(f"Cache forward failed: {e}")
            try:
                db.delete(shorturl)
            except Exception:
                pass

    user_first_name = m.sender.first_name
    user_username = m.sender.username
    cansend = CanSend(interval=2)

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)

    # ---- Single file: original detailed flow ----
    if total == 1:
        data = files_to_process[0]

        fname_lower = data["file_name"].lower()
        file_ext = "." + fname_lower.rsplit(".", 1)[-1] if "." in fname_lower else ""
        if file_ext not in SUPPORTED_EXTENSIONS:
            supported = ", ".join(sorted(set(VIDEO_EXTENSIONS | PHOTO_EXTENSIONS)))
            return await hm.edit(
                f"Sorry! File type `{file_ext}` is not supported.\nSupported: {supported}"
            )

        start_time = time.time()

        async def progress_bar(current_downloaded, total_downloaded, state="Downloading"):
            if not cansend.can_send() or total_downloaded == 0:
                return
            bar_length = 20
            percent = min(current_downloaded / total_downloaded, 1.0)
            filled = int(percent * bar_length)
            arrow = "█" * filled
            spaces = "░" * (bar_length - filled)
            elapsed_time = time.time() - start_time
            if elapsed_time < 1:
                return
            speed = current_downloaded / elapsed_time
            speed_mb = speed / (1024 * 1024)
            remaining = (total_downloaded - current_downloaded) / speed if speed > 0 else 0
            head = f"{state} `{caption_name(data['file_name'])}`"
            bar = f"[{arrow}{spaces}] {percent:.0%}"
            spd = f"Speed: {speed_mb:.1f} MB/s"
            eta = f"ETA: {convert_seconds(remaining)}"
            sz = f"Size: {get_formatted_size(current_downloaded)} / {get_formatted_size(total_downloaded)}"
            try:
                if _edits_paused():
                    return
                await hm.edit(f"{head}\n{bar}\n{spd} | {eta}\n{sz}", parse_mode="markdown")
            except Exception as e:
                _note_flood(e)

        thumbnail = download_image_to_bytesio(data["thumb"], "thumbnail.png")

        _dest = os.path.join(DOWNLOAD_DIR, os.path.basename(data["file_name"]))
        _job = register_job(db, m.sender_id, f"dl:{data['file_name']}", msg=hm)
        _job["files"].append(_dest)
        _job["shorturl"] = shorturl
        _inflight_mine = claim_inflight(db, shorturl)
        if not _inflight_mine:
            add_waiter(db, shorturl, m.chat.id)
            unregister_job(db, m.sender_id, _job["id"])
            return await hm.edit("⏳ Same file is being downloaded right now — you'll receive it automatically.")

        download = await download_file(
            data["direct_link"], _dest, progress_bar
        )
        if not download:
            download = await _retry_download_via_fallback(
                url, data, _dest, progress_bar
            )
        total_time = time.time() - start_time
        if not download:
            return await _fail_single_dl(
                db, shorturl, hm,
                f"Sorry! Download Failed but you can download it from [here]({url}).",
                m.sender_id, _job["id"],
            )

        try:
            await hm.edit(f"✅ Downloaded `{data['file_name']}` — processing...")
        except Exception:
            pass

        file_size = os.path.getsize(download)
        skip_wm = any(fname_lower.endswith(ext) for ext in [
                    ".ts", ".mkv", ".webm", ".flv", ".avi",
                    ".m2ts", ".mts", ".vob", ".rm", ".rmvb",
                    ".asf", ".divx", ".3g2", ".3gpp2", ".mod", ".tod",
                    ".dav", ".hdv", ".svi", ".swf", ".amv", ".nsv",
                    ".roq", ".mng", ".ogm", ".trp", ".tp", ".pva",
                ])
        wm_limit = 200_000_000  # Skip watermark for files > 200MB
        if fname_lower.endswith(".mp4") and 10240 < file_size < wm_limit and not skip_wm:
            try:
                await hm.edit(f"✅ Downloaded `{data['file_name']}` — adding watermark...")
                await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(None, add_watermark, download, _job),
                    timeout=120,
                )
            except (asyncio.TimeoutError, Exception):
                log.info(f"Watermark skipped/failed for: {data['file_name']}")

        dl_quality = getattr(m, '_dl_quality', None)
        if dl_quality and dl_quality in DL_QUALITY_MAP:
            height, crf = DL_QUALITY_MAP[dl_quality]
            compressed_path = download + f".{dl_quality}.mp4"
            _job["files"].append(compressed_path)
            try:
                await hm.edit(f"✅ Downloaded `{data['file_name']}` — compressing to {dl_quality}...")
                cmd = [
                    "ffmpeg", "-y", "-i", download,
                    "-vf", f"scale=-2:{height}",
                    "-c:v", "libx264", "-crf", str(crf),
                    "-preset", "fast", "-c:a", "aac", "-b:a", "128k",
                    compressed_path,
                ]
                from utils.jobs import ffmpeg_run as _ffmpeg_run
                rc, _out, _err = await asyncio.get_event_loop().run_in_executor(
                    None, _ffmpeg_run, cmd, 180, _job)
                if rc == 0 and os.path.isfile(compressed_path):
                    os.replace(compressed_path, download)
                else:
                    log.info(f"Compression failed rc={rc}: {(_err or '')[:200]}")
                    if os.path.isfile(compressed_path):
                        os.unlink(compressed_path)
            except Exception as e:
                log.info(f"Compression failed: {e}")
                if os.path.isfile(compressed_path):
                    os.unlink(compressed_path)

        user_tag = get_custom_tag(m.sender_id)
        tag_str = f" ({user_tag})" if user_tag else ""

        # Format total time nicely
        total_time_str = f"{total_time:.1f}s"

        # Get video info (with fallback for thumbnail/duration)
        try:
            vinfo = await asyncio.wait_for(
                asyncio.get_event_loop().run_in_executor(None, get_video_info, download),
                timeout=15,
            )
        except (asyncio.TimeoutError, Exception):
            vinfo = {"duration": 0, "width": 0, "height": 0, "thumbnail": None}
        vduration = vinfo.get("duration", 0)
        vwidth = vinfo.get("width", 0)
        vheight = vinfo.get("height", 0)
        vthumb = vinfo.get("thumbnail")
        if vthumb and not thumbnail:
            from tools import bytesio_from_file as _bio_file
            thumbnail = _bio_file(vthumb, "thumb.jpg")

        caption = f"""
┏━━━━━━━━━━⍟
┃ 𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫 𝐁𝐨𝐭
┗━━━━━━━━━━━━━━━━━⍟
╔══════════⍟
╟➣𝙁𝙞𝙡𝙚 𝙉𝙖𝙢𝙚: `{caption_name(data['file_name'])}`
╟➣𝙎𝙞𝙯𝙚: **{escape_markdown(data['size'])}** 
╟➣𝗧𝐞𝐫𝐚𝐁𝐨𝐱 𝗟𝗶𝗻𝗸 : [Original Link]({escape_markdown(url).replace(')', '%29')})
╟➣𝗗𝗶𝗿𝗲𝗰𝘁 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱 𝗟𝗶𝗻𝗸 : [Click here]({data['direct_link'].replace(')', '%29')})
╟➣𝗙𝗶𝗿𝘀𝘁 𝗡𝗮𝗺𝗲: {escape_markdown(user_first_name)}{tag_str}
╟➣𝗨𝘀𝗲𝗿𝗻𝗮𝗺𝗲: @{escape_markdown(user_username or '-')}
╟➣𝐓𝐨𝐭𝐚𝐥 𝐓𝐢𝐦𝐞 𝐓𝐚𝐤𝐞𝐧: {total_time_str}
╚═════════════════⍟
         @NTMpro
"""

        sent_id = None
        try:
            api_res = await send_document_via_api(
                TG_API_BASE, BOT_TOKEN, PRIVATE_CHAT_ID, download, caption, data["file_name"], progress_bar,
                duration=vduration, width=vwidth, height=vheight, thumb=vthumb,
            )
            if api_res.get("ok"):
                sent_id = api_res["result"]["message_id"]
                log.info(f"Uploaded via custom Bot API, message_id: {sent_id}")
            else:
                try:
                    desc = str((api_res or {}).get("description", "not ok"))[:160]
                except Exception:
                    desc = "not ok"
                log.info(f"Custom Bot API not ok: {desc}")
        except Exception as e:
            log.info(f"Custom Bot API upload failed: {e}")

        if sent_id is None:
            try:
                file = await asyncio.wait_for(
                    bot.send_file(
                        PRIVATE_CHAT_ID, file=download, thumb=thumbnail if thumbnail else None,
                        progress_callback=lambda c, t: progress_bar(c, t, "Uploading"), caption=caption, video=True,
                        supports_streaming=True, duration=vduration, attributes=[], spoiler=True,
                    ),
                    timeout=300,
                )
                sent_id = file.id
            except asyncio.TimeoutError:
                log.info(f"Telethon upload timed out after 300s")
                try:
                    os.unlink(download)
                except Exception:
                    pass
                return await _fail_single_dl(
                    db, shorturl, hm,
                    f"Sorry! Upload timed out but you can download it from [here]({url}).",
                    m.sender_id, _job["id"],
                )
            except Exception as e:
                log.info(f"Telethon upload failed: {e}")
                try:
                    os.unlink(download)
                except Exception:
                    pass
                return await _fail_single_dl(
                    db, shorturl, hm,
                    f"Sorry! Upload Failed but you can download it from [here]({url}).",
                    m.sender_id, _job["id"],
                )

        if sent_id:
            if shorturl:
                import json as _json
                existing = db.get(shorturl)
                new_data = {"ids": [sent_id], "url": url}
                if existing:
                    try:
                        old = _json.loads(existing)
                        if isinstance(old, dict) and "ids" in old:
                            old["ids"].append(sent_id)
                            old["url"] = url
                            db.set(shorturl, _json.dumps(old))
                        else:
                            # Legacy format
                            db.set(shorturl, _json.dumps({"ids": [int(x) for x in str(existing).split(",")] + [sent_id], "url": url}))
                    except Exception:
                        db.set(shorturl, _json.dumps({"ids": [sent_id], "url": url}))
                else:
                    db.set(shorturl, _json.dumps({"ids": [sent_id], "url": url}))

            # Add to cached videos index for /vd command
            try:
                db.sadd("cached_videos", shorturl)
            except Exception:
                pass
            try:
                if callable(globals().get("_lib_index")):
                    globals()["_lib_index"](db, sent_id, data["file_name"],
                                            data.get("size", "?"),
                                            int(data.get("sizebytes", 0) or 0))
            except Exception:
                pass

            fwd_kwargs = dict(
                from_peer=PRIVATE_CHAT_ID, id=[sent_id], to_peer=m.chat.id,
                drop_author=True, background=True, drop_media_captions=False, with_my_score=True,
            )
            if m.is_group:
                fwd_kwargs["top_msg_id"] = m.id
            try:
                from utils.flood import patient_forward as _pf
                _fok = await _pf(bot, **fwd_kwargs)
            except Exception:
                _fok = False
            if not _fok:
                log.info("Forward failed (incl. flood-wait retry)")
                try:
                    os.unlink(download)
                except Exception:
                    pass
                return await _fail_single_dl(
                    db, shorturl, hm,
                    "Upload succeeded but delivery failed — please try again.",
                    m.sender_id, _job["id"],
                )

            try:
                os.unlink(download)
            except Exception:
                pass

            try:
                await hm.edit("✅ Video sent successfully to your chat!",
                              **({"buttons": _NO_BUTTONS} if _NO_BUTTONS is not None else {}))
            except Exception:
                pass

            try:
                if vthumb and os.path.isfile(vthumb):
                    os.unlink(vthumb)
            except Exception:
                pass

            _record_dl(m.sender_id, int(data.get("sizebytes", 0) or 0), shorturl, True)
            try:
                from utils.flood import patient_forward as _pfw, patient_send as _psw
            except Exception:
                _pfw, _psw = None, None
            for _wchat in pop_waiters(db, shorturl):
                _done = False
                if _pfw is not None:
                    try:
                        _done = await _pfw(bot, from_peer=PRIVATE_CHAT_ID, id=[sent_id],
                                           to_peer=_wchat, drop_author=True, background=True)
                    except Exception:
                        _done = False
                if not _done and _psw is not None:
                    try:
                        await _psw(bot, _wchat, "📥 A file you waited for is ready — resend the link to receive it.")
                    except Exception:
                        pass
            release_inflight(db, shorturl)
            unregister_job(db, m.sender_id, _job["id"])

            import json as _json
            history_entry = _json.dumps({
                "file": data["file_name"], "size": data["size"],
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            existing_history = db.get(f"history_{m.sender_id}")
            history_list = _json.loads(existing_history) if existing_history else []
            history_list.append(history_entry)
            if len(history_list) > 50:
                history_list = history_list[-50:]
            db.set(f"history_{m.sender_id}", _json.dumps(history_list), ex=2592000)
            db.set(f"check_{m.sender_id}", int(count) + 1 if count else 1, ex=3600)

    # ---- Multi-file (premium): parallel downloads, send as ready ----
    else:
        done_count = 0
        sent_count = 0
        failed_count = 0
        edit_lock = asyncio.Lock()

        async def update_multi_progress(status_msg=""):
            nonlocal done_count, sent_count, failed_count
            if not cansend.can_send() or _edits_paused():
                return
            bar_length = 20
            filled = int((done_count / total) * bar_length)
            arrow = "█" * filled
            spaces = "░" * (bar_length - filled)
            text = (
                f"📦 Downloading `{done_count}/{total}` files\n"
                f"[{arrow}{spaces}] {done_count/total:.0%}\n"
                f"✅ Sent: {sent_count} | ❌ Failed: {failed_count}"
            )
            if status_msg:
                text += f"\n{status_msg}"
            async with edit_lock:
                try:
                    await hm.edit(text)
                except Exception as e:
                    _note_flood(e)

        async def process_one(idx, data):
            nonlocal done_count, sent_count, failed_count
            async with download_semaphore:
                fname_lower = data["file_name"].lower()
                file_ext = "." + fname_lower.rsplit(".", 1)[-1] if "." in fname_lower else ""
                if file_ext not in SUPPORTED_EXTENSIONS:
                    done_count += 1
                    failed_count += 1
                    return

                if int(data.get("sizebytes", 0) or 0) > int(FREE_MAX_FILE_SIZE_MB) * 1024 * 1024 and not is_admin(m.sender_id) and not is_premium:
                    done_count += 1
                    failed_count += 1
                    return

                start_time = time.time()
                _mdest = os.path.join(DOWNLOAD_DIR, f"{idx:02d}_{os.path.basename(data['file_name'])}")
                _mjob = register_job(db, m.sender_id, f"dl:{data['file_name']}", msg=hm)
                _mjob["shorturl"] = shorturl
                _mjob["files"].append(_mdest)

                async def progress_bar(current, total_bytes, state="Downloading"):
                    if not cansend.can_send() or total_bytes == 0 or _edits_paused():
                        return
                    elapsed = time.time() - start_time
                    if elapsed < 1:
                        return
                    speed = current / elapsed / (1024 * 1024)
                    remaining = (total_bytes - current) / (current / elapsed) if current > 0 else 0
                    bar_length = 20
                    pct = min(current / total_bytes, 1.0)
                    filled = int(pct * bar_length)
                    bar = "█" * filled + "░" * (bar_length - filled)
                    await update_multi_progress(
                        f"⬇️ `{caption_name(data['file_name'])}`\n"
                        f"[{bar}] {pct:.0%} | {speed:.1f} MB/s | ETA {convert_seconds(remaining)}"
                    )

                download = await download_file(
                    data["direct_link"],
                    _mdest,
                    progress_bar,
                )
                if not download:
                    download = await _retry_download_via_fallback(
                        url, data,
                        _mdest,
                        progress_bar,
                    )
                if not download:
                    done_count += 1
                    failed_count += 1
                    unregister_job(db, m.sender_id, _mjob["id"])
                    _record_dl(m.sender_id, 0, shorturl, False)
                    await update_multi_progress(f"❌ Download failed: `{data['file_name']}`")
                    return

                file_size = os.path.getsize(download)
                skip_wm = any(fname_lower.endswith(ext) for ext in [
                    ".ts", ".mkv", ".webm", ".flv", ".avi",
                    ".m2ts", ".mts", ".vob", ".rm", ".rmvb",
                    ".asf", ".divx", ".3g2", ".3gpp2", ".mod", ".tod",
                    ".dav", ".hdv", ".svi", ".swf", ".amv", ".nsv",
                    ".roq", ".mng", ".ogm", ".trp", ".tp", ".pva",
                ])
                wm_limit = 200_000_000
                if fname_lower.endswith(".mp4") and 10240 < file_size < wm_limit and not skip_wm:
                    try:
                        await asyncio.wait_for(
                            asyncio.get_event_loop().run_in_executor(None, add_watermark, download, _mjob),
                            timeout=120,
                        )
                    except (asyncio.TimeoutError, Exception):
                        pass

                user_tag = get_custom_tag(m.sender_id)
                tag_str = f" ({user_tag})" if user_tag else ""
                total_time = time.time() - start_time
                caption = f"""
┏━━━━━━━━━━⍟
┃ 𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫 𝐁𝐨𝐭
┗━━━━━━━━━━━━━━━━━⍟
╔══════════⍟
╟➣𝙁𝙞𝙡𝙚 𝙉𝙖𝙢𝙚: `{caption_name(data['file_name'])}`
╟➣𝙎𝙞𝙯𝙚: **{escape_markdown(data['size'])}**
╟➣𝗧𝐞𝐫𝐚𝐁𝐨𝐱 𝗟𝗶𝗻𝗸 : [Original Link]({escape_markdown(url).replace(')', '%29')})
╟➣𝗙𝗶𝗿𝘀𝗧 𝗡𝗮𝗺𝗲: {escape_markdown(user_first_name)}{tag_str}
╟➣𝗨𝘀𝗲𝗿𝗻𝗮𝗺𝗲: @{escape_markdown(user_username or '-')}
╟➣𝐓𝐨𝐭𝐚𝐥 𝐓𝐢𝐦𝐞 𝐓𝐚𝐤𝐞𝐧: {total_time:.1f} sec
╚═════════════════⍟
         @NTMpro
"""

                try:
                    vinfo = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(None, get_video_info, download),
                        timeout=30,
                    )
                except (asyncio.TimeoutError, Exception):
                    vinfo = {"duration": 0, "width": 0, "height": 0, "thumbnail": None}
                _mthumb = vinfo.get("thumbnail")
                sent_id = None
                try:
                    api_res = await send_document_via_api(
                        TG_API_BASE, BOT_TOKEN, PRIVATE_CHAT_ID, download, caption,
                        data["file_name"], progress_bar,
                        duration=vinfo.get("duration", 0), width=vinfo.get("width", 0),
                        height=vinfo.get("height", 0), thumb=_mthumb,
                    )
                    if api_res.get("ok"):
                        sent_id = api_res["result"]["message_id"]
                except Exception as e:
                    log.info(f"Multi Bot API upload failed: {e}")

                if sent_id is None:
                    try:
                        file = await asyncio.wait_for(
                            bot.send_file(
                                PRIVATE_CHAT_ID, file=download, caption=caption,
                                video=True, supports_streaming=True, spoiler=True,
                                thumb=_mthumb if _mthumb and os.path.isfile(_mthumb) else None,
                                progress_callback=lambda c, t: progress_bar(c, t, "Uploading"),
                            ),
                            timeout=300,
                        )
                        sent_id = file.id
                    except asyncio.TimeoutError:
                        log.info(f"Multi Telethon upload timed out after 300s")
                    except Exception as e:
                        log.info(f"Multi Telethon upload failed: {e}")

                done_count += 1
                if sent_id:
                    sent_count += 1
                    if shorturl:
                        import json as _json
                        existing = db.get(shorturl)
                        new_data = {"ids": [sent_id], "url": url}
                        if existing:
                            try:
                                old = _json.loads(existing)
                                if isinstance(old, dict) and "ids" in old:
                                    old["ids"].append(sent_id)
                                    old["url"] = url
                                    db.set(shorturl, _json.dumps(old))
                                else:
                                    db.set(shorturl, _json.dumps({"ids": [int(x) for x in str(existing).split(",")] + [sent_id], "url": url}))
                            except Exception:
                                db.set(shorturl, _json.dumps({"ids": [sent_id], "url": url}))
                        else:
                            db.set(shorturl, _json.dumps({"ids": [sent_id], "url": url}))
                    # Add to cached videos index
                    try:
                        db.sadd("cached_videos", shorturl)
                    except Exception:
                        pass
                    try:
                        if callable(globals().get("_lib_index")):
                            globals()["_lib_index"](db, sent_id, data["file_name"],
                                                    data.get("size", "?"),
                                                    int(data.get("sizebytes", 0) or 0))
                    except Exception:
                        pass

                    fwd_kwargs = dict(
                        from_peer=PRIVATE_CHAT_ID, id=[sent_id], to_peer=m.chat.id,
                        drop_author=True, background=True,
                    )
                    if m.is_group:
                        fwd_kwargs["top_msg_id"] = m.id
                    try:
                        from utils.flood import patient_forward as _pfm
                        _mfok = await _pfm(bot, **fwd_kwargs)
                    except Exception:
                        _mfok = False
                    if not _mfok:
                        log.info("Forward failed (incl. flood-wait retry)")
                        failed_count += 1
                        sent_count -= 1
                        unregister_job(db, m.sender_id, _mjob["id"])
                        _record_dl(m.sender_id, 0, shorturl, False)
                        await update_multi_progress(f"❌ Delivery failed: `{data['file_name']}`")
                        return

                    try:
                        from utils.flood import patient_reply as _pr
                        await _pr(m, f"✅ `{data['file_name']}` sent!")
                    except Exception:
                        pass

                    _record_dl(m.sender_id, int(data.get("sizebytes", 0) or 0), shorturl, True)
                    unregister_job(db, m.sender_id, _mjob["id"])
                    try:
                        import json as _json2
                        _he = _json2.dumps({
                            "file": data["file_name"], "size": data["size"],
                            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        })
                        _ex = db.get(f"history_{m.sender_id}")
                        _hl = _json2.loads(_ex) if _ex else []
                        _hl.append(_he)
                        if len(_hl) > 50:
                            _hl = _hl[-50:]
                        db.set(f"history_{m.sender_id}", _json2.dumps(_hl), ex=2592000)
                    except Exception:
                        pass
                else:
                    failed_count += 1
                    unregister_job(db, m.sender_id, _mjob["id"])
                    _record_dl(m.sender_id, 0, shorturl, False)
                    await update_multi_progress(f"❌ Upload failed: `{data['file_name']}`")

                try:
                    os.unlink(download)
                except Exception:
                    pass
                try:
                    if _mthumb and os.path.isfile(_mthumb):
                        os.unlink(_mthumb)
                except Exception:
                    pass

        try:
            tasks = [process_one(idx, data) for idx, data in enumerate(files_to_process, start=1)]
            await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as e:
            log.info(f"Multi download batch failed: {e}")

        try:
            await hm.edit(
                f"✅ Complete!\n"
                f"Sent: {sent_count}/{total} | Failed: {failed_count}",
                **({"buttons": _NO_BUTTONS} if _NO_BUTTONS is not None else {}),
            )
        except Exception as e:
            _note_flood(e)



# Define /cleandownloads command for admins to free VPS storage
@bot.on(
    events.NewMessage(
        pattern="/cleandownloads",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def clean_downloads(m: UpdateNewMessage):
    if not os.path.isdir(DOWNLOAD_DIR):
        return await m.reply("Downloads folder does not exist. Nothing to clean.")

    files = [
        os.path.join(DOWNLOAD_DIR, f)
        for f in os.listdir(DOWNLOAD_DIR)
        if os.path.isfile(os.path.join(DOWNLOAD_DIR, f))
    ]

    if not files:
        return await m.reply("Downloads folder is already empty.")

    total_size = sum(os.path.getsize(f) for f in files)

    deleted = 0
    for f in files:
        try:
            os.unlink(f)
            deleted += 1
        except Exception as e:
            log.info(f"Failed to delete {f}: {e}")

    if deleted:
        return await m.reply(
            f"Cleaned **{deleted}** file(s) and freed **{get_formatted_size(total_size)}** of storage."
        )
    return await m.reply("Could not delete any files. Check permissions.")

# ---- User status panel ----
# ==================== USER STATUS ====================


async def get_user_stats(user_id: int) -> dict:
    """Get download stats for a user from Redis (delegates to commands/user_status.py)."""
    if _MODULAR_UTILS:
        try:
            return _fetch_user_stats(db, user_id)
        except Exception:
            pass
    try:
        key = f"user_stats_{user_id}"
        data = db.hgetall(key)
        if data:
            return {
                "downloads": int(data.get("total", 0)),
                "storage": int(data.get("storage", 0)),
                "last_activity": data.get("last_activity", "Never"),
            }
    except Exception:
        pass
    return {"downloads": 0, "storage": 0, "last_activity": "Never"}


@bot.on(
    events.NewMessage(
        pattern=r"/mystatus",
        incoming=True,
        outgoing=False,
    )
)
async def mystatus(m: UpdateNewMessage):
    """Show user's premium status, tags, and download stats."""
    user_id = m.sender_id
    is_premium = is_premium_user(user_id)
    user_tag = get_custom_tag(user_id)
    user_first_name = m.sender.first_name
    user_username = m.sender.username or "-"

    # Get download stats
    stats = await get_user_stats(user_id)
    downloads = stats["downloads"]
    storage = get_formatted_size(stats["storage"])
    last_activity = stats["last_activity"]

    # Premium expiry info
    premium_expiry = db.hget(PREMIUM_EXPIRY_KEY, str(user_id))
    if premium_expiry:
        try:
            expiry = datetime.fromtimestamp(float(premium_expiry))
            days_left = (expiry - datetime.now()).days
            premium_status = f"🟡 Premium expires in {max(days_left, 0)} days"
        except Exception:
            premium_status = "🟡 Premium active (no expiry set)"
    else:
        premium_status = "🆓 Free user"

    # Tag info
    tag_info = f"🏷 Tag: **{user_tag}**" if user_tag else "🏷 No custom tag"

    await m.reply(
        f"**👤 Your Status**\n\n"
        f"💰 **Premium:** {premium_status}\n"
        f"{tag_info}\n"
        f"📊 **Download Stats:**\n"
        f"• Total downloads: **{downloads}**\n"
        f"• Total storage: **{storage}**\n"
        f"• Last activity: **{last_activity}**\n\n"
        f"💡 Use /plan to check premium plans, /tag to manage your tag."
    )


# ---- Background cleanup task: auto-delete downloads older than 1 hour ----
CLEANUP_INTERVAL = 3600  # 1 hour in seconds


async def auto_cleanup_downloads():
    """Periodically delete files in DOWNLOAD_DIR older than 1 hour."""
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL)
            try:
                sweep_finished(db)
            except Exception:
                pass
            if not os.path.isdir(DOWNLOAD_DIR):
                continue
            now = time.time()
            for filename in os.listdir(DOWNLOAD_DIR):
                filepath = os.path.join(DOWNLOAD_DIR, filename)
                if os.path.isfile(filepath):
                    file_mtime = os.path.getmtime(filepath)
                    if now - file_mtime > CLEANUP_INTERVAL:
                        try:
                            os.unlink(filepath)
                            log.info(f"Auto-deleted old file: {filepath}")
                        except Exception as e:
                            log.info(f"Failed to auto-delete {filepath}: {e}")
        except asyncio.CancelledError:
            break


# ==================== OWNER ONLY: /update ====================

@bot.on(
    events.NewMessage(
        pattern="/update",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def update_bot(m: UpdateNewMessage):
    msg = await m.reply("Checking for updates...")
    try:
        cwd = os.path.dirname(os.path.abspath(__file__))

        # Stash local changes (including config.py) before pulling — only if any
        await msg.edit("Saving local changes...")
        stashed = False
        try:
            dirty = subprocess.run(
                ["git", "status", "--porcelain", "--", "config.py", "README.md"],
                capture_output=True, text=True, cwd=cwd, timeout=10,
            )
            if dirty.returncode == 0 and dirty.stdout.strip():
                sp = subprocess.run(
                    ["git", "stash", "push", "-m", "auto-stash before update", "--", "config.py", "README.md"],
                    capture_output=True, text=True, cwd=cwd, timeout=10,
                )
                stashed = sp.returncode == 0 and "No local changes" not in (sp.stdout + sp.stderr)
        except Exception:
            stashed = False

        # Pull latest
        await msg.edit("Pulling latest code from GitHub...")
        result = subprocess.run(
            ["git", "pull", "origin", "main"],
            capture_output=True, text=True, cwd=cwd, timeout=30,
        )
        output = result.stdout.strip()
        errors = result.stderr.strip()

        if result.returncode == 0:
            if "Already up to date" in output:
                # Restore stashed config (only if we stashed)
                if stashed:
                    subprocess.run(
                        ["git", "stash", "pop"],
                        capture_output=True, text=True, cwd=cwd, timeout=10,
                    )
                await msg.edit("Already up to date! No changes found.")
            else:
                # Restore stashed config (only if we stashed)
                pop_warn = ""
                if stashed:
                    pop = subprocess.run(
                        ["git", "stash", "pop"],
                        capture_output=True, text=True, cwd=cwd, timeout=10,
                    )
                    if pop.returncode != 0:
                        pop_warn = "\n\nWARNING: `git stash pop` failed — config.py may still be stashed! Check VPS."
                # Safety: never restart into broken code
                await msg.edit("Verifying pulled code...")
                check = subprocess.run(
                    [sys.executable, "-m", "py_compile", "main.py", "tools.py",
                     "terabox.py", "cansend.py", "commands/admin_users.py",
                     "commands/analytics.py", "commands/maintenance.py",
                     "commands/ux.py", "commands/redeem_core.py",
                     "commands/config_editor.py", "commands/user_status.py",
                     "commands/broadcast.py", "utils/tags.py", "utils/premium.py",
                     "utils/loadbalancer.py"],
                    capture_output=True, text=True, cwd=cwd, timeout=30,
                )
                if check.returncode != 0:
                    return await msg.edit(
                        "Update pulled BUT new code has syntax errors — NOT restarting.\n\n"
                        f"`{(check.stderr or check.stdout)[:800]}`"
                        f"{pop_warn}"
                    )
                await msg.edit(
                    "Update completed!\n\n"
                    f"`{output}`"
                    f"{pop_warn}"
                )
                # Send separate restart message (visible even after restart)
                await m.reply("Restarting bot now...")
                try:
                    db.set("boot_notify", m.chat.id)
                except Exception:
                    pass
                await asyncio.sleep(5)
                os.execl(sys.executable, sys.executable, *sys.argv)
        else:
            # Try to restore stash even on error (only if we stashed)
            if stashed:
                subprocess.run(
                    ["git", "stash", "pop"],
                    capture_output=True, text=True, cwd=cwd, timeout=10,
                )
            await msg.edit(f"Update failed!\n\n`{errors or output}`")
    except Exception as e:
        await msg.edit(f"Update error: `{e}`")


# ==================== /restart — NORMAL RESTART ====================

@bot.on(
    events.NewMessage(
        pattern="/restart",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def restart_bot(m: UpdateNewMessage):
    try:
        from utils.flood import patient_reply as _prr
        await _prr(m, "Restarting bot...")
    except Exception:
        pass
    try:
        db.set("boot_notify", m.chat.id)
    except Exception:
        pass
    await asyncio.sleep(2)
    os.execl(sys.executable, sys.executable, *sys.argv)


# ==================== /force — FORCE RESTART (KILL + START) ====================

@bot.on(
    events.NewMessage(
        pattern="/force",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def force_restart(m: UpdateNewMessage):
    try:
        from utils.flood import patient_reply as _prf
        await _prf(m, "Force restarting bot...")
    except Exception:
        pass
    try:
        db.set("boot_notify", m.chat.id)
    except Exception:
        pass
    await asyncio.sleep(2)
    os.execl(sys.executable, sys.executable, *sys.argv)


# ==================== /rollback — GIT ROLLBACK (OWNER ONLY) ====================

@bot.on(
    events.NewMessage(
        pattern=r"^/rollback(?:\s+(\S+))?$",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def rollback_bot(m: UpdateNewMessage):
    """Rollback bot to a previous commit. Usage: /rollback [commit_hash]"""
    import subprocess
    commit = m.pattern_match.group(1)
    if not commit:
        # Show last 10 commits for reference
        try:
            result = subprocess.run(
                ["git", "log", "--oneline", "-10"],
                capture_output=True, text=True, timeout=10, cwd=os.path.dirname(os.path.abspath(__file__))
            )
            commits = result.stdout.strip()
            return await m.reply(
                f"**Usage:** `/rollback <commit_hash>`\n\n"
                f"**Recent commits:**\n```\n{commits}\n```\n"
                f"Use `/rollback <commit_hash>` to rollback to that commit.",
                parse_mode="markdown",
            )
        except Exception as e:
            return await m.reply(f"Error fetching commits: `{e}`")

    # Perform rollback
    repo_path = os.path.dirname(os.path.abspath(__file__))
    try:
        await m.reply(f"🔄 Rolling back to `{commit}`...")
        
        # Reset to commit
        result = subprocess.run(
            ["git", "reset", "--hard", commit],
            capture_output=True, text=True, timeout=30, cwd=repo_path
        )
        if result.returncode != 0:
            return await m.reply(f"❌ Git reset failed:\n```\n{result.stderr}\n```")
        
        await m.reply(f"✅ Rolled back to `{commit}`\nRestarting bot...")
        
        # Restart bot
        try:
            db.set("boot_notify", m.chat.id)
        except Exception:
            pass
        await asyncio.sleep(2)
        os.execl(sys.executable, sys.executable, *sys.argv)
        
    except Exception as e:
        await m.reply(f"❌ Rollback failed: `{e}`")


# ==================== /vd — RANDOM VIDEO FROM CACHE (ADMIN/OWNER) ====================

@bot.on(
    events.NewMessage(
        pattern=r"^/vd(?:\s+(\d+))?$",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def random_video_from_cache(m: UpdateNewMessage):
    """Get random video(s) from cache. Usage: /vd [count]"""
    args = (m.pattern_match.group(1) or "").strip()
    count = int(args) if args else 1
    if count < 1:
        count = 1
    if count > 50:
        return await m.reply("❌ Maximum 50 videos at once.")
    
    try:
        # Get cached video keys from dedicated set (fast!)
        try:
            cached_keys = db.smembers("cached_videos")
            if not cached_keys:
                raise Exception("Set empty, will rebuild")
            # Convert to list and filter to strings
            key_list = []
            for k in cached_keys:
                key = k if isinstance(k, str) else k.decode()
                key_list.append(key)
        except Exception:
            # Fallback: rebuild set from existing cache entries
            await m.reply("🔄 Rebuilding cache index from existing entries...")
            key_list = []
            rebuilt = 0
            
            # Run rebuild in executor with timeout
            def _rebuild():
                local_keys = []
                local_rebuilt = 0
                for key in db.scan_iter("*"):
                    k = key if isinstance(key, str) else key.decode()
                    if k.startswith(("user_limit:", "check_", "dl:", "queue:", "queue:paused:", "active_", "member_since:", "all_known_users", "stats:", "history_", "user_stats_", "api_template:", "api_endpoints", "boot_notify", "user_lang", "custom_tags", "gc_", "referral_", "referral_code:", "referral_used:", "premium_", "banned_", "maintenance")):
                        continue
                    try:
                        if db.type(key) != b"string" and db.type(key) != "string":
                            continue
                    except Exception:
                        continue
                    val = db.get(key)
                    if val:
                        v = val if isinstance(val, str) else val.decode()
                        try:
                            import json as _json
                            data = _json.loads(v)
                            if isinstance(data, dict) and "ids" in data and "url" in data:
                                local_keys.append(k)
                                local_rebuilt += 1
                        except Exception:
                            pass
                return local_keys, local_rebuilt
            
            loop = asyncio.get_running_loop()
            import concurrent.futures
            # Run with 60-second timeout
            future = loop.run_in_executor(None, _rebuild)
            try:
                key_list, rebuilt = await asyncio.wait_for(future, timeout=60.0)
            except asyncio.TimeoutError:
                await m.reply("⏰ Rebuild timed out (60s). Try again or check Redis size.")
                return
            
            if key_list:
                # Rebuild the set (back on event loop)
                try:
                    db.delete("cached_videos")
                    for k in key_list:
                        db.sadd("cached_videos", k)
                    await m.reply(f"✅ Rebuilt cache index with **{rebuilt}** entries.")
                except Exception:
                    pass
        
        if not key_list:
            return await m.reply("❌ No cached videos found.")
        
        # Pick random entries
        import random
        random.shuffle(key_list)
        selected_keys = key_list[:count]
        
        await m.reply(f"🎲 Sending **{len(selected_keys)}** random cached video(s)...")
        
        sent = 0
        for shorturl in selected_keys:
            try:
                val = db.get(shorturl)
                if not val:
                    continue
                v = val if isinstance(val, str) else val.decode()
                import json as _json
                data = _json.loads(v)
                ids = data.get("ids", [])
                if not ids:
                    continue
                cached_msgs = await bot.get_messages(PRIVATE_CHAT_ID, ids=ids)
                valid_msgs = [msg for msg in cached_msgs if msg and msg.media]
                if not valid_msgs:
                    continue
                for msg in valid_msgs:
                    await bot.send_message(
                        m.chat.id,
                        f"🎬 **Random from cache**\nSource: {data.get('url', 'Unknown')}",
                        parse_mode="markdown",
                    )
                    await bot.forward_messages(m.chat.id, msg.id, from_peer=PRIVATE_CHAT_ID, drop_author=True)
                    sent += 1
                    await asyncio.sleep(1)
            except Exception as e:
                log.info(f"Cache forward failed for {shorturl}: {e}")
        
        await m.reply(f"✅ Sent **{sent}** random video(s) from cache.")
        
    except Exception as e:
        await m.reply(f"❌ Error: `{e}`")


# ==================== OWNER ONLY: /setstorage ====================

def _read_config_storage():
    """Read PRIVATE_CHAT_ID straight from config.py file (None if unreadable)."""
    import re as _re
    try:
        cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
        with open(cfg, "r", encoding="utf-8") as f:
            src = f.read()
        mm = _re.search(r"^PRIVATE_CHAT_ID\s*=\s*(-?\d+)", src, _re.MULTILINE)
        return int(mm.group(1)) if mm else None
    except Exception:
        return None


def _write_config_storage(new_id):
    """Rewrite PRIVATE_CHAT_ID line in local config.py. Returns True/False."""
    import re as _re
    cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    with open(cfg, "r", encoding="utf-8") as f:
        src = f.read()
    updated, n = _re.subn(r"^PRIVATE_CHAT_ID\s*=\s*-?\d+",
                          f"PRIVATE_CHAT_ID = {int(new_id)}", src, count=1, flags=_re.MULTILINE)
    if not n:
        return False
    with open(cfg, "w", encoding="utf-8") as f:
        f.write(updated)
    return True


@bot.on(
    events.NewMessage(
        pattern=r"^/setstorage\s*$",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_storage_usage(m: UpdateNewMessage):
    try:
        persisted = db.get("storage_chat_id")
    except Exception:
        persisted = None
    await m.reply(
        f"**Usage:** `/setstorage <chat_id>`\n"
        f"Example: `/setstorage -1001684570979`\n\n"
        f"Active: `{PRIVATE_CHAT_ID}` | Persisted: `{persisted}`"
    )


@bot.on(
    events.NewMessage(
        pattern=r"/setstorage\s+([-\u2013\u2014\u2212]?\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_storage(m: UpdateNewMessage):
    match = m.pattern_match
    raw = match.group(1)
    for _dash in ("\u2013", "\u2014", "\u2212"):
        raw = raw.replace(_dash, "-")
    new_id = int(raw)
    global PRIVATE_CHAT_ID
    PRIVATE_CHAT_ID = new_id
    try:
        db.set("storage_chat_id", new_id)
        saved = "Redis: saved."
    except Exception:
        saved = "Redis: FAILED (unavailable) — restart will revert unless config file saved."
    try:
        cfg_saved = "config.py: updated." if _write_config_storage(new_id) else "config.py: line not found."
    except Exception as e:
        cfg_saved = f"config.py: FAILED (`{e}`)."
    await m.reply(
        f"Storage chat updated to `{PRIVATE_CHAT_ID}`.\n"
        f"Files will now upload to the new chat.\n{saved}\n{cfg_saved}\n"
        f"Note: files cached from the old chat stay there; old links still forward from it."
    )


@bot.on(
    events.NewMessage(
        pattern=r"/getstorage",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def get_storage(m: UpdateNewMessage):
    try:
        persisted = db.get("storage_chat_id")
    except Exception:
        persisted = None
    await m.reply(
        f"Active (runtime): `{PRIVATE_CHAT_ID}`\n"
        f"Redis override: `{persisted}`\n"
        f"config.py file: `{_read_config_storage()}`\n"
        f"Boot default: `{CHAT_ID_DEFAULT}`"
    )


# ==================== OWNER ONLY: /setforce ====================

@bot.on(
    events.NewMessage(
        pattern=r"/setforce\s+(channel|group)\s+(\S+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_force(m: UpdateNewMessage):
    match = m.pattern_match
    ftype = match.group(1)
    value = match.group(2)
    global FORCE_CHANNELS, FORCE_GROUPS
    if ftype == "channel":
        if value not in FORCE_CHANNELS:
            FORCE_CHANNELS.append(value)
        await m.reply(f"Force channel updated.\nCurrent channels: {FORCE_CHANNELS}")
    elif ftype == "group":
        if value not in FORCE_GROUPS:
            FORCE_GROUPS.append(value)
        await m.reply(f"Force group updated.\nCurrent groups: {FORCE_GROUPS}")


# ==================== OWNER ONLY: /removeforce ====================

@bot.on(
    events.NewMessage(
        pattern=r"/removeforce\s+(channel|group)\s+(\S+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def remove_force(m: UpdateNewMessage):
    match = m.pattern_match
    ftype = match.group(1)
    value = match.group(2)
    global FORCE_CHANNELS, FORCE_GROUPS
    if ftype == "channel":
        if value in FORCE_CHANNELS:
            FORCE_CHANNELS.remove(value)
        await m.reply(f"Force channel removed.\nCurrent channels: {FORCE_CHANNELS}")
    elif ftype == "group":
        if value in FORCE_GROUPS:
            FORCE_GROUPS.remove(value)
        await m.reply(f"Force group removed.\nCurrent groups: {FORCE_GROUPS}")


# ==================== /adcmd — ALL ADMIN & OWNER COMMANDS ====================

@bot.on(
    events.NewMessage(
        pattern="/adcmd",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def admin_commands(m: UpdateNewMessage):
    is_owner = m.sender_id == OWNER_ID

    text = """
┏━━━━━━━━━━⍟
┃ 𝘼𝙙𝙢𝙞𝙣 & 𝙊𝙬𝙣𝙚𝙧 𝘾𝙤𝙢𝙢𝙖𝙣𝙙𝙨
┗━━━━━━━━━━━━━━━━━⍟

**── Premium Management ──**
/pre `<user_id>` `<duration>` — Promote to premium
/de `<user_id>` — Demote from premium
/premium_users — List all premium with expiry
/demote_all_premium — Remove all premium
/addpremium `<id>` `<days>` — Grant premium days
/delpremium `<id>` — Revoke premium
/renew `<id>` `<days>` — Renew/extend premium
/userstats `[id]` — Per-user download stats
/premium — Premium & free-user management panel
/planprice `<days>` `<₹>` — Change plan price
/planadd `<days>` `<₹>` — Add/update a plan
/planremove `<days>` — Remove a plan
/planlabel `<days>` `EN | HI | NE` — Set plan labels
/planbadge `<days>` `EN | HI | NE` — Set plan badges
/planreset — Reset plans to defaults
/planpreview — Preview the plan card
/setplan `<text>` — Custom full plan card
/setplanreset — Clear custom plan text

**Duration:** `1d` `2d` `3d` `5d` `7d` `1w` `2w` `1m` `unlimited`

**── Gift Cards ──**
/gen `<duration>` `[count]` — Generate gift cards
/gclist — List all gift cards
/gcdel `<code>` — Delete a gift card
/gcheck `<code>` — Validate a gift card

**── User Management ──**
/finduser `<id>` — Lookup user (status/premium/tag)
/ban `<user_id>` — Ban user
/unban `<user_id>` — Unban user
/banned_users — List banned users
/masstag `<id1,id2>` `<tag>` — Tag many users
/untag `<id1,id2>` — Remove tags
/remove `<user_id>` — Remove user rate limit
/broadcast `<message>` — Broadcast (owner only)
/broadcast_legacy `<message>` — Broadcast via channel
/announce `<minutes>` `<message>` — Scheduled broadcast

**── Bot Management ──**
/stats — Bot statistics + top users/links
/usage — Disk, RAM, CPU usage
/logs `[count]` — Recent error logs
/errors `[count]` — Recent download failures
/apihealth — Primary/fallback API status
/logrotate — Rotate bot.log now (auto daily)
/configview — View runtime config
/configset `<KEY>` `<VALUE>` — Edit runtime config
/configreset `<KEY>` — Reset key to default
/setlimit `free|premium` `<n>` — Set download limit
/maxfiles `<number>` — Set max files per request
/setcooldown `<seconds>` — Set download cooldown
/userlimit `<user_id>` `<n>` — Custom user limit (0 = unlimited)
/showlimit `[user_id]` — Show current limits (or specific user)
/setapi `<primary|fallback>` `<template>` — Rotate API live
/reloadconfig — Reload API templates
/backup — Full Redis snapshot
/restore — Restore (reply to backup file)
/reindex — Rebuild file library (owner)
/cleandownloads — Clean downloads folder

**── Media Tools ──**
/mp3 — Reply to video → bitrate menu (128/192/256/320)
/compress — Reply to video → resolution menu (480/720/1080)
/dl `<link>` — Download original quality
/dl `720p` `<link>` — Download + compress 720p
/dl `480p` `<link>` — Download + compress 480p
/folder `<link>` — Download entire folder (premium)
/quick `<link>` — Fast single-file download
/preview `<link>` — Preview first 3 files
/search `<name>` — Find files in the library
/mystatus — Your premium/tag/stats
/mystats — Download statistics
/ref — Invite friends, earn Premium
/cancel — Cancel active downloads
/setthumb — Reply to image → set thumbnail (premium)
/removethumb — Remove custom thumbnail
/lang `<code>` — Set language (en/ne/hi)
"""
    if is_owner:
        text += """
**── Owner Only ──**
/update — Pull latest code & restart bot
/setstorage `<chat_id>` — Update storage chat
/getstorage — Show active/persisted storage IDs
/setforce channel `@username` — Add force channel
/setforce group `@username` — Add force group
/removeforce channel `@username` — Remove force channel
/removeforce group `@username` — Remove force group
/panic — 🚨 Emergency stop all services
/resume — Bring bot back online
/maintenance [on/off] — Toggle maintenance mode
/auditlog `[count]` — View admin action log
/maxfiles `<number>` — Set max files per request
/setcooldown `<seconds>` — Set download cooldown
/setlimit `free|premium` `<n>` — Set download limits
/userlimit `<user_id>` `<n>` — Custom user limit (0 = unlimited)
/showlimit `[user_id]` — Show current limits (or specific user)
/config_backup — Send config.py to bot
/set_config — Restore config.py (reply to file)

**── Admin Management (Owner) ──**
/addadmin `<user_id>` — Add new admin
/removeadmin `<user_id>` — Remove admin
/adminlist — List all admins
"""

    await m.reply(text, parse_mode="markdown")


# ==================== /history — USER DOWNLOAD HISTORY ====================

@bot.on(
    events.NewMessage(
        pattern="/history",
        incoming=True,
        outgoing=False,
    )
)
async def user_history(m: UpdateNewMessage):
    import json as _json
    raw = db.get(f"history_{m.sender_id}")
    if not raw:
        return await m.reply("No download history yet.")

    history = _json.loads(raw)
    lines = []
    for i, entry in enumerate(reversed(history), 1):
        e = _json.loads(entry)
        lines.append(f"{i}. `{e['file']}` ({e['size']}) — {e['time']}")

    text = f"**Your Download History ({len(history)}):**\n\n" + "\n".join(lines)
    if len(text) > 4000:
        text = text[:4000] + "\n..."
    await m.reply(text, parse_mode="markdown")


# ==================== CUSTOM THUMBNAIL — PREMIUM ====================

THUMB_KEY = "custom_thumbs"  # HASH: user_id → thumbnail bytes path

@bot.on(
    events.NewMessage(
        pattern="/setthumb",
        incoming=True,
        outgoing=False,
    )
)
async def set_thumbnail(m: UpdateNewMessage):
    if not is_premium_user(m.sender_id):
        return await m.reply("Premium feature only.\nUse /plan to check plans.")

    if not m.is_reply:
        return await m.reply("Reply to an image with `/setthumb` to set your custom thumbnail.")

    replied = await m.get_message()
    if not replied.photo:
        return await m.reply("Please reply to a **photo/image** only.")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    thumb_path = os.path.join(DOWNLOAD_DIR, f"thumb_{m.sender_id}.jpg")
    await bot.download_media(replied, thumb_path)
    db.hset(THUMB_KEY, str(m.sender_id), thumb_path)
    await m.reply("✅ Custom thumbnail set!\nIt will be used on your downloads.")


@bot.on(
    events.NewMessage(
        pattern="/removethumb",
        incoming=True,
        outgoing=False,
    )
)
async def remove_thumbnail(m: UpdateNewMessage):
    uid = str(m.sender_id)
    thumb_path = db.hget(THUMB_KEY, uid)
    if thumb_path and os.path.isfile(thumb_path):
        os.unlink(thumb_path)
    db.hdel(THUMB_KEY, uid)
    await m.reply("✅ Custom thumbnail removed.")


def get_user_thumbnail(user_id):
    """Get custom thumbnail path for user, or None."""
    thumb_path = db.hget(THUMB_KEY, str(user_id))
    if thumb_path and os.path.isfile(thumb_path):
        return thumb_path
    return None


# ==================== LANGUAGE SELECTOR ====================

LANG_KEY = "user_lang"  # HASH: user_id → language code

LANGUAGES = {
    "en": "English",
    "ne": "Nepali",
    "hi": "Hindi",
}

LANG_MESSAGES = {
    "en": {
        "welcome": "Welcome! Send me a TeraBox link to download.",
        "processing": "Sending you the media wait...",
        "success": "✅ Video sent successfully to your chat!",
        "download_fail": "Download Failed but you can download it from {link}.",
        "upload_fail": "Upload Failed but you can download it from {link}.",
        "unsupported": "File type `{ext}` is not supported.\nSupported: {formats}",
        "too_big": "Sorry! File is too big. Free users can download up to 200MB per file and this file is of {size}.",
        "rate_limit": "You've reached your limit ({limit} downloads/hour).\nTry again in {time}.\nUpgrade to Premium for unlimited downloads.",
        "join_required": "Please join {chat} then send me the link again.",
        "invalid_link": "Seems like your link is invalid.",
        "api_error": "Sorry! API is dead or maybe your link is broken.",
        "no_history": "No download history yet.",
        "history_title": "Your Download History ({count}):",
        "thumb_set": "✅ Custom thumbnail set!",
        "thumb_removed": "✅ Custom thumbnail removed.",
        "thumb_premium": "Premium feature only.\nUse /plan to check plans.",
        "thumb_reply_photo": "Please reply to a **photo/image** only.",
        "lang_set": "Language set to {lang}.",
    },
    "ne": {
        "welcome": "स्वागत छ! डाउनलोड गर्न TeraBox लिङ्क पठाउनुहोस्।",
        "processing": "मिडिया पठाइरहेको छ, कृपया पर्खनुहोस्...",
        "success": "✅ भिडियो सफलतापूर्वक तपाईंको च्याटमा पठाइयो!",
        "download_fail": "डाउनलोड असफल तर तपाईंले यहाँबाट डाउनलोड गर्न सक्नुहुन्छ: {link}",
        "upload_fail": "अपलोड असफल तर तपाईंले यहाँबाट डाउनलोड गर्न सक्नुहुन्छ: {link}",
        "unsupported": "फाइल प्रकार `{ext}` समर्थित छैन।\nसमर्थित: {formats}",
        "too_big": "खेद छ! फाइल धेरै ठूलो छ। निःशुल्क प्रयोगकर्ताले प्रति फाइल 200MB सम्म मात्र डाउनलोड गर्न सक्छन् र यो फाइल {size} को छ।",
        "rate_limit": "तपाईंको सीमा पुग्यो ({limit} भिडियो/घण्टा)।\n{time} मा फेरि प्रयास गर्नुहोस्।\nअसीमित डाउनलोडको लागि Premium मा अपग्रेड गर्नुहोस्।",
        "join_required": "कृपया {chat} मा सामेल हुनुहोस् र फेरि लिङ्क पठाउनुहोस्।",
        "invalid_link": "तपाईंको लिङ्क अमान्य जस्तो देखिन्छ।",
        "api_error": "खेद छ! API मृत छ वा तपाईंको लिङ्क टुटेको छ।",
        "no_history": "अझैसम्म डाउनलोड इतिहास छैन।",
        "history_title": "तपाईंको डाउनलोड इतिहास ({count}):",
        "thumb_set": "✅ कस्टम थम्बनेल सेट भयो!",
        "thumb_removed": "✅ कस्टम थम्बनेल हटाइयो।",
        "thumb_premium": "Premium सुविधा मात्र।\nयोजना हेर्न /plan प्रयोग गर्नुहोस्।",
        "thumb_reply_photo": "कृपया **फोटो/तस्बिर** मा मात्र रिप्लाई गर्नुहोस्।",
        "lang_set": "भाषा {lang} मा सेट भयो।",
    },
    "hi": {
        "welcome": "स्वागत है! डाउनलोड करने के लिए TeraBox लिंक भेजें।",
        "processing": "मीडिया भेज रहे हैं, कृपया प्रतीक्षा करें...",
        "success": "✅ वीडियो सफलतापूर्वक आपके चैट में भेजा गया!",
        "download_fail": "डाउनलोड विफल लेकिन आप यहां से डाउनलोड कर सकते हैं: {link}",
        "upload_fail": "अपलोड विफल लेकिन आप यहां से डाउनलोड कर सकते हैं: {link}",
        "unsupported": "फाइल प्रकार `{ext}` समर्थित नहीं है।\nसमर्थित: {formats}",
        "too_big": "माफ़ करें! फाइल बहुत बड़ी है। फ्री यूज़र प्रति फाइल केवल 200MB तक डाउनलोड कर सकते हैं और यह फाइल {size} की है।",
        "rate_limit": "आपकी सीमा पूरी हो गई ({limit} वीडियो/घंटा)।\n{time} में फिर से प्रयास करें।\nअसीमित डाउनलोड के लिए Premium में अपग्रेड करें।",
        "join_required": "कृपया {chat} में शामिल हों और फिर लिंक भेजें।",
        "invalid_link": "आपका लिंक अमान्य लगता है।",
        "api_error": "माफ़ करें! API डेड है या आपका लिंक टूटा है।",
        "no_history": "अभी तक कोई डाउनलोड इतिहास नहीं।",
        "history_title": "आपका डाउनलोड इतिहास ({count}):",
        "thumb_set": "✅ कस्टम थंबनेल सेट हो गया!",
        "thumb_removed": "✅ कस्टम थंबनेल हटा दिया गया।",
        "thumb_premium": "केवल Premium सुविधा।\nप्लान देखने के लिए /plan का उपयोग करें।",
        "thumb_reply_photo": "कृपया केवल **फोटो/तस्वीर** का उत्तर दें।",
        "lang_set": "भाषा {lang} में सेट हो गई।",
    },
}


def get_lang(user_id):
    """Get user language code."""
    return db.get(f"{LANG_KEY}_{user_id}") or "en"


def t(user_id, key, **kwargs):
    """Get translated message for user."""
    lang = get_lang(user_id)
    msg = LANG_MESSAGES.get(lang, LANG_MESSAGES["en"]).get(key, LANG_MESSAGES["en"].get(key, key))
    if kwargs:
        msg = msg.format(**kwargs)
    return msg


@bot.on(
    events.NewMessage(
        pattern=r"/lang(?:\s+(\w+))?",
        incoming=True,
        outgoing=False,
    )
)
async def set_language(m: UpdateNewMessage):
    lang_code = m.pattern_match.group(1)
    if not lang_code or lang_code.lower() not in LANGUAGES:
        lang_list = "\n".join([f"`{k}` — {v}" for k, v in LANGUAGES.items()])
        return await m.reply(
            f"**Select Language:**\n\n{lang_list}\n\nUsage: `/lang ne`"
        )
    lang_code = lang_code.lower()
    db.set(f"{LANG_KEY}_{m.sender_id}", lang_code)
    await m.reply(t(m.sender_id, "lang_set", lang=LANGUAGES[lang_code]))


# ==================== DOWNLOAD — /dl <quality> <link> ====================

@bot.on(
    events.NewMessage(
        pattern=r"/dl(?:\s+(\w+))?\s+(https?://\S+)",
        incoming=True,
        outgoing=False,
    )
)
async def dl_command(m: UpdateNewMessage):
    quality = m.pattern_match.group(1)
    url = m.pattern_match.group(2)

    if not url:
        return await m.reply(
            "Usage:\n"
            "- `/dl <link>` — Original quality\n"
            "- `/dl 720p <link>` — Compress to 720p\n"
            "- `/dl 480p <link>` — Compress to 480p\n\n"
            "Qualities: 144p, 240p, 360p, 480p, 720p, 1080p"
        )

    if quality:
        quality = quality.lower()
        if quality not in DL_QUALITY_MAP:
            q_list = ", ".join(DL_QUALITY_MAP.keys())
            return await m.reply(f"Invalid quality: `{quality}`\nValid: {q_list}")

    # Set text to URL and pass quality info
    m.text = url
    m._dl_quality = quality if quality else None
    await handle_message(m)


# ==================== FOLDER DOWNLOAD ====================

@bot.on(
    events.NewMessage(
        pattern=r"/folder\s+(https?://\S+)",
        incoming=True,
        outgoing=False,
    )
)
async def folder_download(m: UpdateNewMessage):
    url = m.pattern_match.group(1)

    if db.sismember(BANNED_USERS_KEY, str(m.sender_id)):
        return await m.reply("🚫 You are banned from using this bot.")

    if not is_premium_user(m.sender_id):
        return await m.reply("Folder download is a **premium feature**.\nUse /plan to check plans.")

    if is_maintenance() and not is_admin(m.sender_id):
        return await m.reply("🔧 Bot is currently under maintenance. Please try again later.")

    hm = await m.reply(
        "Fetching folder contents...",
        buttons=[[Button.inline("❌ Cancel", data="jobx_tap")]],
    )

    files = await get_files(url)
    if not files:
        return await hm.edit("Sorry! Could not fetch folder contents.")

    if len(files) == 1:
        m.text = url
        return await handle_message(m)

    total = len(files)
    cansend = CanSend(interval=2)
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)

    done_count = 0
    sent_count = 0
    failed_count = 0
    edit_lock = asyncio.Lock()

    async def update_progress(status_msg=""):
        nonlocal done_count, sent_count, failed_count
        if not cansend.can_send() or _edits_paused():
            return
        bar_length = 20
        filled = int((done_count / total) * bar_length)
        arrow = "█" * filled
        spaces = "░" * (bar_length - filled)
        text = (
            f"📦 Downloading folder — `{done_count}/{total}` done\n"
            f"[{arrow}{spaces}] {done_count/total:.0%}\n"
            f"✅ Sent: {sent_count} | ❌ Failed: {failed_count}"
        )
        if status_msg:
            text += f"\n{status_msg}"
        async with edit_lock:
            try:
                await hm.edit(text)
            except Exception as e:
                _note_flood(e)

    async def process_file(idx, data):
        nonlocal done_count, sent_count, failed_count
        async with download_semaphore:
            fname_lower = data["file_name"].lower()
            file_ext = "." + fname_lower.rsplit(".", 1)[-1] if "." in fname_lower else ""
            if file_ext not in SUPPORTED_EXTENSIONS:
                done_count += 1
                failed_count += 1
                await update_progress(f"⏭ Skipping `{data['file_name']}` (unsupported)")
                return

            start_time = time.time()
            _fdest = os.path.join(DOWNLOAD_DIR, f"{idx:02d}_{os.path.basename(data['file_name'])}")
            _fjob = register_job(db, m.sender_id, f"folder:{data['file_name']}", msg=hm)
            _fjob["shorturl"] = url
            _fjob["files"].append(_fdest)

            async def progress_bar(current, total_bytes, state="Downloading"):
                if not cansend.can_send() or total_bytes == 0 or _edits_paused():
                    return
                elapsed = time.time() - start_time
                if elapsed < 1:
                    return
                speed = current / elapsed / (1024 * 1024)
                remaining = (total_bytes - current) / (current / elapsed) if current > 0 else 0
                bar_length = 20
                pct = min(current / total_bytes, 1.0)
                filled = int(pct * bar_length)
                bar = "█" * filled + "░" * (bar_length - filled)
                await update_progress(
                    f"⬇️ `{caption_name(data['file_name'])}`\n"
                    f"[{bar}] {pct:.0%} | {speed:.1f} MB/s | ETA {convert_seconds(remaining)}"
                )

            download = await download_file(
                data["direct_link"],
                _fdest,
                progress_bar,
            )
            if not download:
                download = await _retry_download_via_fallback(
                    url, data,
                    _fdest,
                    progress_bar,
                )
            if not download:
                done_count += 1
                failed_count += 1
                unregister_job(db, m.sender_id, _fjob["id"])
                _record_dl(m.sender_id, 0, url, False)
                await update_progress(f"❌ Download failed: `{data['file_name']}`")
                return

            wm_limit = 200_000_000
            file_size = os.path.getsize(download)
            skip_wm = any(fname_lower.endswith(ext) for ext in [
                    ".ts", ".mkv", ".webm", ".flv", ".avi",
                    ".m2ts", ".mts", ".vob", ".rm", ".rmvb",
                    ".asf", ".divx", ".3g2", ".3gpp2", ".mod", ".tod",
                    ".dav", ".hdv", ".svi", ".swf", ".amv", ".nsv",
                    ".roq", ".mng", ".ogm", ".trp", ".tp", ".pva",
                ])
            if fname_lower.endswith(".mp4") and 10240 < file_size < wm_limit and not skip_wm:
                try:
                    await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(None, add_watermark, download, _fjob),
                        timeout=120,
                    )
                except (asyncio.TimeoutError, Exception):
                    pass

            try:
                vinfo = await asyncio.wait_for(
                    asyncio.get_event_loop().run_in_executor(None, get_video_info, download),
                    timeout=30,
                )
            except (asyncio.TimeoutError, Exception):
                vinfo = {"duration": 0, "width": 0, "height": 0, "thumbnail": None}
            vduration = vinfo.get("duration", 0)
            _fthumb = vinfo.get("thumbnail")
            total_time = time.time() - start_time
            
            user_tag = get_custom_tag(m.sender_id)
            tag_str = f" ({user_tag})" if user_tag else ""
            user_first_name = m.sender.first_name
            user_username = m.sender.username

            caption = f"""
┏━━━━━━━━━━⍟
┃ 𝐍𝐓𝐌 𝐓𝐞𝐫𝐚 𝐁𝐨𝐱 𝐃𝐨𝐰𝐧𝐥𝐨𝐚𝐝𝐞𝐫 𝐁𝐨𝐭
┗━━━━━━━━━━━━━━━━━⍟
╔══════════⍟
╟➣𝙁𝙞𝙡𝙚 𝙉𝙖𝙢𝙚: `{caption_name(data['file_name'])}`
╟➣𝙎𝙞𝙯𝙚: **{escape_markdown(data['size'])}**
╟➣𝗧𝐞𝐫𝐚𝐁𝐨𝐱 𝗟𝗶𝗻𝗸 : [Original Link]({escape_markdown(url).replace(')', '%29')})
╟➣𝗗𝗶𝗿𝗲𝗰𝘁 𝗗𝗼𝘄𝗻𝗹𝗼𝗮𝗱 𝗟𝗶𝗻𝗸 : [Click here]({data['direct_link'].replace(')', '%29')})
╟➣𝗙𝗶𝗿𝘀𝘁 𝗡𝗮𝗺𝗲: {escape_markdown(user_first_name)}{tag_str}
╟➣𝗨𝘀𝗲𝗿𝗻𝗮𝗺𝗲: @{escape_markdown(user_username or '-')}
╟➣𝐓𝐨𝐭𝐚𝐥 𝐓𝐢𝐦𝐞 𝐓𝐚𝐤𝐞𝐧: {total_time:.1f} sec
╚═════════════════⍟
         @NTMpro
"""

            sent_id = None
            try:
                api_res = await send_document_via_api(
                    TG_API_BASE, BOT_TOKEN, PRIVATE_CHAT_ID, download, caption, data["file_name"], progress_bar,
                    duration=vinfo.get("duration", 0), width=vinfo.get("width", 0),
                    height=vinfo.get("height", 0), thumb=_fthumb,
                )
                if api_res.get("ok"):
                    sent_id = api_res["result"]["message_id"]
            except Exception as e:
                log.info(f"Folder Bot API upload failed: {e}")

            if sent_id is None:
                try:
                    file = await asyncio.wait_for(
                        bot.send_file(
                            PRIVATE_CHAT_ID, file=download, caption=caption,
                            video=True, supports_streaming=True, spoiler=True,
                            thumb=_fthumb if _fthumb and os.path.isfile(_fthumb) else None,
                            progress_callback=lambda c, t: progress_bar(c, t, "Uploading"),
                        ),
                        timeout=300,
                    )
                    sent_id = file.id
                except asyncio.TimeoutError:
                    log.info(f"Folder Telethon upload timed out after 300s")
                except Exception as e:
                    log.info(f"Folder Telethon upload failed: {e}")

            done_count += 1
            if sent_id:
                sent_count += 1
                _record_dl(m.sender_id, int(data.get("sizebytes", 0) or 0), url, True)
                try:
                    if callable(globals().get("_lib_index")):
                        globals()["_lib_index"](db, sent_id, data["file_name"],
                                                data.get("size", "?"),
                                                int(data.get("sizebytes", 0) or 0))
                except Exception:
                    pass
                try:
                    from utils.flood import patient_forward as _pff
                    _ffok = await _pff(bot,
                        from_peer=PRIVATE_CHAT_ID, id=[sent_id],
                        to_peer=m.chat.id, drop_author=True, background=True,
                    )
                except Exception:
                    _ffok = False
                if not _ffok:
                    log.info("Forward failed (incl. flood-wait retry)")
                    failed_count += 1
                    sent_count -= 1
                    unregister_job(db, m.sender_id, _fjob["id"])
                    _record_dl(m.sender_id, 0, url, False)
                    await update_progress(f"❌ Delivery failed: `{data['file_name']}`")
                    return
                unregister_job(db, m.sender_id, _fjob["id"])
                await update_progress(f"✅ Sent `{data['file_name']}`")
            else:
                failed_count += 1
                unregister_job(db, m.sender_id, _fjob["id"])
                _record_dl(m.sender_id, 0, url, False)
                await update_progress(f"❌ Upload failed: `{data['file_name']}`")

            try:
                os.unlink(download)
            except Exception:
                pass
            try:
                if _fthumb and os.path.isfile(_fthumb):
                    os.unlink(_fthumb)
            except Exception:
                pass

    tasks = [process_file(idx, data) for idx, data in enumerate(files, start=1)]
    await update_progress("Starting downloads...")
    try:
        await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as e:
        log.info(f"Folder batch failed: {e}")

    try:
        from utils.flood import patient_edit as _pef
        await _pef(hm,
            f"✅ Folder complete!\n"
            f"Sent: {sent_count}/{total} | Failed: {failed_count}",
            **({"buttons": _NO_BUTTONS} if _NO_BUTTONS is not None else {}))
    except Exception:
        pass


# ==================== BAN SYSTEM ====================
# NOTE: /ban + /unban now live in commands/admin_users.py (with /finduser etc).
# Old handlers removed to avoid double replies.

@bot.on(
    events.NewMessage(
        pattern="/banned_users",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def list_banned(m: UpdateNewMessage):
    banned = db.smembers(BANNED_USERS_KEY)
    if not banned:
        return await m.reply("No banned users.")
    lines = []
    for uid in banned:
        try:
            user = await bot.get_entity(int(uid))
            name = user.first_name
            username = user.username if user.username else "-"
        except Exception:
            name = "Unknown"
            username = "-"
        lines.append(f"• {name} (@{username}) — `{uid}`")
    await m.reply(f"**Banned Users ({len(lines)}):**\n\n" + "\n".join(lines), parse_mode="markdown")


# ==================== USAGE — BOT RESOURCE STATS ====================

@bot.on(
    events.NewMessage(
        pattern="/usage",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def bot_usage(m: UpdateNewMessage):
    import shutil
    import platform

    # Disk
    disk = shutil.disk_usage("/")
    disk_used_gb = round(disk.used / (1024**3), 2)
    disk_total_gb = round(disk.total / (1024**3), 2)
    disk_percent = round((disk.used / disk.total) * 100, 1)

    # RAM
    try:
        with open("/proc/meminfo") as f:
            mem = {}
            for line in f:
                parts = line.split()
                if parts[0] in ("MemTotal:", "MemAvailable:"):
                    mem[parts[0]] = int(parts[1]) // 1024  # MB
        ram_used = mem.get("MemTotal:", 0) - mem.get("MemAvailable:", 0)
        ram_total = mem.get("MemTotal:", 0)
        ram_percent = round((ram_used / ram_total) * 100, 1) if ram_total else 0
    except Exception:
        ram_used = ram_total = ram_percent = 0

    # Downloads folder
    dl_size = 0
    dl_count = 0
    if os.path.isdir(DOWNLOAD_DIR):
        for f in os.listdir(DOWNLOAD_DIR):
            fp = os.path.join(DOWNLOAD_DIR, f)
            if os.path.isfile(fp):
                dl_size += os.path.getsize(fp)
                dl_count += 1
    dl_size_mb = round(dl_size / (1024**2), 2)

    # Uptime
    try:
        with open("/proc/uptime") as f:
            uptime_sec = float(f.read().split()[0])
        hours = int(uptime_sec // 3600)
        mins = int((uptime_sec % 3600) // 60)
        uptime_str = f"{hours}h {mins}m"
    except Exception:
        uptime_str = "N/A"

    text = (
        f"**Bot Resource Usage**\n\n"
        f"**Disk:** {disk_used_gb}GB / {disk_total_gb}GB ({disk_percent}%)\n"
        f"**RAM:** {ram_used}MB / {ram_total}MB ({ram_percent}%)\n"
        f"**Downloads:** {dl_count} files ({dl_size_mb}MB)\n"
        f"**Platform:** {platform.system()} {platform.release()}\n"
        f"**Uptime:** {uptime_str}\n"
    )
    await m.reply(text, parse_mode="markdown")


# ==================== LOGS — RECENT ERRORS ====================

@bot.on(
    events.NewMessage(
        pattern=r"/logs(?:\s+(\d+))?",
        incoming=True,
        outgoing=False,
        func=lambda m: is_admin(m.sender_id),
    )
)
async def get_logs(m: UpdateNewMessage):
    count = int(m.pattern_match.group(1) or 20)
    count = min(count, 100)
    try:
        log_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.log")
        if os.path.isfile(log_path):
            with open(log_path, "r", errors="ignore") as f:
                lines = f.readlines()
            if not lines:
                return await m.reply("Log file is empty.")
            logs = "".join(lines[-count:])
        else:
            return await m.reply("No log file found. Install auto-restart once:\n`sudo bash deploy/install-service.sh`\nThen logs are written to `bot.log` automatically.")
    except Exception as e:
        return await m.reply(f"Error reading logs: `{e}`")

    if len(logs) > 3000:
        logs = logs[-3000:]
    await m.reply(f"```\n{logs}\n```", parse_mode="markdown")


# ==================== BACKUP — REDIS DATA ====================
# NOTE: /backup + /restore now live in commands/backup.py (full snapshot).
# The old partial handler was removed to avoid double replies.


# ==================== STATS — BOT STATISTICS ====================
# NOTE: /stats now lives in commands/analytics.py (superset: totals + top-5).
# The old handler was removed to avoid double replies.


# ==================== /setplan — UPDATE PLAN TEXT ====================

@bot.on(
    events.NewMessage(
        pattern=r"/setplan\s+(.*)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_plan(m: UpdateNewMessage):
    new_plan = m.pattern_match.group(1)
    db.set("custom_plan_text", new_plan)
    await m.reply(
        f"Plan text updated:\n\n{new_plan}\n\n"
        f"ℹ️ This replaces the decorative card. Clear it with /setplanreset."
    )


# ==================== AUDIO EXTRACTOR — /mp3 ====================
# NOTE: /mp3 now lives in commands/media.py (bitrate menu 128/192/256/320).
# The old fixed-192k handler was removed to avoid double replies.


# ==================== VIDEO COMPRESS — /compress ====================
# NOTE: /compress now lives in commands/media.py (resolution menu, no upscale).
# The old fixed low/mid/high handler was removed to avoid double replies.


# ==================== AUTO-ANNOUNCE / SCHEDULED BROADCAST ====================

@bot.on(
    events.NewMessage(
        pattern=r"/announce\s+(\d+)\s+(.*)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def scheduled_announce(m: UpdateNewMessage):
    minutes = int(m.pattern_match.group(1))
    text = m.pattern_match.group(2)

    if minutes > 1440:
        return await m.reply("Max 1440 minutes (24 hours).")

    await m.reply(f"Announcement scheduled in {minutes} minute(s).")

    async def delayed_broadcast():
        await asyncio.sleep(minutes * 60)
        try:
            all_users = await bot.get_participants(-1001336746488)
            sent, failed = 0, 0
            for user in all_users:
                try:
                    await bot.send_message(user.id, text)
                    sent += 1
                except Exception:
                    failed += 1
            await m.reply(f"**Announcement sent!**\nSent: {sent}\nFailed: {failed}")
        except Exception as e:
            await m.reply(f"Announcement failed: `{e}`")

    asyncio.create_task(delayed_broadcast())


# ==================== BATCH MULTI-LINK HANDLER ====================

# This is handled in the main get_message — see below


# ==================== /panic — EMERGENCY STOP ====================

@bot.on(
    events.NewMessage(
        pattern="/panic",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def panic_stop(m: UpdateNewMessage):
    db.set(MAINTENANCE_KEY, "1")
    log_audit("PANIC_STOP", m.sender_id, "Emergency stop activated")
    await m.reply(
        "🚨 **EMERGENCY STOP ACTIVATED**\n\n"
        "All download services are now **STOPPED**.\n"
        "Users will see: `Bot under maintenance`\n\n"
        "Use `/resume` to bring bot back online."
    )


# ==================== /resume — BRING BOT BACK ====================

@bot.on(
    events.NewMessage(
        pattern="/resume",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def resume_bot(m: UpdateNewMessage):
    db.delete(MAINTENANCE_KEY)
    log_audit("RESUME", m.sender_id, "Bot resumed from panic/maintenance")
    await m.reply("✅ **Bot is back online!** All services resumed.")


# ==================== /maintenance — TOGGLE MAINTENANCE ====================
# NOTE: /maintenance now lives in commands/maintenance.py (admin-wide + reason).
# The old OWNER-only handler was removed to avoid double replies.


# ==================== /auditlog — ADMIN ACTION LOG ====================

@bot.on(
    events.NewMessage(
        pattern=r"/auditlog(?:\s+(\d+))?",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def view_audit_log(m: UpdateNewMessage):
    count = int(m.pattern_match.group(1) or 15)
    count = min(count, 50)

    entries = db.lrange(AUDIT_LOG_KEY, 0, count - 1)
    if not entries:
        return await m.reply("No audit log entries found.")

    import json as _json
    lines = []
    for i, entry in enumerate(entries, 1):
        e = _json.loads(entry)
        lines.append(
            f"{i}. `{e['time']}` — **{e['action']}** by `{e['admin']}`"
            + (f"\n   {e['details']}" if e.get('details') else "")
        )

    text = f"**📝 Audit Log (last {len(lines)}):**\n\n" + "\n\n".join(lines)
    if len(text) > 4000:
        text = text[:4000] + "\n..."
    await m.reply(text, parse_mode="markdown")


# ==================== /maxfiles — SET MAX FILES LIMIT ====================

@bot.on(
    events.NewMessage(
        pattern=r"/maxfiles\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_max_files(m: UpdateNewMessage):
    value = int(m.pattern_match.group(1))
    if value < 1:
        return await m.reply("❌ Max files must be at least 1.")
    apply_max_files(value)
    log_audit("SET_MAX_FILES", m.sender_id, f"Set to {MAX_FILES_PER_REQUEST}")
    await m.reply(f"✅ Max files per request set to **{MAX_FILES_PER_REQUEST}**.")


# ==================== /setmaxsize — SET FREE FILE SIZE LIMIT ====================

@bot.on(
    events.NewMessage(
        pattern=r"/setmaxsize\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_max_size(m: UpdateNewMessage):
    value = int(m.pattern_match.group(1))
    if value < 1:
        return await m.reply("❌ Size must be at least 1 MB.")
    apply_free_max_file_size_mb(value)
    log_audit("SET_FREE_MAX_SIZE", m.sender_id, f"Set to {value}MB")
    await m.reply(f"✅ Free user file size limit set to **{value} MB** per file.")


# ==================== /setcooldown — SET COOLDOWN TIMER ====================

@bot.on(
    events.NewMessage(
        pattern=r"/setcooldown\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_cooldown_timer(m: UpdateNewMessage):
    global DOWNLOAD_COOLDOWN_SECONDS
    DOWNLOAD_COOLDOWN_SECONDS = int(m.pattern_match.group(1))
    import config
    config.DOWNLOAD_COOLDOWN_SECONDS = DOWNLOAD_COOLDOWN_SECONDS
    log_audit("SET_COOLDOWN", m.sender_id, f"Set to {DOWNLOAD_COOLDOWN_SECONDS}s")
    await m.reply(f"✅ Download cooldown set to **{DOWNLOAD_COOLDOWN_SECONDS} seconds**.")


# ==================== /setlimit — SET DOWNLOAD LIMITS ====================

@bot.on(
    events.NewMessage(
        pattern=r"/setlimit\s+(free|premium)\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_download_limit(m: UpdateNewMessage):
    import config
    limit_type = m.pattern_match.group(1)
    limit_val = int(m.pattern_match.group(2))
    if limit_type == "free":
        apply_free_download_limit(limit_val)
        log_audit("SET_FREE_LIMIT", m.sender_id, f"Set to {limit_val}")
        if limit_val == 0:
            await m.reply("✅ Free user download limit set to **unlimited**.")
        else:
            await m.reply(f"✅ Free user download limit set to **{limit_val}** downloads/hour.")
    elif limit_type == "premium":
        global PREMIUM_DOWNLOAD_LIMIT
        PREMIUM_DOWNLOAD_LIMIT = limit_val
        config.PREMIUM_DOWNLOAD_LIMIT = limit_val
        log_audit("SET_PREMIUM_LIMIT", m.sender_id, f"Set to {limit_val}")
        if limit_val == 0:
            await m.reply("✅ Premium user download limit set to **unlimited**.")
        else:
            await m.reply(f"✅ Premium user download limit set to **{limit_val}** downloads/hour.")


# ==================== /userlimit — SET CUSTOM USER LIMIT ====================

@bot.on(
    events.NewMessage(
        pattern=r"/userlimit\s+(\d+)\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def set_user_limit(m: UpdateNewMessage):
    user_id = int(m.pattern_match.group(1))
    limit_val = int(m.pattern_match.group(2))
    db.set(f"user_limit:{user_id}", limit_val)
    log_audit("SET_USER_LIMIT", m.sender_id, f"User {user_id} -> {limit_val}")
    if limit_val == 0:
        await m.reply(f"✅ User `{user_id}` download limit set to **unlimited**.")
    else:
        await m.reply(f"✅ User `{user_id}` download limit set to **{limit_val}** downloads/hour.")


# ==================== /showlimit — SHOW CURRENT LIMITS ====================

@bot.on(
    events.NewMessage(
        pattern=r"^/showlimit(?:\s+(\d+))?$",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def show_limit(m: UpdateNewMessage):
    """Show current limit settings. Owner only."""
    args = (m.pattern_match.group(1) or "").strip()
    
    if args:
        # Show specific user's custom limit
        target_id = int(args)
        custom = db.get(f"user_limit:{target_id}")
        is_prem = is_premium_user(target_id)
        text = (
            f"📊 **Limit Info for `{target_id}`**\n\n"
            f"Premium: **{'Yes' if is_prem else 'No'}**\n"
            f"Custom limit: **{custom or 'None (uses default)'}**\n"
            f"Effective limit: **{custom if custom else (0 if is_prem else FREE_DOWNLOAD_LIMIT)}** downloads/hour"
        )
        await m.reply(text, parse_mode="markdown")
        return
    
    # Show global settings
    text = (
        f"📊 **Current Limit Settings**\n\n"
        f"**Global Defaults:**\n"
        f"Free users: **{FREE_DOWNLOAD_LIMIT}** downloads/hour\n"
        f"Premium users: **{'Unlimited' if PREMIUM_DOWNLOAD_LIMIT == 0 else str(PREMIUM_DOWNLOAD_LIMIT)}**\n"
        f"Max files per link (free): **{MAX_FILES_PER_REQUEST}**\n"
        f"Max file size (free): **{FREE_MAX_FILE_SIZE_MB} MB**\n"
        f"Download cooldown: **{DOWNLOAD_COOLDOWN_SECONDS}s**\n\n"
        f"**Custom User Limits:**\n"
    )
    # List users with custom limits - run scan in executor to avoid blocking
    try:
        loop = asyncio.get_running_loop()
        def _scan():
            custom_users = []
            for key in db.scan_iter("user_limit:*"):
                uid = key.decode().split(":")[1]
                val = db.get(key)
                custom_users.append(f"`{uid}` → **{val}**/hour")
            return custom_users
        custom_users = await loop.run_in_executor(None, _scan)
        if custom_users:
            text += "\n".join(custom_users[:20])
            if len(custom_users) > 20:
                text += f"\n... and {len(custom_users) - 20} more"
        else:
            text += "None set"
    except Exception:
        text += "Unable to fetch (Redis scan error)"
    
    await m.reply(text, parse_mode="markdown")


# ==================== /addadmin — ADD NEW ADMIN ====================

@bot.on(
    events.NewMessage(
        pattern=r"/addadmin\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def add_new_admin(m: UpdateNewMessage):
    user_id = int(m.pattern_match.group(1))
    if user_id == OWNER_ID:
        return await m.reply("Cannot remove owner from admin.")
    if is_admin(user_id):
        return await m.reply(f"User `{user_id}` is already an admin.")
    add_admin(user_id)
    log_audit("ADD_ADMIN", m.sender_id, f"Added user {user_id}")
    try:
        user = await bot.get_entity(user_id)
        name = user.first_name
        username = user.username or "-"
        await m.reply(
            f"✅ **Admin Added!**\n\n"
            f"**Name:** {name}\n"
            f"**Username:** @{username}\n"
            f"**ID:** `{user_id}`"
        )
    except Exception:
        await m.reply(f"✅ Admin `{user_id}` added (user not found for name).")


# ==================== /removeadmin — REMOVE ADMIN ====================

@bot.on(
    events.NewMessage(
        pattern=r"/removeadmin\s+(\d+)",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def remove_existing_admin(m: UpdateNewMessage):
    user_id = int(m.pattern_match.group(1))
    if user_id == OWNER_ID:
        return await m.reply("Cannot remove owner from admin.")
    if user_id in ADMINS:
        return await m.reply(
            f"❌ Cannot remove `{user_id}` — they are a **config admin**.\n"
            f"Edit config.py to remove them."
        )
    if not db.sismember(DYNAMIC_ADMINS_KEY, str(user_id)):
        return await m.reply(f"User `{user_id}` is not an admin.")
    remove_admin(user_id)
    log_audit("REMOVE_ADMIN", m.sender_id, f"Removed user {user_id}")
    await m.reply(f"✅ Admin `{user_id}` removed.")


# ==================== /adminlist — LIST ALL ADMINS ====================

@bot.on(
    events.NewMessage(
        pattern="/adminlist",
        incoming=True,
        outgoing=False,
        from_users=[OWNER_ID],
    )
)
async def list_admins(m: UpdateNewMessage):
    lines = []
    # Config admins
    for uid in ADMINS:
        try:
            user = await bot.get_entity(uid)
            name = user.first_name
            username = user.username or "-"
            lines.append(f"• {name} (@{username}) — `{uid}` 🔒 Config")
        except Exception:
            lines.append(f"• Unknown — `{uid}` 🔒 Config")
    # Dynamic admins
    dynamic = db.smembers(DYNAMIC_ADMINS_KEY)
    for uid in dynamic:
        uid_int = int(uid)
        if uid_int in ADMINS:
            continue
        try:
            user = await bot.get_entity(uid_int)
            name = user.first_name
            username = user.username or "-"
            lines.append(f"• {name} (@{username}) — `{uid}` ⚡ Dynamic")
        except Exception:
            lines.append(f"• Unknown — `{uid}` ⚡ Dynamic")

    if not lines:
        return await m.reply("No admins found.")

    await m.reply(
        f"**👥 All Admins ({len(lines)}):**\n\n" + "\n".join(lines) +
        f"\n\n🔒 = Config admin | ⚡ = Bot-added admin",
        parse_mode="markdown",
    )


# ---- Modular command packs (multi-file layout; never break boot) ----
_loaded_packs = []

try:
    from commands.admin_users import register as _reg_admin_users
    _reg_admin_users(bot, {
        "db": db, "is_admin": is_admin, "is_premium_user": is_premium_user,
        "grant_premium": grant_premium, "revoke_premium": revoke_premium,
        "set_custom_tag": set_custom_tag,
        "clear_tag": lambda uid: db.hdel(CUSTOM_TAGS_KEY, str(uid)),
        "get_custom_tag": get_custom_tag, "OWNER_ID": OWNER_ID,
    })
    _loaded_packs.append("admin_users")
except Exception as e:
    log.warning(f"admin_users pack not loaded: {e}")

try:
    from commands.plans import register as _reg_plans
    _reg_plans(bot, {
        "db": db,
        "is_admin": is_admin,
        "get_lang": get_lang,
        "get_free_limit": lambda: FREE_DOWNLOAD_LIMIT,
        "set_free_limit": apply_free_download_limit,
        "get_premium_limit": lambda: PREMIUM_DOWNLOAD_LIMIT,
        "get_max_files": lambda: MAX_FILES_PER_REQUEST,
        "set_max_files": apply_max_files,
        "get_max_size": lambda: FREE_MAX_FILE_SIZE_MB,
        "set_max_size": apply_free_max_file_size_mb,
        "get_cooldown": lambda: DOWNLOAD_COOLDOWN_SECONDS,
        "is_premium_user": is_premium_user,
        "grant_premium": grant_premium,
        "revoke_premium": revoke_premium,
        "get_premium_remaining": get_premium_remaining,
        "get_all_premium_users": get_all_premium_users,
        "log_audit": log_audit,
        "owner_id": OWNER_ID,
    })
    _loaded_packs.append("plans")
except Exception as e:
    log.warning(f"plans pack not loaded: {e}")

try:
    from commands.analytics import register as _reg_analytics, track_download as _track_dl
    from utils.loadbalancer import get_balancer as _get_lb
    _reg_analytics(bot, {
        "db": db, "is_admin": is_admin, "get_formatted_size": get_formatted_size,
        "api_templates": {"primary": TERABOX_API_TEMPLATE, "fallback": TERABOX_FALLBACK_API_TEMPLATE},
        "log_path": LOG_FILE,
        "get_balancer": _get_lb,
    })
    _loaded_packs.append("analytics")
except Exception as e:
    log.warning(f"analytics pack not loaded: {e}")
    _track_dl = None

def _apply_api_templates(primary=None, fallback=None):
    import terabox as _tb
    from utils.loadbalancer import build_balancer
    if primary:
        _tb.TERABOX_API_TEMPLATE = primary
        try:
            db.set("api_template:primary", primary)
        except Exception:
            pass
    if fallback:
        _tb.TERABOX_FALLBACK_API_TEMPLATE = fallback
        try:
            db.set("api_template:fallback", fallback)
        except Exception:
            pass
    # Rebuild load balancer with updated templates
    try:
        _tb._balancer = build_balancer(API_ENDPOINTS)
    except (NameError, Exception):
        # API_ENDPOINTS not in config — rebuild from legacy templates
        def _parse_legacy(tpl):
            if "?" not in tpl:
                return tpl, ""
            base = tpl.split("?")[0]
            token = ""
            if "authkey=" in tpl:
                token = tpl.split("authkey=")[1].split("&")[0]
            return base, token
        _p1, _t1 = _parse_legacy(_tb.TERABOX_API_TEMPLATE)
        _p2, _t2 = _parse_legacy(_tb.TERABOX_FALLBACK_API_TEMPLATE)
        eps = [
            {"name": "primary", "url": _p1, "token": _t1},
            {"name": "secondary", "url": _p2, "token": _t2},
        ]
        _tb._balancer = build_balancer(eps)
    return {"primary": _tb.TERABOX_API_TEMPLATE, "fallback": _tb.TERABOX_FALLBACK_API_TEMPLATE}


def _apply_saved_api_templates():
    """Boot: re-apply API templates persisted via /setapi."""
    try:
        import terabox as _tb
        import json as _json

        # Try loading persisted endpoints list first
        try:
            saved_eps = db.get("api_endpoints")
        except Exception:
            saved_eps = None

        if saved_eps:
            try:
                eps = _json.loads(saved_eps)
                if isinstance(eps, list) and eps:
                    from utils.loadbalancer import build_balancer, APIEndpoint
                    _tb._balancer = build_balancer(eps)
                    log.info(f"Loaded {len(eps)} API endpoints from Redis")
                    return
            except Exception:
                pass

        # Fallback: load legacy primary/fallback templates
        for slot, attr in (("primary", "TERABOX_API_TEMPLATE"),
                           ("fallback", "TERABOX_FALLBACK_API_TEMPLATE")):
            try:
                saved = db.get(f"api_template:{slot}")
            except Exception:
                saved = None
            if saved and "{url}" in str(saved):
                setattr(_tb, attr, str(saved))
        # Rebuild balancer with updated templates
        try:
            from utils.loadbalancer import build_balancer
            def _parse_legacy(tpl):
                if "?" not in tpl:
                    return tpl, ""
                base = tpl.split("?")[0]
                token = ""
                if "authkey=" in tpl:
                    token = tpl.split("authkey=")[1].split("&")[0]
                return base, token
            _p1, _t1 = _parse_legacy(_tb.TERABOX_API_TEMPLATE)
            _p2, _t2 = _parse_legacy(_tb.TERABOX_FALLBACK_API_TEMPLATE)
            _tb._balancer = build_balancer([
                {"name": "primary", "url": _p1, "token": _t1},
                {"name": "secondary", "url": _p2, "token": _t2},
            ])
        except Exception:
            pass
    except Exception as e:
        try:
            log.warning(f"saved API templates not applied: {e}")
        except Exception:
            pass


_apply_saved_api_templates()

try:
    from commands.maintenance import register as _reg_maint
    _reg_maint(bot, {
        "db": db, "is_admin": is_admin, "log_audit": log_audit,
        "maintenance_key": MAINTENANCE_KEY, "log_file": LOG_FILE,
        "apply_api_templates": _apply_api_templates,
    })
    _loaded_packs.append("maintenance")
except Exception as e:
    log.warning(f"maintenance pack not loaded: {e}")

async def _redeem_for(_uid, _code):
    from commands.redeem_core import redeem_code as _core
    return await _core(
        db=db, gc_key=GC_REDIS_KEY, gc_tags_key=GC_TAGS_KEY, gc_used_key=GC_USED_KEY,
        code=_code, user_id=_uid,
        grant_premium_fn=grant_premium, set_tag_fn=set_custom_tag,
        is_premium_fn=is_premium_user,
    )

async def _notify_redeem(_uid, _info):
    try:
        user = await bot.get_entity(int(_uid))
        name = user.first_name
        username = user.username if user.username else "-"
    except Exception:
        name, username = "-", "-"
    tag_msg = f"\nTag: {_info.get('tag')}" if _info.get("tag") else ""
    for admin_id in get_all_admins():
        try:
            await bot.send_message(
                admin_id,
                f"Gift Card Redeemed!\nUser: {name} (@{username})\nID: `{_uid}`\nCode: `{_info.get('code')}`\nDuration: {_info.get('days')}d{tag_msg}"
            )
        except Exception:
            pass

try:
    from commands.ux import register as _reg_ux
    _reg_ux(bot, {
        "db": db, "is_admin": is_admin, "OWNER_ID": OWNER_ID,
        "get_files": get_files, "download_single": handle_message,
        "get_all_users": lambda: db.smembers("all_known_users"),
        "redeem_code_fn": _redeem_for, "notify_redeem": _notify_redeem,
    })
    _loaded_packs.append("ux")
except Exception as e:
    log.warning(f"ux pack not loaded: {e}")

try:
    from commands.broadcast import register as _reg_broadcast
    _reg_broadcast(bot, {
        "db": db,
        "OWNER_ID": OWNER_ID,
        "get_all_users": lambda: db.smembers("all_known_users"),
    })
    _loaded_packs.append("broadcast")
except Exception as e:
    log.warning(f"broadcast pack not loaded: {e}")

# ---- Runtime config overrides (persisted in Redis, applied on boot) ----
# Specs live in commands/config_editor.py (single source of truth).
try:
    from commands.config_editor import SPECS as _CFG_SPECS
    from commands.config_editor import validate_config_value as _cfg_validate

    def _get_runtime():
        rt = {}
        try:
            import tools as _tools
            rt["WATERMARK_TEXT"] = _tools.get_watermark_text()
        except Exception:
            pass
        for _k in _CFG_SPECS:
            if _k == "WATERMARK_TEXT":
                continue
            rt[_k] = globals().get(_k)
        return rt

    def _apply_special(_key, _v):
        if _key == "PARALLEL_DOWNLOADS":
            global download_semaphore
            download_semaphore = asyncio.Semaphore(_v)
        elif _key == "DOWNLOAD_DIR":
            os.makedirs(_v, exist_ok=True)
        elif _key == "WATERMARK_TEXT":
            import tools as _tools
            _tools.set_watermark_text(_v)

    def _set_runtime(key, value):
        ok, v, err = _cfg_validate(key, value() if callable(value) else value)
        if not ok:
            return False, err
        key = str(key).strip().upper()
        try:
            _apply_special(key, v)
        except Exception as e:
            return False, f"Apply failed: `{e}`"
        if key != "WATERMARK_TEXT":
            globals()[key] = v
        return True, "ok"

    def _reset_runtime(key):
        key = str(key).strip().upper()
        if key not in _CFG_SPECS:
            return False, "Unknown key."
        default = _CONFIG_DEFAULTS.get(key)
        if default is None:
            return False, "No default recorded."
        try:
            _apply_special(key, default if not isinstance(default, list) else list(default))
        except Exception as e:
            return False, f"Apply failed: `{e}`"
        if key != "WATERMARK_TEXT":
            globals()[key] = default if not isinstance(default, list) else list(default)
        return True, str(default if not isinstance(default, list) else ", ".join(default))

    _CONFIG_DEFAULTS = {}
    try:
        import tools as _tools_def
        _CONFIG_DEFAULTS["WATERMARK_TEXT"] = _tools_def.get_watermark_text()
    except Exception:
        pass
    for _k in _CFG_SPECS:
        if _k == "WATERMARK_TEXT":
            continue
        _v0 = globals().get(_k)
        _CONFIG_DEFAULTS[_k] = list(_v0) if isinstance(_v0, list) else _v0

    try:
        _saved_cfg = db.hgetall("config_overrides") or {}
        for _k, _v in _saved_cfg.items():
            try:
                _set_runtime(_k, _v)
            except Exception:
                pass
    except Exception as e:
        log.warning(f"config overrides not applied: {e}")

    try:
        from commands.config_editor import register as _reg_cfg
        _reg_cfg(bot, {"db": db, "is_admin": is_admin, "log_audit": log_audit,
                       "get_runtime": _get_runtime, "set_runtime": _set_runtime,
                       "reset_runtime": _reset_runtime})
        _loaded_packs.append("config_editor")
    except Exception as e:
        log.warning(f"config editor pack not loaded: {e}")
except Exception as e:
    log.warning(f"advanced config editor unavailable: {e}")

try:
    from commands.maintenance import start_auto_rotate as _ar
    _ar_task = _ar(bot.loop, LOG_FILE)
except Exception as e:
    log.warning(f"auto-rotate not started: {e}")

try:
    from commands.backup import register as _reg_backup
    _reg_backup(bot, {"db": db, "OWNER_ID": OWNER_ID, "download_dir": DOWNLOAD_DIR})
    _loaded_packs.append("backup")
except Exception as e:
    log.warning(f"backup pack not loaded: {e}")

try:
    from commands.library import register as _reg_library
    _reg_library(bot, {"db": db, "is_admin": is_admin, "OWNER_ID": OWNER_ID,
                       "storage_chat": lambda: globals().get("PRIVATE_CHAT_ID")})
    _loaded_packs.append("library")
except Exception as e:
    log.warning(f"library pack not loaded: {e}")

try:
    from commands.cancel import register as _reg_cancel
    _reg_cancel(bot, {"db": db})
    _loaded_packs.append("cancel")
except Exception as e:
    log.warning(f"cancel pack not loaded: {e}")

try:
    from commands.library import index_file as _lib_index
except Exception:
    _lib_index = None
try:
    from commands.cacheux import register as _reg_cacheux
    _reg_cacheux(bot, {"db": db, "get_custom_tag": get_custom_tag,
                       "escape_markdown": escape_markdown,
                       "storage_chat": lambda: globals().get("PRIVATE_CHAT_ID")})
    _loaded_packs.append("cacheux")
except Exception as e:
    log.warning(f"cacheux pack not loaded: {e}")

try:
    from commands.media import register as _reg_media
    _reg_media(bot, {"db": db, "is_admin": is_admin,
                     "is_maintenance": is_maintenance,
                     "download_dir": DOWNLOAD_DIR})
    _loaded_packs.append("media")
except Exception as e:
    log.warning(f"media pack not loaded: {e}")

try:
    from commands.mystats import register as _reg_mystats
    _reg_mystats(bot, {"db": db, "is_premium_user": is_premium_user})
    _loaded_packs.append("mystats")
except Exception as e:
    log.warning(f"mystats pack not loaded: {e}")

try:
    from commands.referral import register as _reg_referral, reminder_loop as _rem_loop
    _reg_referral(bot, {"db": db, "is_admin": is_admin, "grant_premium": grant_premium})
    _loaded_packs.append("referral")
    _reminder_task = bot.loop.create_task(_rem_loop(bot, db, 1))
except Exception as e:
    log.warning(f"referral pack not loaded: {e}")

# Stale in-flight claims never survive a restart (no workers left) — clear once.
for _stale_pat in ("dl:inflight:*", "dl:wait:*"):
    try:
        for _k in db.scan_iter(_stale_pat, count=200):
            try:
                db.delete(_k)
            except Exception:
                pass
    except Exception:
        pass

# Start the cleanup task before running the bot
cleanup_task = bot.loop.create_task(auto_cleanup_downloads())


async def _boot_notify():
    """Pro build card on restart/update (chat id stored before execl)."""
    try:
        await asyncio.sleep(8)
        raw = db.get("boot_notify")
        if not raw:
            return
        try:
            db.delete("boot_notify")
        except Exception:
            pass
        try:
            boots = int(db.incr("stats:boot_count") or 1)
        except Exception:
            boots = 1
        try:
            sha = subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=5,
                cwd=os.path.dirname(os.path.abspath(__file__)),
            ).stdout.strip() or "?"
        except Exception:
            sha = "?"
        try:
            maint = "ON" if is_maintenance() else "OFF"
        except Exception:
            maint = "?"
        packs = len(_loaded_packs) if "_loaded_packs" in globals() else 0
        started = time.strftime("%d %b %Y, %I:%M %p")

        try:
            import sys as _sys
            py_ver = f"{_sys.version_info.major}.{_sys.version_info.minor}.{_sys.version_info.micro}"
        except Exception:
            py_ver = "?"
        try:
            import telethon as _t
            tl_ver = _t.__version__
        except Exception:
            tl_ver = "?"
        try:
            import shutil
            disk = shutil.disk_usage("/")
            disk_free = disk.free // (1024 ** 3)
            disk_total = disk.total // (1024 ** 3)
            disk_str = f"{disk_free}GB/{disk_total}GB free"
        except Exception:
            disk_str = "?"
        try:
            redis_ping = db.ping()
            redis_str = "🟢 Connected" if redis_ping else "🔴 Offline"
        except Exception:
            redis_str = "🔴 Offline"

        text = (
            "┏━━━━━━━━━━━━━━━━━⍟\n"
            "┃  ⚡ **𝐒𝐘𝐒𝐓𝐄𝐌 𝐎𝐍𝐋𝐈𝐍𝐄**\n"
            "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
            f"🆔 **Build:** `{sha}` (#{boots})\n"
            f"🕒 **Started:** `{started}`\n"
            f"🐍 **Python:** `{py_ver}` | **Telethon:** `{tl_ver}`\n\n"
            f"📦 **Packs:** `{packs} loaded`\n"
            f"🛠 **Maintenance:** `{maint}`\n\n"
            f"🗄️ **Redis:** {redis_str}\n"
            f"💿 **Disk:** `{disk_str}`\n\n"
            "┏━━━━━━━━━━━━━━━━━⍟\n"
            "┃  🛡️ All systems operational\n"
            "┗━━━━━━━━━━━━━━━━━━━━━⍟"
        )
        await bot.send_message(
            int(raw), text, parse_mode="markdown",
            buttons=[
                [Button.inline("⚙️ Admin Panel", data="menu_admin"),
                 Button.inline("📊 Stats", data="menu_mystats")],
                [Button.inline("📋 My Info", data="menu_info")],
            ],
        )
    except Exception as e:
        log.info(f"boot notify failed: {e}")


boot_task = bot.loop.create_task(_boot_notify())

BANNER = """
┏━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━⍟
┃
┃   ███╗   ██╗████████╗███╗   ███╗
┃   ████╗  ██║╚══██╔══╝████╗ ████║
┃   ██╔██╗ ██║   ██║   ██╔████╔██║
┃   ██║╚██╗██║   ██║   ██║╚██╔╝██║
┃   ██║ ╚████║   ██║   ██║ ╚═╝ ██║
┃   ╚═╝  ╚═══╝   ╚═╝   ╚═╝     ╚═╝
┃
┃          ████████╗███████╗██████╗  █████╗
┃          ╚══██╔══╝██╔════╝██╔══██╗██╔══██╗
┃             ██║   █████╗  ██████╔╝███████║
┃             ██║   ██╔══╝  ██╔══██╗██╔══██║
┃             ██║   ███████╗██║  ██║██║  ██║
┃             ╚═╝   ╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝
┃
┃              T E R A B O X   D O W N L O A D E R
┃                           B O T
┃
┃                    ⚡ SYSTEM ONLINE ⚡
┃
┗━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━⍟
"""

log.info("Bot starting...")
print(BANNER)
bot.start(bot_token=BOT_TOKEN)
log.info("Bot is running!")
bot.run_until_disconnected()
cleanup_task.cancel()

"""Premium plans, purchase flow and free/premium user management.

Pure logic + register pattern. No imports from main.py (avoids circular imports).
All Redis / bot helpers are injected via ``ctx``.
"""

import json as _json

from telethon import Button, events

PLAN_KEY = "plan_config"          # HASH: days -> JSON plan record
PLAN_TEXT_KEY = "custom_plan_text"  # STRING: admin full-card override
LANG_PREFIX = "user_lang"          # STRING: user_lang_<id>
STATS_KEY = "bot_stats"
ALL_USERS_KEY = "all_known_users"

CONTACT_USER = "abdul97233"
CONTACT_URL = "https://t.me/abdul97233"

DEFAULT_PLANS = [
    {
        "days": 10, "price": 40,
        "label_en": "10 Days", "label_hi": "10 दिन", "label_ne": "10 दिन",
        "badge_en": "Starter", "badge_hi": "स्टार्टर", "badge_ne": "स्टार्टर",
    },
    {
        "days": 15, "price": 60,
        "label_en": "15 Days", "label_hi": "15 दिन", "label_ne": "15 दिन",
        "badge_en": "Most Popular", "badge_hi": "सबसे लोकप्रिय", "badge_ne": "सबैभन्दा लोकप्रिय",
    },
    {
        "days": 30, "price": 99,
        "label_en": "1 Month", "label_hi": "1 महीना", "label_ne": "1 महिना",
        "badge_en": "Best Value", "badge_hi": "बेस्ट वैल्यू", "badge_ne": "उत्कृष्ट मूल्य",
    },
]


# ==================== PURE HELPERS ====================

def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _default_label(days, lang="en"):
    if lang == "hi":
        if days >= 30 and days % 30 == 0:
            months = days // 30
            return "1 महीना" if months == 1 else f"{months} महीने"
        return f"{days} दिन"
    if lang == "ne":
        if days >= 30 and days % 30 == 0:
            months = days // 30
            return "1 महिना" if months == 1 else f"{months} महिना"
        return f"{days} दिन"
    if days >= 30 and days % 30 == 0:
        months = days // 30
        return "1 Month" if months == 1 else f"{months} Months"
    return f"{days} Days"


def load_plans(db):
    """Load plan records from Redis, falling back to the built-in defaults."""
    try:
        raw = db.hgetall(PLAN_KEY) or {}
    except Exception:
        raw = {}

    plans = []
    for days_key, value in raw.items():
        try:
            rec = _json.loads(value)
            days = _safe_int(rec.get("days", days_key))
            price = _safe_int(rec.get("price"), -1)
            if days <= 0 or price < 0:
                continue
            plans.append({
                "days": days,
                "price": price,
                "label_en": str(rec.get("label_en") or _default_label(days, "en")),
                "label_hi": str(rec.get("label_hi") or _default_label(days, "hi")),
                "label_ne": str(rec.get("label_ne") or _default_label(days, "ne")),
                "badge_en": str(rec.get("badge_en") or ""),
                "badge_hi": str(rec.get("badge_hi") or ""),
                "badge_ne": str(rec.get("badge_ne") or ""),
            })
        except Exception:
            continue

    if not plans:
        plans = [dict(p) for p in DEFAULT_PLANS]

    plans.sort(key=lambda p: p["days"])
    return plans


def save_plans(db, plans):
    """Persist the full plan list (small hash, no pipeline needed)."""
    try:
        db.delete(PLAN_KEY)
        for plan in plans:
            db.hset(PLAN_KEY, str(int(plan["days"])),
                    _json.dumps(plan, ensure_ascii=False))
        return True
    except Exception:
        return False


def _plan_emoji(days):
    if days <= 10:
        return "⚡"
    if days <= 15:
        return "🔥"
    if days <= 31:
        return "💎"
    return "👑"


def _short(text, limit=56):
    """Keep inline-button labels inside Telegram's limit."""
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _label(plan, lang="en"):
    return str(plan.get(f"label_{lang}") or plan.get("label_en")
               or _default_label(plan["days"], lang))


def _badge(plan, lang="en"):
    return str(plan.get(f"badge_{lang}") or plan.get("badge_en") or "")


def _plan_lines(plans, lang="en"):
    rows = []
    for plan in plans:
        label = _label(plan, lang)
        badge = _badge(plan, lang)
        line = f"│ {_plan_emoji(plan['days'])} **{label}** — **₹{plan['price']}**"
        if badge:
            line += f"\n│    ✦ {badge}"
        rows.append(line)
    return "\n│\n".join(rows)


def _free_limit_text(free_limit, lang="en"):
    if free_limit <= 0:
        return {"en": "Unlimited", "hi": "असीमित", "ne": "असीमित"}.get(lang, "Unlimited")
    return str(free_limit)


def _file_limit_line(max_files, lang="en"):
    """'One file at a time' / 'Up to N files at a time'."""
    try:
        n = int(max_files)
    except (TypeError, ValueError):
        n = 1
    if n <= 1:
        return {
            "en": "One file at a time",
            "hi": "एक बार में एक फाइल",
            "ne": "एक पटकमा एक फाइल",
        }.get(lang, "One file at a time")
    return {
        "en": f"Up to {n} files at a time",
        "hi": f"एक बार में {n} फाइल तक",
        "ne": f"एक पटकमा {n} फाइलसम्म",
    }.get(lang, f"Up to {n} files at a time")


def _status_line(lang, premium, remaining, free_limit, used):
    if premium:
        if remaining > 9000000:
            status = {
                "en": "⭐ Premium — ♾️ Permanent",
                "hi": "⭐ प्रीमियम — ♾️ स्थायी",
                "ne": "⭐ प्रिमियम — ♾️ स्थायी",
            }.get(lang, "⭐ Premium — ♾️ Permanent")
        else:
            days, hours = remaining // 86400, (remaining % 86400) // 3600
            status = {
                "en": f"⭐ Premium — {days}d {hours}h remaining",
                "hi": f"⭐ प्रीमियम — {days} दिन {hours} घंटे शेष",
                "ne": f"⭐ प्रिमियम — {days} दिन {hours} घण्टा बाँकी",
            }.get(lang, f"⭐ Premium — {days}d {hours}h remaining")
    else:
        limit_txt = _free_limit_text(free_limit, lang)
        if free_limit <= 0:
            status = {
                "en": f"🆓 Free — {used} downloads this hour (unlimited)",
                "hi": f"🆓 फ्री — इस घंटे {used} डाउनलोड (असीमित)",
                "ne": f"🆓 निःशुल्क — यो घण्टा {used} डाउनलोड (असीमित)",
            }.get(lang, f"🆓 Free — {used} downloads this hour (unlimited)")
        else:
            status = {
                "en": f"🆓 Free — {used}/{limit_txt} downloads used this hour",
                "hi": f"🆓 फ्री — इस घंटे {used}/{limit_txt} डाउनलोड उपयोग",
                "ne": f"🆓 निःशुल्क — यो घण्टा {used}/{limit_txt} डाउनलोड प्रयोग",
            }.get(lang, f"🆓 Free — {used}/{limit_txt} downloads used this hour")

    label = {
        "en": "📊 **Your status:**",
        "hi": "📊 **आपकी स्थिति:**",
        "ne": "📊 **तपाईंको स्थिति:**",
    }.get(lang, "📊 **Your status:**")
    return f"{label} {status}"


def build_plan_card(*, lang="en", plans=None, free_limit=3, used=0,
                    premium=False, remaining=0, custom_text=None,
                    max_size_mb=200, max_files=1):
    """Decorative plan card in English / Hindi / Nepali."""
    if custom_text:
        return str(custom_text).strip()

    lang = lang if lang in ("en", "hi", "ne") else "en"
    plans = plans or DEFAULT_PLANS
    lines = _plan_lines(plans, lang)
    status = _status_line(lang, premium, remaining, free_limit, used)
    free_txt = _free_limit_text(free_limit, lang)
    file_txt = _file_limit_line(max_files, lang)
    size_mb = int(max_size_mb)

    if lang == "hi":
        return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  👑 𝐍𝐓𝐌 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

✨ **बॉट की पूरी शक्ति अनलॉक करें**

🆓 **फ्री प्लान**
• {free_txt} डाउनलोड / घंटा
• {file_txt}
• {size_mb} MB अधिकतम साइज़

👑 **प्रीमियम प्लान**
{lines}

**प्रीमियम फायदे:**
✅ असीमित डाउनलोड
✅ मल्टी-फाइल और फोल्डर सपोर्ट
✅ {size_mb} MB की सीमा नहीं
✅ तेज़ प्राथमिकता डाउनलोड
✅ कस्टम थंबनेल और टैग

💳 **भुगतान भारत और नेपाल से स्वीकार**
🇮🇳 UPI • Google Pay • PhonePe • Paytm
🇳🇵 eSewa • Khalti • IME Pay

🛒 **खरीदने के लिए @abdul97233 से संपर्क करें**
अपना प्लान चुनें और भुगतान स्क्रीनशॉट भेजें।

{status}"""

    if lang == "ne":
        return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  👑 𝐍𝐓𝐌 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

✨ **बोटको पूरा शक्ति अनलक गर्नुहोस्**

🆓 **निःशुल्क प्लान**
• {free_txt} डाउनलोड / घण्टा
• {file_txt}
• {size_mb} MB अधिकतम साइज

👑 **प्रिमियम प्लान**
{lines}

**प्रिमियम फाइदाहरू:**
✅ असीमित डाउनलोड
✅ मल्टि-फाइल र फोल्डर समर्थन
✅ {size_mb} MB सीमा छैन
✅ प्राथमिकता गति
✅ कस्टम थम्बनेल र ट्याग

💳 **भुक्तानी भारत र नेपालबाट स्वीकार**
🇮🇳 UPI • Google Pay • PhonePe • Paytm
🇳🇵 eSewa • Khalti • IME Pay

🛒 **खरिद गर्न @abdul97233 सम्पर्क गर्नुहोस्**
आफ्नो प्लान छान्नुहोस् र भुक्तानी स्क्रिनसट पठाउनुहोस्।

{status}"""

    return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  👑 𝐍𝐓𝐌 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

✨ **Unlock the full power of the bot**

🆓 **FREE PLAN**
• {free_txt} downloads / hour
• {file_txt}
• {size_mb} MB max size

👑 **PREMIUM PLANS**
{lines}

**Premium benefits:**
✅ Unlimited downloads
✅ Multi-file & folder support
✅ No {size_mb} MB size limit
✅ Priority download speed
✅ Custom thumbnail & tag

💳 **Payments accepted from India & Nepal**
🇮🇳 UPI • Google Pay • PhonePe • Paytm
🇳🇵 eSewa • Khalti • IME Pay

🛒 **To purchase, contact @abdul97233**
Send your chosen plan + payment screenshot.

{status}"""


def build_purchase_card(*, plan, lang="en"):
    """Detailed purchase card for one plan."""
    lang = lang if lang in ("en", "hi", "ne") else "en"
    label = _label(plan, lang)
    price = plan["price"]
    days = plan["days"]

    if lang == "hi":
        return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  🛒 𝐏𝐔𝐑𝐂𝐇𝐀𝐒𝐄 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

📦 **प्लान:** {label}
💰 **कीमत:** ₹{price}
⏳ **अवधि:** {days} दिन

**आपको क्या मिलेगा:**
✅ असीमित डाउनलोड
✅ मल्टी-फाइल और फोल्डर सपोर्ट
✅ कोई फाइल साइज सीमा नहीं
✅ तेज़ प्राथमिकता डाउनलोड
✅ कस्टम थंबनेल और टैग

💳 **भुगतान के तरीके**
🇮🇳 **भारत:** UPI • Google Pay • PhonePe • Paytm
🇳🇵 **नेपाल:** eSewa • Khalti • IME Pay

📸 **कैसे खरीदें:**
1. ऊपर दिए गए किसी भी तरीके से **₹{price}** भुगतान करें
2. भुगतान स्क्रीनशॉट @abdul97233 को भेजें
3. पुष्टि के बाद प्रीमियम चालू हो जाएगा

💬 **संपर्क:** @abdul97233"""

    if lang == "ne":
        return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  🛒 𝐏𝐔𝐑𝐂𝐇𝐀𝐒𝐄 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

📦 **प्लान:** {label}
💰 **मूल्य:** ₹{price}
⏳ **अवधि:** {days} दिन

**तपाईंले पाउनुहुनेछ:**
✅ असीमित डाउनलोड
✅ मल्टि-फाइल र फोल्डर समर्थन
✅ फाइल साइज सीमा छैन
✅ प्राथमिकता गति
✅ कस्टम थम्बनेल र ट्याग

💳 **भुक्तानी विधिहरू**
🇮🇳 **भारत:** UPI • Google Pay • PhonePe • Paytm
🇳🇵 **नेपाल:** eSewa • Khalti • IME Pay

📸 **कसरी खरिद गर्ने:**
1. माथिको कुनै विधिबाट **₹{price}** भुक्तानी गर्नुहोस्
2. भुक्तानी स्क्रिनसट @abdul97233 लाई पठाउनुहोस्
3. पुष्टि भएपछि प्रिमियम सक्रिय हुनेछ

💬 **सम्पर्क:** @abdul97233"""

    return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  🛒 𝐏𝐔𝐑𝐂𝐇𝐀𝐒𝐄 𝐏𝐑𝐄𝐌𝐈𝐔𝐌
┗━━━━━━━━━━━━━━━━━━━━━⍟

📦 **Plan:** {label}
💰 **Price:** ₹{price}
⏳ **Duration:** {days} days

**What you get:**
✅ Unlimited downloads
✅ Multi-file & folder support
✅ No file size limit
✅ Priority download speed
✅ Custom thumbnail & tag

💳 **Payment methods**
🇮🇳 **India:** UPI • Google Pay • PhonePe • Paytm
🇳🇵 **Nepal:** eSewa • Khalti • IME Pay

📸 **How to buy:**
1. Pay **₹{price}** using any method above
2. Send the payment screenshot to @abdul97233
3. Premium activates after confirmation

💬 **Contact:** @abdul97233"""


def plan_buttons(plans, lang="en"):
    """Plan selection + purchase + language buttons."""
    rows = []
    for plan in plans:
        label = _label(plan, lang)
        rows.append([
            Button.inline(
                _short(f"{_plan_emoji(plan['days'])} {label} — ₹{plan['price']}"),
                data=f"plan_buy_{plan['days']}",
            )
        ])
    rows.append([Button.url("🛒 Buy — Contact @abdul97233", CONTACT_URL)])
    rows.append([
        Button.inline("🇬🇧 EN", data="plan_lang_en"),
        Button.inline("🇮🇳 हिन्दी", data="plan_lang_hi"),
        Button.inline("🇳🇵 नेपाली", data="plan_lang_ne"),
    ])
    rows.append([Button.inline("🏠 Main Menu", data="menu_main")])
    return rows


def admin_panel_text(*, total_users, premium_users, plans, free_limit,
                     max_size_mb=200, max_files=1):
    free_users = max(int(total_users) - int(premium_users), 0)
    limit_txt = "Unlimited" if int(free_limit) <= 0 else f"{int(free_limit)}/hour"
    files_txt = "1 file" if int(max_files) <= 1 else f"{int(max_files)} files"
    return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  👑 𝐏𝐫𝐞𝐦𝐢𝐮𝐦 𝐌𝐚𝐧𝐚𝐠𝐞𝐫
┗━━━━━━━━━━━━━━━━━━━━━⍟

🆓 **Free tier:** {limit_txt} • {int(max_size_mb)} MB • {files_txt}
👥 **Users:** {total_users} total • {premium_users} premium • {free_users} free
💳 **Plans:** {len(plans)} active

Manage everything with the buttons below 👇"""


def free_limit_text(*, free_limit, premium_limit, max_files, max_size_mb, cooldown):
    limit_txt = "♾️ Unlimited" if int(free_limit) <= 0 else f"**{int(free_limit)}** downloads/hour"
    prem_txt = "♾️ Unlimited" if int(premium_limit) <= 0 else f"**{int(premium_limit)}** downloads/hour"
    return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  🆓 𝐅𝐫𝐞𝐞 𝐔𝐬𝐞𝐫 𝐋𝐢𝐦𝐢𝐭𝐬
┗━━━━━━━━━━━━━━━━━━━━━⍟

⏱️ **Free hourly limit:** {limit_txt}
💾 **Free file size limit:** **{int(max_size_mb)} MB**
📦 **Files per link (free):** **{int(max_files)}**
⭐ **Premium hourly limit:** {prem_txt}
⏳ **Download cooldown:** {cooldown}s

Tap any value below to change it instantly.
`0` downloads = unlimited.

💡 Custom per-user hourly override:
`/userlimit <user_id> <n>`

Owner commands:
`/setlimit free <n>` · `/setmaxsize <mb>` · `/maxfiles <n>`"""


def free_limit_buttons(*, free_limit, max_size_mb, max_files):
    """Quick-set buttons with a check mark on the active value."""
    def mark(active, label):
        return f"✅ {label}" if active else label

    fl, size, mf = int(free_limit), int(max_size_mb), int(max_files)
    return [
        [Button.inline(mark(fl == 0, "♾️ Unlimited"), data="planfl_set_0"),
         Button.inline(mark(fl == 1, "1"), data="planfl_set_1"),
         Button.inline(mark(fl == 3, "3"), data="planfl_set_3"),
         Button.inline(mark(fl == 5, "5"), data="planfl_set_5")],
        [Button.inline(mark(fl == 10, "10"), data="planfl_set_10"),
         Button.inline(mark(fl == 20, "20"), data="planfl_set_20"),
         Button.inline(mark(fl == 50, "50"), data="planfl_set_50"),
         Button.inline(mark(fl == 100, "100"), data="planfl_set_100")],
        [Button.inline(mark(size == 100, "💾 100 MB"), data="planfl_size_100"),
         Button.inline(mark(size == 200, "💾 200 MB"), data="planfl_size_200"),
         Button.inline(mark(size == 500, "💾 500 MB"), data="planfl_size_500"),
         Button.inline(mark(size == 1024, "💾 1 GB"), data="planfl_size_1024")],
        [Button.inline(mark(mf == 1, "📦 1 file"), data="planfl_files_1"),
         Button.inline(mark(mf == 3, "📦 3 files"), data="planfl_files_3"),
         Button.inline(mark(mf == 5, "📦 5 files"), data="planfl_files_5"),
         Button.inline(mark(mf == 10, "📦 10 files"), data="planfl_files_10")],
        [Button.inline("🔄 Refresh", data="planfl"),
         Button.inline("◀️ Back", data="planadmin")],
    ]


def plans_panel_text(plans):
    rows = []
    for plan in plans:
        badge = _badge(plan, "en")
        line = f"• {_plan_emoji(plan['days'])} **{_label(plan, 'en')}** — **₹{plan['price']}**"
        if badge:
            line += f"  ({badge})"
        rows.append(line)
    listing = "\n".join(rows) if rows else "No plans configured."
    return f"""┏━━━━━━━━━━━━━━━━━⍟
┃  💳 𝐏𝐥𝐚𝐧 𝐌𝐚𝐧𝐚𝐠𝐞𝐦𝐞𝐧𝐭
┗━━━━━━━━━━━━━━━━━━━━━⍟

{listing}

**Customize (admin):**
`/planprice <days> <₹>` — change price
`/planadd <days> <₹>` — add / update plan
`/planremove <days>` — remove plan
`/planlabel <days> EN | HI | NE` — labels
`/planbadge <days> EN | HI | NE` — badges
`/setplan <text>` — custom full card
`/setplanreset` — clear custom card
`/planreset` — reset everything
`/planpreview` — preview card"""


# ==================== REGISTER ====================

def register(bot, ctx):
    db = ctx["db"]
    is_admin = ctx["is_admin"]
    is_premium_user = ctx["is_premium_user"]
    revoke_premium = ctx["revoke_premium"]
    get_premium_remaining = ctx["get_premium_remaining"]
    get_all_premium_users = ctx["get_all_premium_users"]
    get_free_limit = ctx["get_free_limit"]
    set_free_limit = ctx["set_free_limit"]
    get_premium_limit = ctx["get_premium_limit"]
    get_max_files = ctx["get_max_files"]
    get_max_size = ctx["get_max_size"]
    set_max_size = ctx["set_max_size"]
    set_max_files = ctx["set_max_files"]
    get_cooldown = ctx["get_cooldown"]

    def _adm(m):
        return bool(m.sender_id and is_admin(m.sender_id))

    def _lang(uid):
        try:
            return ctx["get_lang"](uid) or "en"
        except Exception:
            return "en"

    def _audit(action, admin_id, details=""):
        fn = ctx.get("log_audit")
        if not fn:
            return
        try:
            fn(action, admin_id, details)
        except Exception:
            pass

    def _free_limit():
        try:
            return int(get_free_limit() or 0)
        except Exception:
            return 3

    def _max_size():
        try:
            return int(get_max_size() or 200)
        except Exception:
            return 200

    def _max_files():
        try:
            return int(get_max_files() or 1)
        except Exception:
            return 1

    def _render(uid):
        plans = load_plans(db)
        lang = _lang(uid)
        try:
            used = int(db.get(f"check_{uid}") or 0)
        except Exception:
            used = 0
        try:
            custom = db.get(PLAN_TEXT_KEY)
        except Exception:
            custom = None
        premium = False
        remaining = 0
        try:
            premium = bool(is_premium_user(uid))
        except Exception:
            pass
        try:
            remaining = int(get_premium_remaining(uid))
        except Exception:
            pass
        text = build_plan_card(
            lang=lang, plans=plans, free_limit=_free_limit(), used=used,
            premium=premium, remaining=remaining, custom_text=custom,
            max_size_mb=_max_size(), max_files=_max_files(),
        )
        return text, plans, lang

    async def _safe_answer(e, text=None, alert=False):
        try:
            await e.answer(text, alert=alert)
        except Exception:
            pass

    async def _show_card(e):
        text, plans, lang = _render(e.sender_id)
        try:
            await e.edit(text, parse_mode="markdown", link_preview=False,
                         buttons=plan_buttons(plans, lang))
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return
            try:
                await bot.send_message(e.chat_id, text, parse_mode="markdown",
                                       link_preview=False,
                                       buttons=plan_buttons(plans, lang))
            except Exception:
                pass

    # ---------- user commands ----------

    @bot.on(events.NewMessage(pattern=r"^/plan(?:@\w+)?\s*$", incoming=True, outgoing=False))
    async def _plan_cmd(m):
        text, plans, lang = _render(m.sender_id)
        await m.reply(text, parse_mode="markdown", link_preview=False,
                      buttons=plan_buttons(plans, lang))

    @bot.on(events.NewMessage(pattern=r"^/planpreview(?:@\w+)?\s*$", incoming=True,
                              outgoing=False, func=_adm))
    async def _plan_preview(m):
        text, plans, lang = _render(m.sender_id)
        await m.reply(text, parse_mode="markdown", link_preview=False,
                      buttons=plan_buttons(plans, lang))

    # ---------- admin panel ----------

    @bot.on(events.NewMessage(pattern=r"^/premium(?:@\w+)?\s*$", incoming=True,
                              outgoing=False, func=_adm))
    async def _premium_panel_cmd(m):
        try:
            total = db.scard(ALL_USERS_KEY) or int(db.hget(STATS_KEY, "total_users") or 0)
        except Exception:
            total = 0
        try:
            active = [u for u in get_all_premium_users() if is_premium_user(u)]
            premium_count = len(active)
        except Exception:
            premium_count = 0
        plans = load_plans(db)
        text = admin_panel_text(total_users=total, premium_users=premium_count,
                                plans=plans, free_limit=_free_limit(),
                                max_size_mb=_max_size(), max_files=_max_files())
        buttons = [
            [Button.inline("🆓 Free Tier Limits", data="planfl"),
             Button.inline("👥 Premium Users", data="planusers")],
            [Button.inline("💳 Plans & Prices", data="planplans"),
             Button.inline("📊 Overview", data="planstats")],
            [Button.inline("📋 Preview Plan Card", data="plan_show")],
            [Button.inline("◀️ Admin Panel", data="menu_admin")],
        ]
        await m.reply(text, parse_mode="markdown", buttons=buttons)

    # ---------- plan editing commands ----------

    @bot.on(events.NewMessage(pattern=r"^/planprice(?:@\w+)?\s+(\d+)\s+(\d+)\s*$",
                              incoming=True, outgoing=False, func=_adm))
    async def _plan_price(m):
        days, price = int(m.pattern_match.group(1)), int(m.pattern_match.group(2))
        plans = load_plans(db)
        plan = next((p for p in plans if p["days"] == days), None)
        if not plan:
            return await m.reply(
                f"No plan found for **{days} days**.\n"
                f"Add it first: `/planadd {days} {price}`"
            )
        plan["price"] = price
        save_plans(db, plans)
        _audit("PLAN_PRICE", m.sender_id, f"{days}d -> ₹{price}")
        await m.reply(
            f"✅ **{_label(plan, 'en')}** price updated to **₹{price}**.\n"
            f"Users now see the new price in /plan."
        )

    @bot.on(events.NewMessage(pattern=r"^/planadd(?:@\w+)?\s+(\d+)\s+(\d+)\s*$",
                              incoming=True, outgoing=False, func=_adm))
    async def _plan_add(m):
        days, price = int(m.pattern_match.group(1)), int(m.pattern_match.group(2))
        if days <= 0:
            return await m.reply("Days must be greater than 0.")
        plans = load_plans(db)
        existing = next((p for p in plans if p["days"] == days), None)
        if existing:
            existing["price"] = price
            action = "updated"
        else:
            plans.append({
                "days": days, "price": price,
                "label_en": _default_label(days, "en"),
                "label_hi": _default_label(days, "hi"),
                "label_ne": _default_label(days, "ne"),
                "badge_en": "", "badge_hi": "", "badge_ne": "",
            })
            plans.sort(key=lambda p: p["days"])
            action = "added"
        save_plans(db, plans)
        _audit("PLAN_ADD", m.sender_id, f"{days}d ₹{price} ({action})")
        await m.reply(
            f"✅ Plan **{_default_label(days, 'en')} — ₹{price}** {action}.\n"
            f"Preview: `/planpreview`"
        )

    @bot.on(events.NewMessage(pattern=r"^/planremove(?:@\w+)?\s+(\d+)\s*$",
                              incoming=True, outgoing=False, func=_adm))
    async def _plan_remove(m):
        days = int(m.pattern_match.group(1))
        plans = load_plans(db)
        if not any(p["days"] == days for p in plans):
            return await m.reply(f"No plan found for **{days} days**.")
        if len(plans) <= 1:
            return await m.reply("❌ At least one plan must remain.")
        plans = [p for p in plans if p["days"] != days]
        save_plans(db, plans)
        _audit("PLAN_REMOVE", m.sender_id, f"{days}d")
        await m.reply(f"🗑️ Plan **{days} days** removed.")

    def _split_labels(raw):
        parts = [p.strip() for p in str(raw).split("|") if p.strip()]
        if not parts:
            return None
        en = parts[0]
        hi = parts[1] if len(parts) > 1 else en
        ne = parts[2] if len(parts) > 2 else hi
        return en, hi, ne

    @bot.on(events.NewMessage(pattern=r"^/planlabel(?:@\w+)?\s+(\d+)\s+(.+?)\s*$",
                              incoming=True, outgoing=False, func=_adm))
    async def _plan_label(m):
        days = int(m.pattern_match.group(1))
        parsed = _split_labels(m.pattern_match.group(2))
        if not parsed:
            return await m.reply("Usage: `/planlabel <days> English | हिन्दी | नेपाली`")
        plans = load_plans(db)
        plan = next((p for p in plans if p["days"] == days), None)
        if not plan:
            return await m.reply(f"No plan found for **{days} days**.")
        plan["label_en"], plan["label_hi"], plan["label_ne"] = parsed
        save_plans(db, plans)
        _audit("PLAN_LABEL", m.sender_id, f"{days}d -> {parsed}")
        await m.reply(f"✅ Labels updated for **{days} days**.")

    @bot.on(events.NewMessage(pattern=r"^/planbadge(?:@\w+)?\s+(\d+)\s+(.+?)\s*$",
                              incoming=True, outgoing=False, func=_adm))
    async def _plan_badge(m):
        days = int(m.pattern_match.group(1))
        parsed = _split_labels(m.pattern_match.group(2))
        if not parsed:
            return await m.reply("Usage: `/planbadge <days> English | हिन्दी | नेपाली`")
        plans = load_plans(db)
        plan = next((p for p in plans if p["days"] == days), None)
        if not plan:
            return await m.reply(f"No plan found for **{days} days**.")
        plan["badge_en"], plan["badge_hi"], plan["badge_ne"] = parsed
        save_plans(db, plans)
        _audit("PLAN_BADGE", m.sender_id, f"{days}d -> {parsed}")
        await m.reply(f"✅ Badges updated for **{days} days**.")

    @bot.on(events.NewMessage(pattern=r"^/planreset(?:@\w+)?\s*$", incoming=True,
                              outgoing=False, func=_adm))
    async def _plan_reset(m):
        try:
            db.delete(PLAN_KEY)
            db.delete(PLAN_TEXT_KEY)
        except Exception:
            pass
        _audit("PLAN_RESET", m.sender_id, "defaults restored")
        await m.reply(
            "♻️ Plans reset to defaults:\n"
            "• 10 Days — ₹40\n• 15 Days — ₹60\n• 1 Month — ₹99\n\n"
            "Custom plan text cleared."
        )

    @bot.on(events.NewMessage(pattern=r"^/setplanreset(?:@\w+)?\s*$", incoming=True,
                              outgoing=False, func=_adm))
    async def _setplan_reset(m):
        try:
            db.delete(PLAN_TEXT_KEY)
        except Exception:
            pass
        _audit("PLAN_TEXT_RESET", m.sender_id, "custom text cleared")
        await m.reply("✅ Custom plan text cleared. /plan now uses the decorative card.")

    # ---------- user callbacks ----------

    @bot.on(events.CallbackQuery(data=b"plan_show"))
    async def _cb_plan_show(e):
        await _safe_answer(e)
        await _show_card(e)

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"plan_buy_")))
    async def _cb_plan_buy(e):
        try:
            days = int(e.data.decode().split("_", 2)[2])
        except Exception:
            return await _safe_answer(e, "Invalid plan.", alert=True)
        plan = next((p for p in load_plans(db) if p["days"] == days), None)
        if not plan:
            return await _safe_answer(
                e, "This plan is no longer available. Send /plan to refresh.", alert=True
            )
        text = build_purchase_card(plan=plan, lang=_lang(e.sender_id))
        buttons = [
            [Button.url("💬 Contact @abdul97233", CONTACT_URL)],
            [Button.inline("◀️ Back to Plans", data="plan_show")],
        ]
        await _safe_answer(e)
        try:
            await e.edit(text, parse_mode="markdown", link_preview=False, buttons=buttons)
        except Exception:
            try:
                await bot.send_message(e.chat_id, text, parse_mode="markdown",
                                       link_preview=False, buttons=buttons)
            except Exception:
                pass

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"plan_lang_")))
    async def _cb_plan_lang(e):
        try:
            code = e.data.decode().split("_", 2)[2]
        except Exception:
            code = "en"
        if code not in ("en", "hi", "ne"):
            code = "en"
        try:
            db.set(f"{LANG_PREFIX}_{e.sender_id}", code)
        except Exception:
            pass
        name = {"en": "English", "hi": "हिन्दी", "ne": "नेपाली"}.get(code, "English")
        await _safe_answer(e, f"Language: {name}")
        await _show_card(e)

    # ---------- admin callbacks ----------

    def _admin_only(e):
        return bool(e.sender_id and is_admin(e.sender_id))

    async def _deny(e):
        await _safe_answer(e, "Access denied!", alert=True)

    async def _show_admin_panel(e):
        try:
            total = db.scard(ALL_USERS_KEY) or int(db.hget(STATS_KEY, "total_users") or 0)
        except Exception:
            total = 0
        try:
            premium_count = len([u for u in get_all_premium_users() if is_premium_user(u)])
        except Exception:
            premium_count = 0
        text = admin_panel_text(total_users=total, premium_users=premium_count,
                                plans=load_plans(db), free_limit=_free_limit(),
                                max_size_mb=_max_size(), max_files=_max_files())
        buttons = [
            [Button.inline("🆓 Free Tier Limits", data="planfl"),
             Button.inline("👥 Premium Users", data="planusers")],
            [Button.inline("💳 Plans & Prices", data="planplans"),
             Button.inline("📊 Overview", data="planstats")],
            [Button.inline("📋 Preview Plan Card", data="plan_show")],
            [Button.inline("◀️ Admin Panel", data="menu_admin")],
        ]
        await e.edit(text, parse_mode="markdown", buttons=buttons)

    @bot.on(events.CallbackQuery(data=b"planadmin"))
    async def _cb_admin_panel(e):
        if not _admin_only(e):
            return await _deny(e)
        await _safe_answer(e)
        await _show_admin_panel(e)

    async def _render_free_panel(e):
        text = free_limit_text(
            free_limit=_free_limit(),
            premium_limit=get_premium_limit(),
            max_files=_max_files(),
            max_size_mb=_max_size(),
            cooldown=get_cooldown(),
        )
        buttons = free_limit_buttons(
            free_limit=_free_limit(),
            max_size_mb=_max_size(),
            max_files=_max_files(),
        )
        try:
            await e.edit(text, parse_mode="markdown", buttons=buttons)
        except Exception:
            pass

    @bot.on(events.CallbackQuery(data=b"planfl"))
    async def _cb_free_limit(e):
        if not _admin_only(e):
            return await _deny(e)
        await _safe_answer(e)
        await _render_free_panel(e)

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"planfl_set_")))
    async def _cb_free_limit_set(e):
        if not _admin_only(e):
            return await _deny(e)
        try:
            value = int(e.data.decode().split("_", 2)[2])
        except Exception:
            return await _safe_answer(e, "Invalid value.", alert=True)
        try:
            set_free_limit(value)
        except Exception as exc:
            return await _safe_answer(e, f"Failed: {exc}", alert=True)
        _audit("PLAN_FREE_LIMIT", e.sender_id, f"set to {value}")
        await _safe_answer(e, "♾️ Unlimited" if value == 0 else f"Set to {value}/hour")
        await _render_free_panel(e)

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"planfl_size_")))
    async def _cb_free_size(e):
        if not _admin_only(e):
            return await _deny(e)
        try:
            value = int(e.data.decode().split("_", 2)[2])
        except Exception:
            return await _safe_answer(e, "Invalid size.", alert=True)
        if value < 1:
            return await _safe_answer(e, "Size must be at least 1 MB.", alert=True)
        try:
            set_max_size(value)
        except Exception as exc:
            return await _safe_answer(e, f"Failed: {exc}", alert=True)
        _audit("PLAN_FREE_SIZE", e.sender_id, f"set to {value}MB")
        label = "1 GB" if value >= 1024 else f"{value} MB"
        await _safe_answer(e, f"Size limit: {label}")
        await _render_free_panel(e)

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"planfl_files_")))
    async def _cb_free_files(e):
        if not _admin_only(e):
            return await _deny(e)
        try:
            value = int(e.data.decode().split("_", 2)[2])
        except Exception:
            return await _safe_answer(e, "Invalid value.", alert=True)
        if value < 1:
            return await _safe_answer(e, "At least 1 file.", alert=True)
        try:
            set_max_files(value)
        except Exception as exc:
            return await _safe_answer(e, f"Failed: {exc}", alert=True)
        _audit("PLAN_FREE_FILES", e.sender_id, f"set to {value}")
        await _safe_answer(e, f"Files per link: {value}")
        await _render_free_panel(e)

    async def _render_users_panel(e):
        ids = []
        try:
            ids = list(get_all_premium_users() or [])
        except Exception:
            pass
        active = []
        for uid in ids:
            try:
                if is_premium_user(uid):
                    active.append(int(uid))
            except Exception:
                continue

        def _rem(uid):
            try:
                return int(get_premium_remaining(uid))
            except Exception:
                return 0

        active.sort(key=_rem, reverse=True)

        if not active:
            text = (
                "┏━━━━━━━━━━━━━━━━━⍟\n"
                "┃  👥 𝐏𝐫𝐞𝐦𝐢𝐮𝐦 𝐔𝐬𝐞𝐫𝐬\n"
                "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
                "No active premium users.\n\n"
                "Grant premium with `/addpremium <id> <days>`."
            )
            buttons = [
                [Button.inline("🔄 Refresh", data="planusers")],
                [Button.inline("◀️ Back", data="planadmin")],
            ]
            return text, buttons

        lines = [f"┏━━━━━━━━━━━━━━━━━⍟",
                 "┃  👥 𝐏𝐫𝐞𝐦𝐢𝐮𝐦 𝐔𝐬𝐞𝐫𝐬",
                 "┗━━━━━━━━━━━━━━━━━━━━━⍟", ""]
        buttons = []
        for uid in active[:10]:
            rem = _rem(uid)
            if rem > 9000000:
                status = "♾️ Permanent"
            else:
                days, hours = rem // 86400, (rem % 86400) // 3600
                status = f"⏰ {days}d {hours}h left"
            try:
                user = await bot.get_entity(uid)
                name = user.first_name or "User"
                uname = f" @{user.username}" if user.username else ""
            except Exception:
                name, uname = "Unknown", ""
            lines.append(f"• **{name}**{uname}\n  `{uid}` — {status}")
            short = name[:16] + ("…" if len(name) > 16 else "")
            buttons.append([Button.inline(f"❌ Revoke {short}", data=f"planrev_{uid}")])

        if len(active) > 10:
            lines.append(f"\n…and **{len(active) - 10}** more. Use `/premium_users`.")

        lines.append(f"\n**Total active:** {len(active)}")
        buttons.append([Button.inline("🔄 Refresh", data="planusers")])
        buttons.append([Button.inline("◀️ Back", data="planadmin")])
        return "\n".join(lines), buttons

    @bot.on(events.CallbackQuery(data=b"planusers"))
    async def _cb_users(e):
        if not _admin_only(e):
            return await _deny(e)
        await _safe_answer(e)
        text, buttons = await _render_users_panel(e)
        await e.edit(text, parse_mode="markdown", buttons=buttons)

    @bot.on(events.CallbackQuery(func=lambda e: e.data and e.data.startswith(b"planrev_")))
    async def _cb_revoke(e):
        if not _admin_only(e):
            return await _deny(e)
        try:
            uid = int(e.data.decode().split("_", 1)[1])
        except Exception:
            return await _safe_answer(e, "Invalid user.", alert=True)
        try:
            revoke_premium(uid)
        except Exception as exc:
            return await _safe_answer(e, f"Failed: {exc}", alert=True)
        _audit("PLAN_REVOKE", e.sender_id, f"user {uid}")
        await _safe_answer(e, f"Premium revoked from {uid}.")
        text, buttons = await _render_users_panel(e)
        try:
            await e.edit(text, parse_mode="markdown", buttons=buttons)
        except Exception:
            pass

    @bot.on(events.CallbackQuery(data=b"planplans"))
    async def _cb_plans(e):
        if not _admin_only(e):
            return await _deny(e)
        text = plans_panel_text(load_plans(db))
        buttons = [
            [Button.inline("📋 Preview Card", data="plan_show")],
            [Button.inline("🔄 Refresh", data="planplans"),
             Button.inline("◀️ Back", data="planadmin")],
        ]
        await _safe_answer(e)
        await e.edit(text, parse_mode="markdown", buttons=buttons)

    @bot.on(events.CallbackQuery(data=b"planstats"))
    async def _cb_stats(e):
        if not _admin_only(e):
            return await _deny(e)
        try:
            total = db.scard(ALL_USERS_KEY) or int(db.hget(STATS_KEY, "total_users") or 0)
        except Exception:
            total = 0
        try:
            premium_count = len([u for u in get_all_premium_users() if is_premium_user(u)])
        except Exception:
            premium_count = 0
        free_count = max(total - premium_count, 0)
        fl = _free_limit()
        limit_display = "♾️ Unlimited" if fl <= 0 else f"{fl}/hour"
        text = (
            "┏━━━━━━━━━━━━━━━━━⍟\n"
            "┃  📊 𝐎𝐯𝐞𝐫𝐯𝐢𝐞𝐰\n"
            "┗━━━━━━━━━━━━━━━━━━━━━⍟\n\n"
            f"👥 **Total users:** {total}\n"
            f"⭐ **Premium:** {premium_count}\n"
            f"🆓 **Free:** {free_count}\n\n"
            f"⏱️ **Free hourly limit:** {limit_display}\n"
            f"📦 **Max files (free):** {get_max_files()}\n"
            f"⏳ **Cooldown:** {get_cooldown()}s\n"
            f"💳 **Plans:** {len(load_plans(db))}"
        )
        buttons = [
            [Button.inline("🔄 Refresh", data="planstats")],
            [Button.inline("◀️ Back", data="planadmin")],
        ]
        await _safe_answer(e)
        await e.edit(text, parse_mode="markdown", buttons=buttons)

    @bot.on(events.CallbackQuery(data=b"plan_close"))
    async def _cb_close(e):
        await _safe_answer(e)
        try:
            await e.delete()
        except Exception:
            pass

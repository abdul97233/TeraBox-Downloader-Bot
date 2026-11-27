# Changelog

All notable changes to the TeraBox Downloader Bot.

---

## v3.12 — Free Tier: 3/hour, 200 MB, One File at a Time (2026-11-27)

### New free-tier defaults
- **3 downloads per hour** (was 10)
- **200 MB max file size** (was 500 MB)
- **1 file per link** — multi-file/folder links are rejected for free users
- Owner, admins and premium users still bypass every limit.

### Easy admin management
- `/premium` → **🆓 Free Tier Limits** now controls all three values with one tap:
  - hourly limit: `♾️ 0 / 1 / 3 / 5 / 10 / 20 / 50 / 100`
  - file size: `100 MB / 200 MB / 500 MB / 1 GB`
  - files per link: `1 / 3 / 5 / 10`
- Active values are marked with ✅.
- All three limits are persisted in Redis (`free_download_limit`, `free_max_file_size_mb`, `max_files_per_request`) and survive restarts and `/update`.
- New owner command `/setmaxsize <mb>`; `/maxfiles <n>` now also persists.

### Fixed
- Free-tier size limit is now checked **before** the cached-forwarding path, so a large cached file can no longer bypass the 200 MB limit.
- Plan cards, welcome text, rate-limit/error messages and README updated to the new limits (EN/HI/NE).

---

## v3.11 — Premium Plans, Purchase Flow & User Management (2026-11-27)

### Premium Plans (decorative, multilingual)
- New `/plan` card in **English, Hindi, and Nepali** with instant language buttons.
- Default pricing: **10 days — ₹40**, **15 days — ₹60**, **1 month — ₹99**.
- Plans are stored in Redis (`plan_config`) and fully admin-customizable.
- Each plan has its own **Buy** button; the purchase card shows the price, duration, benefits, and payment methods.
- **Payments accepted from India & Nepal** — UPI, Google Pay, PhonePe, Paytm, eSewa, Khalti, IME Pay.
- Purchase contact: **@abdul97233** (direct URL button on the card).
- Free users now see **Upgrade Premium** / **View Plans** buttons on:
  - hourly rate-limit messages
  - max-files-per-link errors
  - 500 MB file-size errors

### Free & Premium User Management
- New `/premium` admin panel with buttons:
  - **Free Hourly Limit** — quick-set 0/1/3/5/10/20/50/100 (0 = unlimited)
  - **Premium Users** — live list with remaining time + one-tap revoke
  - **Plans & Prices** — current plan overview and customization commands
  - **Overview** — total/premium/free users, limits, cooldown, plan count
- Free hourly limit is **persisted in Redis** and survives restarts and `/update`.
- `/setlimit`, `/userlimit`, `/showlimit` still work; `0` correctly means unlimited.
- Premium grant/revoke/renew commands (`/pre`, `/de`, `/addpremium`, `/delpremium`, `/renew`) unchanged.

### Plan Customization Commands (admin)
- `/planprice <days> <₹>` — change a plan's price
- `/planadd <days> <₹>` — add or update a plan
- `/planremove <days>` — remove a plan (at least one remains)
- `/planlabel <days> EN | HI | NE` — set plan labels
- `/planbadge <days> EN | HI | NE` — set plan badges
- `/planreset` — restore default plans + clear custom text
- `/planpreview` — preview the card exactly as users see it
- `/setplan <text>` — full custom card override (existing)
- `/setplanreset` — clear the custom override

### Fixed
- Free limit `0` (unlimited) no longer triggers the hourly rate-limit message.
- Custom per-user limit `0` is correctly treated as unlimited.

---

## v3.10.1 — Auto-Restart After Crash / Reboot (2026-11-26)

### Bot no longer stays offline
- **New `deploy/install-service.sh`** — installs the bot as a systemd service (`terabox-bot`):
  - `Restart=always` + `RestartSec=5` → back online ~5s after a crash, OOM kill or VPS reboot
  - `StartLimitIntervalSec=0` → systemd never gives up retrying
  - stdout/stderr appended to `bot.log` → `/logs` keeps working
  - Stops only the manually-started bot for this repo (safe for other services)
- **New `deploy/watchdog.sh`** — cron fallback (`* * * * *`) for hosts without systemd; automatically does nothing when the systemd unit is installed (no duplicate bots)
- `setup.sh` and the `/logs` empty-file hint now point to the installer
- Compatible with `/update` (`os.execl` keeps the same PID, service stays active)

---

## v3.10 — Queue Deleted: Direct Sequential Downloads (2026-10-20)

### Download Queue — Removed Entirely
- Multi-link posts no longer use a queue: the **first link downloads normally, then the remaining links in the same post are downloaded one-by-one automatically**, each as its own normal download message (progress bar → file).
- Removed: Redis queue (`q:items:*`), `/queue`, `/clearqueue`, queue pause/resume, positions, dedup checks, and all queue drain/retry logic.
- Chained links skip the 10s anti-spam cooldown (already accepted at request time), but hourly download limits still apply per link.

### Multi-File / Folder Links
- All files in a folder/multi-file link are **extracted at once** and downloaded in parallel; each completed file is **sent one-by-one** to the chat as soon as it's ready.
- Multi-file captions now include the original **TeraBox Link** (was missing there).
- MAX_FILES_PER_REQUEST still caps free users; premium/owner unaffected.

### Fixed
- Failure of one chained link no longer stops the others (each link errors independently and the chain continues).

---

## v3.9 — Queue Rewrite, Multi-Link & URL Fixes (2026-10-20)

### Download Queue — Rewritten From Scratch
- **New per-user queue model**: Redis list `q:items:{uid}` with compact JSON items, global stats set `q:users`
- **Legacy migration**: old `queue:user:{uid}` items move automatically to the new key on first touch
- **Single-drain guard**: only one queue processor per user can run at a time (no double processing)
- **Deduplication**: enqueuing the same link (or same share code via a mirror domain) is skipped
- **Smart requeue**: rate-limit / maintenance stops draining instead losing items; failed items re-queued at the head with retry counter (max 3, then user notified)
- **Queue now drains itself**: after every download (success, cached hit, failure) the next queued item starts automatically — previously only the single-file success path could advance the queue
- **Queue items skip cooldown / force-join checks** (already validated at request time) — fixes queue items failing because of the 10s download cooldown
- New `/queue` for everyone (previously admin-only): view with positions + retry badges, `pause`, `resume`, `remove <position>`, `clear`; admins get `stats` and `view <user_id>`

### Multi-Link In One Post — Fixed
- Extra links enqueue exactly once, after maintenance/ban/cooldown/force-join/rate-limit gates (no more double-enqueue loops)
- New users with an active queue: every link in the message is queued with dedupe

### URL Extraction — Rewritten (fixes wrong "Original Link" in captions)
- Regex `\S+` grabbed trailing junk (`)`, `,`, `|`, quotes) and comma-joined links merged into one broken URL
- New extractor splits on separators, strips trailing punctuation, dedupes by share code, caps at 20 links
- `Original Link` caption now always shows a clean, clickable URL

### Media Tool Fixes
- `/mp3`, `/compress`, `/subtitle` final status messages no longer die on `_final_edit` recursion (Cancel button now clears properly)
- `/subtitle` now **muxes**: Telethon has no `subtitle=` send option — the .srt is muxed into the mp4 as a soft track via ffmpeg, then sent; downloads are cancellable via the queue job registry

### Fixed
- Queue `FakeMessage` was missing `.chat` — cached-file queue items crashed with AttributeError and were retried to death
- `/vd` command: byte/str handling, `cached_videos` set index with auto-rebuild fallback in an executor + 60s timeout (no more bot hang on rebuild)

---

## v3.8 — Limits, Multi-Link & User Management (2026-09-21)

### Configurable Download Limits
- **New config vars**: `FREE_DOWNLOAD_LIMIT`, `PREMIUM_DOWNLOAD_LIMIT`, `MAX_FILES_PER_REQUEST`, `DOWNLOAD_COOLDOWN_SECONDS`
- **Runtime commands** (owner only):
  - `/setlimit free <n>` — set free user hourly limit
  - `/setlimit premium <n>` — set premium user hourly limit (0 = unlimited)
  - `/maxfiles <n>` — max files per single link (free users)
  - `/setcooldown <seconds>` — download cooldown for free users
  - `/userlimit <user_id> <n>` — custom limit for specific user (0 = unlimited)
- **Owner bypasses all limits** — no rate limits, no file limits, no cooldowns

### Multi-Link Support
- **`get_all_urls_from_string()`** in tools.py extracts all valid TeraBox URLs from a message
- When multiple links sent in one message, bot processes each sequentially

### New User Notification with Tap-to-Contact
- Admin notification now includes clickable user name (`tg://user?id=ID`) for direct contact
- Works even when user has no username

### Other Improvements
- Updated welcome text to show current free user limit dynamically
- Rate limit error messages use translation system with `{limit}` placeholder
- Nepali/Hindi translations updated

---

## v3.7 — Upload Timeout Fixes (2026-09-21)

### Upload Stuck-for-Hours Fixed
- **Bot API upload timeout reduced** from 1800s (30 min) → 300s (5 min) in `_bot_api_send` (tools.py:346)
- **Telethon send_file fallback wrapped** with `asyncio.wait_for(timeout=300)` at all 3 upload paths (main.py)
- **send_document_via_api async wrapper** now has 330s timeout as safety net
- Prevents uploads hanging for 30-60 minutes on network issues

---

## v3.6 — Broadcast Fixes (2026-09-21)

### Broadcast Overhaul
- **Removed duplicate legacy `/broadcast` handler** in `commands/ux.py` — both handlers were firing, causing double sends (one with forward tag, one preview)
- **Removed "Forwarded from" tag** — reply+`/broadcast` now uses `drop_author=True` (sends as copy)
- **Fixed caption flow** — media broadcast now correctly switches to `wait_caption` state (caption input was silently ignored before)
- **Sticker detection fixed** — `m.sticker` checked before `m.document`; sticker mode requires a sticker, media mode rejects stickers
- **Async-safe user collection** — `_collect_ids` awaits coroutines directly instead of `run_until_complete` (crashed inside running loop)
- **Consolidated send logic** — single `_deliver()` helper (text/media/sticker/forward) used for normal + FloodWait-retry paths
- **Commands no longer swallowed** — `/command` messages ignored by broadcast content handler while waiting for input
- **Progress updates every chunk** — removed broken modulo check that rarely triggered

---

## v3.5 — Config Backup/Restore (2026-09-21)

### Config Backup
- **`/config_backup`** — sends config.py file to owner via bot
- **`/set_config`** — restore config.py by replying to a file
- Syntax check before replacing — invalid config rejected
- Auto-backup old config to `config.py.bak`
- Audit log for both operations

---

## v3.4 — API Management + Watermark Skip (2026-09-21)

### API Endpoint Management from Bot
- **`/setapi`** — shows current endpoints with health status
- **`/setapi add <name> <url> [token]`** — add new API endpoint
- **`/setapi remove <name>`** — remove endpoint
- **`/setapi edit <name> <url> [token]`** — update endpoint URL/token
- **`/setapi list`** — show all endpoints with stats
- **Persisted to Redis** — endpoints survive restarts
- **Legacy compatibility** — `/setapi primary|fallback <tpl>` still works

### Watermark Optimization
- **200MB limit for all users** — watermark skipped for files > 200MB (was 500MB for free, 200MB for premium)

### Updated Commands
- **`/reloadconfig`** — now rebuilds load balancer from persisted endpoints

---

## v3.3 — Modern Broadcast (2026-09-21)

### Broadcast Center
- **Button-based menu** — `/broadcast` opens interactive broadcast center
- **📝 Text** — type message, preview, confirm, send
- **📷 Media** — send photo/video, optionally add caption, preview, confirm
- **🎭 Sticker** — send sticker, preview, confirm
- **↩️ Forward** — reply to message, forward as-is (preserves format)
- **Preview step** — see type, caption, recipient count before sending
- **Edit before send** — go back to change content
- **Cancel at any stage** — clean state reset

### Progress & Reliability
- **Live progress bar** — sent/failed/remaining counter
- **FloodWait auto-resume** — waits and continues automatically
- **Skip owner** — doesn't broadcast to bot owner
- **Chunked sending** — 50 users per batch with 2s delay

### New Files
- **`commands/broadcast.py`** — state machine, menu, preview, send with progress

### Updated Files
- **`utils/flood.py`** — added `patient_send_file` for media broadcasts
- **`main.py`** — registered broadcast pack, updated admin panel button
- **`README.md`** — updated broadcast description, project structure
- **`CHANGELOG.md`** — this entry

---

## v3.2 — API Load Balancer (2026-09-15)

### Load Balancing
- **Health-Aware Round-Robin** — distributes requests across N API endpoints
- **Circuit Breaker** — auto-disables endpoints after 5 consecutive failures (120s cooldown)
- **Auto-recovery** — failing APIs automatically retried after cooldown expires
- **Config-driven** — `API_ENDPOINTS` list in config.py, add/remove APIs without code changes
- **Per-API stats** — success rate, avg latency, request count, circuit state

### New Files
- **`utils/loadbalancer.py`** — `APIEndpoint` class + `LoadBalancer` singleton

### Config Changes
- **`API_ENDPOINTS`** — new list format replaces old `TERABOX_API_TEMPLATE`/`TERABOX_FALLBACK_API_TEMPLATE`
- Legacy templates kept for backward compatibility

### Updated Commands
- **`/apihealth`** — now shows load balancer stats (per-API success rate, latency, circuit state) + live probe

---

## v3.1 — Extended Format Support (2026-09-15)

### Format Expansion
- **67 video extensions** — added `.ogg`, `.mxf`, `.yuv`, `.viv`, `.m4p` (broadcast/pro formats)
- **45 photo extensions** — added `.dib`, `.rle`, `.jxl`, `.jxr`, `.tga`, `.pcx`, `.exr`, `.psd`, `.xcf`, `.pnm`, `.ppm`, `.pgm`, `.pbm`, `.ktx`, `.pef`, `.mrw`, `.srf`, `.sr2`, `.dcr`, `.erf`
- **112 total formats** — up from 90 (24% increase)
- JPEG XL (`.jxl`) — modern high-efficiency format
- OpenEXR (`.exr`) — film/VFX industry standard
- Camera RAW — Pentax, Minolta, Sony, Kodak, Epson variants
- OpenGL textures (`.ktx`) — game development support

### Boot Notification Cleanup
- **Removed stats line** — Users/Premium/Admins/Storage no longer shown in online status
- Cleaner, less noisy startup message

### README Updates
- **Domain count fixed** — accurate 47 supported TeraBox domains (was "50+")
- **Extension counts updated** — 67 video, 45 photo

---

## v3.0 — Modular Rewrite (2026-09-12)

### Architecture
- **Modular file structure** — split 4600-line `main.py` into `commands/`, `utils/`, `handlers/` directories
- **16 command modules** — admin, analytics, backup, cancel, config editor, library, maintenance, media, mystats, redeem, referral, status, UX
- **6 utility modules** — errors, flood protection, jobs, log redaction, premium, tags
- **Error isolation** — per-file download failures no longer crash entire handler
- **Boot notification** — pro card with build ID, boot number, packs count, storage ID, maintenance status

### Download System
- **HTTP 500 retries** — 3 attempts per file with progressive delay
- **Fallback API retry** — primary fails → fallback automatically
- **Strict file completion verify** — `!=` instead of `<` for file size check
- **Upload 2-retry loop** — retry on upload failure
- **mp4-only watermark** — non-mp4 files skip watermark instead of failing
- **In-flight dedup** — prevents duplicate downloads for same link (`dl:inflight:{code}`)
- **Cache system** — auto-send cached files, stale entry purge
- **Searchable library** — auto-index uploads, `/search`, `/reindex`

### Progress & UI
- **Fixed stuck progress bars** — watermark/compress/videoinfo timeouts resolved
- **Upload bars labeled "Uploading"** — distinguishes from download progress
- **Flood-aware edit backoff** — 2s throttle per edit, account-wide backoff on FloodWait
- **`/cancel` with job registry** — FFmpeg kill-on-cancel, file cleanup, waiter notification on failure
- **Cancel button removal** — buttons clear on all terminal states (success, failure, cancel confirmation)
- **Media tool menus** — `/mp3` bitrate selector (128/192/256/320), `/compress` resolution selector (480/720/1080, no upscaling)

### Premium System
- **Tag format fix** — `(OWNER)` parentheses, auto-remove when premium expires
- **Premium expiry reminders** — hourly sweep, 3d/1d/expired notifications
- **`/addpremium` `/delpremium` `/renew`** — full premium lifecycle
- **`/masstag` `/untag`** — bulk tag management
- **Member-since tracking** — `member_since:{uid}` Redis key

### Admin Tools
- **`/finduser`** — lookup any user's status/premium/tag
- **`/ban` `/unban`** — ban/unban users
- **`/addpremium` `/delpremium` `/renew`** — manage premium
- **`/masstag` `/untag`** — bulk tag/untag users
- **`/gcheck`** — validate gift cards
- **`/apihealth`** — check API response times
- **`/errors`** — recent error log entries
- **`/configview` `/configset` `/configreset`** — runtime config editor
- **`/setapi` `/reloadconfig`** — rotate API templates live
- **`/reindex`** — rebuild file library index
- **`/refstats`** — referral statistics
- **Audit log** — tracks all admin actions

### Referral System (v2)
- **New link format** — `ref_NTM-{tg_id}` (simple, readable, uses Telegram ID)
- **Count on join** — referral credited immediately when someone joins via link (not on first download)
- **Modern UI** — progress bars, tier visualization, share/claim/stats buttons
- **Self-redeem** — "Claim Reward" button to manually claim tier rewards
- **Cumulative tiers** — 5→1d, 10→3d, 25→7d (one-time at each threshold)
- **Self-ref protection** — cannot refer yourself, each user attributed once

### Safety & Reliability
- **FloodWait protection** — global edit backoff, patient_forward, patient_reply, patient_send
- **API log redaction** — URLs/tokens stripped from logs (`utils/logx.py`)
- **Centralized error messages** — `utils/errors.py` for consistent user-facing text
- **FFmpeg kill-on-cancel** — stops running video processing when user cancels
- **File cleanup on cancel** — partial downloads removed
- **Boot-clear stale claims** — `dl:inflight:*` and `dl:wait:*` cleared on startup
- **Restart flood-safe** — `/restart` and `/force` use patient_reply

### Broadcast & UX
- **Reply-to-forward** — broadcast preserves format, buttons, media
- **FloodWait resume** — broadcast pauses and continues after cooldown
- **Self-skip** — broadcast skips sending to the bot itself
- **Redeem confirmations** — show full name, username, user ID for both typed and button paths
- **Gift card auto-redeem** — button in channel posts auto-redeems on click

### Bug Fixes
- **Legacy Markdown escaping** — stray backslashes in captions fixed
- **Watermark timeouts** — `veryfast` preset + 300s timeout, was 900s+
- **Progress bar stuck at 90-100%** — videoinfo/watermark timeouts resolved
- **Font.ttf removed from git** — auto-downloads from GitHub on first watermark
- **CRLF line endings** — consistent across all files

---

## v2.x — Original Monolith

- Single `main.py` with all handlers
- Basic TeraBox download
- Premium system with gift cards
- Admin panel
- Media tools (mp3, compress)
- Button-based UI
- 3 languages (English, Nepali, Hindi)

---

## v1.0 — Initial Release

- Basic TeraBox link download
- Telegram bot interface
- Redis storage

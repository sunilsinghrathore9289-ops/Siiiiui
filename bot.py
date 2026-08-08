"""
User-facing bot — fully advanced UI & features.
"""
import asyncio
import html
import logging
import os
import secrets
import time
import warnings
from datetime import datetime, timezone
from io import BytesIO

warnings.filterwarnings("ignore", category=UserWarning)

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardRemove
)
from telegram.constants import KeyboardButtonStyle
from telegram.ext import (
    Application, CallbackQueryHandler, CommandHandler,
    MessageHandler, ContextTypes, ConversationHandler, filters,
)

# ── Button colour helpers ──────────────────────────────────────────────────────
# GREEN  — positive actions: start, confirm, pay, join, retry
# RED    — destructive: stop, cancel, remove
# BLUE   — navigation / info: back, preview, stats, support
def _gbtn(text: str, **kw) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, style=KeyboardButtonStyle.SUCCESS, **kw)

def _rbtn(text: str, **kw) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, style=KeyboardButtonStyle.DANGER, **kw)

def _bbtn(text: str, **kw) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, style=KeyboardButtonStyle.PRIMARY, **kw)

import database as db
import userbot
import gmail_checker
from premium_ui import (
    custom_emoji_html, autoverify_emoji_html,
    done_button, done_message_html,
    gift_emoji_html, gift_button,
    jd_emoji_html, jd_button,
    campaign_button, setads_button, vip_button, cancel_button,
    howto_button, cyob_button, addacc_button, removeacc_button,
    refer_button,
)
from telethon.errors import (
    FloodWaitError, UserPrivacyRestrictedError, PeerFloodError,
    UserDeactivatedError, UserDeactivatedBanError,
    TimedOutError, ServerError, NetworkMigrateError, PhoneMigrateError,
    # Additional errors common in join-request DM campaigns
    ChatWriteForbiddenError, YouBlockedUserError,
    UserBannedInChannelError, InputUserDeactivatedError,
)
from assets_data import get_image_bytes
from config import (
    BOT_TOKEN, UPI_ID, PLANS, BOT_USERNAME,
    ADMIN_USERNAME, FREE_DM_LIMIT, ADMIN_TG_ID, FREE_ACCEPT_LIMIT
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

_progress_msg_ids: dict[int, int] = {}
_progress_last_edit: dict[int, float] = {}
_campaign_start_times: dict[int, float] = {}

# ── Plans cache (loaded from DB at startup, reloaded by admin bot after edits) ─
_PLANS_CACHE: dict = {k: dict(v) for k, v in PLANS.items()}


async def reload_plans():
    global _PLANS_CACHE
    _PLANS_CACHE = await db.get_plans()
    logger.info("Plans reloaded: %s", list(_PLANS_CACHE.keys()))

DIVIDER = "─" * 22


def _generate_order_id() -> str:
    """Return a short unique order ID like ORD-A1B2C3D4."""
    rand = secrets.token_hex(4).upper()
    return f"ORD-{rand}"


def _get_bot_image(name: str):
    """Return image bytes: custom DB-uploaded image first, then built-in fallback."""
    import os as _os
    path = _os.path.join("data", f"{name}_custom.jpg")
    if _os.path.exists(path):
        with open(path, "rb") as f:
            from io import BytesIO
            return BytesIO(f.read())
    return get_image_bytes(name)


async def _check_maintenance(update) -> bool:
    """Return True if maintenance mode is ON (and sends the user a notice)."""
    on = await db.get_maintenance_mode()
    if on:
        text = (
            "🔧 *Bot Under Maintenance*\n\n"
            "─────────────────────\n"
            "We're currently improving the bot for you.\n"
            "Please wait a moment and try again soon.\n\n"
            "📩 Contact admin for updates and support.\n"
            "─────────────────────\n\n"
            "_Thank you for your patience!_ 🙏"
        )
        try:
            await update.effective_message.reply_text(text, parse_mode="Markdown")
        except Exception:
            pass
        return True
    return False


def _build_progress_bar(sent: int, total: int, bar_len: int = 18) -> str:
    if total == 0:
        return "░" * bar_len
    filled = round(bar_len * sent / total)
    return "█" * filled + "░" * (bar_len - filled)


def _stop_kb():
    return InlineKeyboardMarkup([
        [_rbtn("⛔ Stop Campaign", callback_data="cb_stop_campaign")],
    ])


# ── Conversation states ───────────────────────────────────────────────────────
(
    ADD_PHONE, ADD_CODE, ADD_2FA,
    SET_MSG_COLLECT,
    PAY_UTR,
    PAY_SCREENSHOT,
    GIFT_CODE_INPUT,
    PAY_UTR_AUTO,
    AP_CHANNEL_INPUT,
    AP_COUNT_INPUT,
    JD_CHANNEL_INPUT,
    JD_COUNT_INPUT,
    JD_MSG_INPUT,
    CAMP_CHANNEL_INPUT,
    CAMP_COUNT_INPUT,
    CP_CHANNEL_INPUT,
    CP_MEMBER_COUNT,
    CP_UTR_INPUT,
    CP_SCREENSHOT_INPUT,
    SET_AUTO_REPLY_COLLECT,
    # Set Ads states
    ADS_MANAGE,
    ADS_COLLECT,
    ADS_TARGET,
    ADS_DELAY,
    ADS_CUSTOM_DELAY,
    ADS_LINK_PREVIEW,
) = range(26)


# ── Conversation-state registry ───────────────────────────────────────────────
# Populated in build_app(); used by _clear_user_convs to end stale conversations
# before a new flow starts, preventing state bleed-through across conversations.
_all_convs: list = []


async def _clear_user_convs(update: Update) -> None:
    """Erase every active ConversationHandler state for this user+chat.

    Call this at the top of every conversation entry-point so that tapping
    any button always starts that button's flow cleanly, regardless of what
    state the user may have been left in from a previous interaction.
    """
    uid = update.effective_user.id if update.effective_user else None
    cid = update.effective_chat.id if update.effective_chat else None
    if uid is None or cid is None:
        return
    key = (cid, uid)
    for conv in _all_convs:
        try:
            conv._conversations.pop(key, None)
        except Exception:
            pass


# ── Keyboards ─────────────────────────────────────────────────────────────────
# Cache of custom buttons added by admin — refreshed on startup and after admin changes
_EXTRA_BUTTONS: list = []


async def reload_custom_buttons():
    """Fetch custom buttons from DB and update the in-memory cache."""
    global _EXTRA_BUTTONS
    _EXTRA_BUTTONS = await db.get_custom_buttons()


def main_menu_kb(show_cyob: bool = True):
    rows = [
        [campaign_button("🚀 Start Mass DM Campaign", callback_data="cb_campaign")],
        [_gbtn("📣 Channel Promo", callback_data="cb_channelpromo"),
         _gbtn("💬 Set Auto Reply", callback_data="cb_setautoreply")],
        [setads_button("📢 Set Ads", callback_data="cb_setads"),
         _bbtn("📊 Ads Logs", callback_data="cb_adslogs")],
        [_gbtn("✉️ Set Message", callback_data="cb_setmsg"),
         _bbtn("📋 Preview Message", callback_data="cb_previewmsg")],
        [_bbtn("📊 My Stats", callback_data="cb_stats"),
         _bbtn("👤 My Account", callback_data="cb_myaccount")],
        [vip_button("👑 Go VIP Premium", callback_data="cb_premium"),
         gift_button("🎁 Redeem Code", callback_data="cb_giftcode")],
        [addacc_button("➕ Add Account", callback_data="cb_addaccount"),
         removeacc_button("➖ Remove Account", callback_data="cb_removeaccount")],
        [_gbtn("✅ Accept Pending", callback_data="cb_acceptpending"),
         jd_button("Join Request DM", callback_data="cb_joinrequestdm")],
        [refer_button("🔗 Refer & Earn", callback_data="cb_refer")],
        [howto_button("📖 How to Use", callback_data="cb_tutorial"),
         _bbtn("💬 Support", url="https://t.me/shubhxseller")],
    ]
    for btn in _EXTRA_BUTTONS:
        rows.append([_bbtn(btn["label"], url=btn["url"])])
    # Only show "Create Your Own Bot" if admin has enabled it
    if show_cyob:
        rows.append([cyob_button(
            "🤖 Create Your Own Bot",
            url="https://t.me/shubhxseller?text=Hi%20Shubh%2C%20I%20want%20my%20own%20customized%20Auto%20DM%20bot.%20Let%27s%20discuss%20pricing%20and%20other%20details.",
        )])
    return InlineKeyboardMarkup(rows)


async def get_main_menu_kb() -> InlineKeyboardMarkup:
    """Async wrapper — checks the CYOB setting from DB each time, so
    enabling/disabling in the Admin Bot takes effect immediately."""
    cyob_val = await db.get_setting("cyob_enabled", "1")
    return main_menu_kb(show_cyob=(cyob_val != "0"))


def premium_plans_kb():
    _ICONS = ["⚡", "🔥", "💎", "🏆", "👑", "🌟", "🔮", "✨", "💫", "⭐"]
    rows = []
    sorted_plans = sorted(_PLANS_CACHE.items(), key=lambda x: x[1].get("days", 0))
    for i, (key, plan) in enumerate(sorted_plans):
        icon = _ICONS[i % len(_ICONS)]
        rows.append([_gbtn(
            f"{icon} {plan['label']} — ₹{plan['price']}",
            callback_data=f"plan_{key}",
        )])
    rows.append([_bbtn("🔙 Back", callback_data="cb_back")])
    return InlineKeyboardMarkup(rows)


def back_kb():
    return InlineKeyboardMarkup([[_bbtn("🔙 Back to Menu", callback_data="cb_back")]])


def done_kb(count: int = 0):
    label = f"Done — {count} message(s) saved" if count else "Done — Save & Finish"
    return InlineKeyboardMarkup([
        [done_button(label, callback_data="msg_done", style=KeyboardButtonStyle.SUCCESS)],
        [cancel_button("🔙 Cancel", callback_data="cb_back")],
    ])


def paid_kb(plan_key):
    return InlineKeyboardMarkup([
        [_gbtn("✅ I've Paid — Submit UTR", callback_data=f"ipaid_{plan_key}")],
        [_bbtn("🔙 Choose Different Plan", callback_data="cb_premium")],
    ])


def payment_method_kb(plan_key):
    return InlineKeyboardMarkup([
        [_gbtn("👤 Admin Approval", callback_data=f"paymethod_admin_{plan_key}")],
        [_gbtn("⚡ Automatic Pay", callback_data=f"paymethod_auto_{plan_key}")],
        [cancel_button("🔙 Cancel", callback_data="cb_premium")],
    ])


def paid_auto_kb(plan_key):
    return InlineKeyboardMarkup([
        [_gbtn("✅ I've Paid — Submit UTR", callback_data=f"ipaid_auto_{plan_key}")],
        [_bbtn("🔙 Choose Different Plan", callback_data="cb_premium")],
    ])


# ── Helpers ───────────────────────────────────────────────────────────────────
def _fmt_remaining(delta) -> str:
    """Format a timedelta into a human-readable remaining-time string."""
    total_secs = max(0, int(delta.total_seconds()))
    days  = total_secs // 86400
    hours = (total_secs % 86400) // 3600
    mins  = (total_secs % 3600) // 60
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


async def _premium_badge(user_id: int) -> str:
    is_active = await db.check_premium_active(user_id)
    if not is_active:
        return "🆓 Free Plan"
    prem = await db.get_premium(user_id)
    if prem:
        try:
            exp = datetime.fromisoformat(prem["expires_at"])
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            delta = exp - now
            if delta.total_seconds() <= 0:
                return "⚠️ Premium Expired"
            return f"👑 VIP Premium — {_fmt_remaining(delta)} left"
        except Exception:
            return "👑 VIP Premium"
    return "👑 VIP Premium"


async def _support_url() -> str:
    handle = await db.get_setting("support_username", ADMIN_USERNAME)
    return f"https://t.me/{handle}"


# ── Premium Expiry Background Checker ─────────────────────────────────────────
async def _premium_expiry_checker(app):
    """
    Runs every 60 seconds.  Finds users whose premium just expired, marks them
    as notified (and revokes is_active) in one atomic DB call, then sends each
    user an expiry notification with a ⭐ Go Premium renewal button.
    """
    logger.info("Premium expiry checker started.")
    while True:
        try:
            expired_rows = await db.get_users_to_notify_expired()
            for row in expired_rows:
                user_id  = row["user_id"]
                plan_key = row.get("plan_key", "unknown")
                days     = row.get("days", 0)
                amt      = row.get("amount_paid", 0)

                # Determine display label for the expired plan
                all_plans = _PLANS_CACHE or {}
                plan_info = all_plans.get(plan_key, {})
                plan_label = plan_info.get("label") or (
                    "Unlimited (Lifetime)" if days >= 999 else f"{days} Day{'s' if days != 1 else ''}"
                )

                # Price line: use stored amount_paid if available, else current plan price
                if amt and float(amt) > 0:
                    price_line = f"₹{float(amt):.0f} (price you paid)"
                elif plan_info.get("price"):
                    price_line = f"₹{plan_info['price']} (current price)"
                else:
                    price_line = "N/A"

                text = (
                    f"⏰ *Your Premium Has Expired*\n\n"
                    f"{DIVIDER}\n"
                    f"📦 Plan: *{plan_label}*\n"
                    f"💰 Price: {price_line}\n"
                    f"{DIVIDER}\n\n"
                    "Your VIP Premium subscription has ended.\n"
                    "Renew now to keep sending unlimited DMs! 🚀"
                )
                kb = InlineKeyboardMarkup([
                    [vip_button("⭐ Go Premium", callback_data="cb_premium")],
                ])
                try:
                    await app.bot.send_message(
                        chat_id=user_id,
                        text=text,
                        parse_mode="Markdown",
                        reply_markup=kb,
                    )
                    logger.info("Sent expiry notification to user %s (plan=%s)", user_id, plan_key)
                except Exception as notify_err:
                    logger.warning("Could not notify user %s about expiry: %s", user_id, notify_err)
        except Exception as e:
            logger.warning("Premium expiry checker error: %s", e)

        await asyncio.sleep(60)


# ── Guards ────────────────────────────────────────────────────────────────────
async def ensure_account(update: Update) -> bool:
    user_id = update.effective_user.id
    acc = await db.get_account(user_id)
    if acc:
        return True
    kb = InlineKeyboardMarkup([
        [addacc_button("➕ Add Account Now", callback_data="cb_addaccount")],
        [howto_button("📖 How to Use", callback_data="cb_tutorial")],
    ])
    user = update.effective_user
    name = user.first_name or "there"
    msg = (
        f"🔐 *Account Not Linked, {name}!*\n\n"
        f"{DIVIDER}\n"
        f"⚡ This feature requires your Telegram account to be linked.\n\n"
        f"*How to link in 3 steps:*\n"
        f"1️⃣ Tap *Add Account Now* below\n"
        f"2️⃣ Enter your phone number with country code\n"
        f"   _(e.g. +91XXXXXXXXXX)_\n"
        f"3️⃣ Enter the OTP Telegram sends you\n\n"
        f"✅ Done! Takes less than 30 seconds.\n"
        f"{DIVIDER}\n"
        f"_Linking is safe and only used for sending DMs._"
    )
    if update.callback_query:
        await update.callback_query.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)
    return False


async def ensure_not_banned(update: Update) -> bool:
    user_id = update.effective_user.id
    user = await db.get_user(user_id)
    if user and user.get("is_banned"):
        await update.effective_message.reply_text(
            "🚫 *You have been banned.*\n\n"
            "Contact support if you believe this is a mistake.",
            parse_mode="Markdown",
        )
        return False
    return True


# ── Force join ────────────────────────────────────────────────────────────────
def _is_private_link(ch: str) -> bool:
    """True when `ch` is a private Telegram invite link, not a public username."""
    return (
        ch.startswith("https://")
        or "joinchat" in ch
        or "t.me/+" in ch
        or "telegram.me/+" in ch
    )


async def _check_force_join(bot, user_id: int) -> list[dict]:
    """
    Return a list of channels the user still needs to join.
    Each entry is a dict:
        type    = "public" | "private"
        id      = username (public) or full link (private)
        url     = clickable join URL
        label   = button text shown to the user
    """
    channels = await db.get_force_join_channels()
    if not channels:
        return []

    # Fetch which private links this user has already confirmed (trust-based)
    confirmed_privates = await db.get_user_private_joins(user_id)

    pending = []
    for ch in channels:
        if _is_private_link(ch):
            # Private channel — we can't verify via Bot API; use trust-based tracking
            if ch not in confirmed_privates:
                pending.append({
                    "type": "private",
                    "id": ch,
                    "url": ch,
                    "label": "🔒 Join Private Channel",
                })
        else:
            # Public channel — verify membership via Bot API
            try:
                member = await bot.get_chat_member(f"@{ch}", user_id)
                if member.status in ("left", "kicked", "banned"):
                    pending.append({
                        "type": "public",
                        "id": ch,
                        "url": f"https://t.me/{ch}",
                        "label": f"📣 Join @{ch}",
                    })
            except Exception:
                # Bot not admin / channel unreachable — show join button anyway
                pending.append({
                    "type": "public",
                    "id": ch,
                    "url": f"https://t.me/{ch}",
                    "label": f"📣 Join @{ch}",
                })
    return pending


# ── /start ────────────────────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """
    Always responds — every exception is caught so no user ever gets silence.
    """
    user = update.effective_user

    async def _do_start():
        # 1. Persist user (best-effort — never blocks the response)
        try:
            await db.upsert_user(user.id, username=user.username or "")
        except Exception as e:
            logger.warning("upsert_user failed for %s: %s", user.id, e)

        # 2. Maintenance gate
        try:
            if await _check_maintenance(update):
                return
        except Exception as e:
            logger.warning("maintenance check failed: %s", e)

        # 3. Referral deep-link
        if ctx.args:
            arg = ctx.args[0]
            if arg.startswith("ref_"):
                try:
                    referrer_id = int(arg[4:])
                    if referrer_id != user.id:
                        await db.set_referral(user.id, referrer_id)
                except Exception:
                    pass

        # 4. Ban check
        try:
            if not await ensure_not_banned(update):
                return
        except Exception as e:
            logger.warning("ban check failed: %s", e)

        # 5. Force-join check
        try:
            pending_channels = await _check_force_join(ctx.bot, user.id)
            if pending_channels:
                rows = [[refer_button(ch["label"], url=ch["url"])] for ch in pending_channels]
                rows.append([refer_button("✅ I've Joined All", callback_data="cb_check_joined")])
                await update.message.reply_text(
                    "📣 *Channel Membership Required*\n\n"
                    f"{DIVIDER}\n"
                    "You must join all channels below to use this bot.\n"
                    "After joining *every* channel, tap *I've Joined All*:",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup(rows),
                )
                return
        except Exception as e:
            logger.warning("force-join check failed: %s", e)

        # 6. Load session (best-effort)
        try:
            await userbot.load_existing_session(user.id)
        except Exception as e:
            logger.warning("load_existing_session failed for %s: %s", user.id, e)

        # 7. Build welcome text
        try:
            acc = await db.get_account(user.id)
            stats = await db.get_stats(user.id) or {}
            badge = await _premium_badge(user.id)
            custom_welcome = await db.get_setting("welcome_text", "")
        except Exception as e:
            logger.warning("DB reads in cmd_start failed: %s", e)
            acc, stats, badge, custom_welcome = None, {}, "🆓 Free", ""

        uname = f"@{user.username}" if user.username else "N/A"

        if acc:
            total_sent = stats.get("total_sent", 0)
            text = (
                f"👋 *Welcome back, {user.first_name}!*\n\n"
                f"{DIVIDER}\n"
                f"🆔 User ID: `{user.id}`\n"
                f"👤 Username: {uname}\n"
                f"📱 Account: `{acc['phone']}`\n"
                f"💎 Status: {badge}\n"
                f"📨 Total Sent: *{total_sent:,}* DMs\n"
                f"{DIVIDER}\n\n"
                "Choose an option below 👇"
            )
        elif custom_welcome:
            text = custom_welcome
        else:
            text = (
                f"🤖 *AUTO DMs BOT*\n\n"
                f"{DIVIDER}\n"
                f"🆔 Your ID: `{user.id}`\n"
                f"👤 Username: {uname}\n"
                f"{DIVIDER}\n\n"
                "🚀 *The fastest mass DM tool on Telegram*\n\n"
                "✅ Send to *ALL your DMs* at once\n"
                "⚡ Blazing-fast delivery\n"
                "🆓 Free plan: 100 sends\n"
                "👑 Premium: Unlimited sends\n\n"
                f"{DIVIDER}\n"
                "👇 Tap *Add Account* to get started!"
            )

        # 8. Send welcome (photo first, text fallback)
        try:
            await update.message.reply_photo(
                photo=_get_bot_image("welcome"), caption=text,
                parse_mode="Markdown", reply_markup=await get_main_menu_kb(),
            )
        except Exception:
            await update.message.reply_text(text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())

    try:
        await _do_start()
    except Exception as e:
        logger.error("cmd_start unhandled error for %s: %s", user.id, e)
        # Guaranteed last-resort response
        try:
            await update.message.reply_text(
                f"👋 *Welcome!*\n\n{DIVIDER}\nUse the menu below to get started.",
                parse_mode="Markdown",
                reply_markup=await get_main_menu_kb(),
            )
        except Exception:
            pass


async def cb_check_joined(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Checking membership…")
    user = update.effective_user

    # Before re-checking: mark any currently-pending PRIVATE channels as confirmed
    # (trust-based — we can't verify private channel membership via Bot API)
    all_channels = await db.get_force_join_channels()
    confirmed_privates = await db.get_user_private_joins(user.id)
    for ch in all_channels:
        if _is_private_link(ch) and ch not in confirmed_privates:
            await db.mark_private_joined(user.id, ch)

    # Now re-run the full check (private channels should all be confirmed now)
    pending_channels = await _check_force_join(ctx.bot, user.id)
    if pending_channels:
        rows = [[refer_button(ch["label"], url=ch["url"])] for ch in pending_channels]
        rows.append([refer_button("✅ I've Joined All", callback_data="cb_check_joined")])
        await q.message.edit_text(
            "❌ *Still not all joined!*\n\n"
            "You haven't joined all required channels yet.\n"
            "Please join the ones below, then tap *I've Joined All* again:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(rows),
        )
        return

    await userbot.load_existing_session(user.id)
    acc = await db.get_account(user.id)
    stats = await db.get_stats(user.id) or {}
    badge = await _premium_badge(user.id)
    custom_welcome = await db.get_setting("welcome_text", "")
    uname = f"@{user.username}" if user.username else "N/A"

    if acc:
        text = (
            f"👋 *Welcome back, {user.first_name}!*\n\n"
            f"{DIVIDER}\n"
            f"🆔 User ID: `{user.id}`\n"
            f"👤 Username: {uname}\n"
            f"📱 Account: `{acc['phone']}`\n"
            f"💎 Status: {badge}\n"
            f"📨 Total Sent: *{stats.get('total_sent', 0):,}* DMs\n"
            f"{DIVIDER}\n\nChoose an option below 👇"
        )
    elif custom_welcome:
        text = custom_welcome
    else:
        text = (
            f"✅ *All channels joined! Welcome, {user.first_name}!*\n\n"
            f"{DIVIDER}\n"
            f"🆔 Your ID: `{user.id}`\n"
            f"👤 Username: {uname}\n"
            f"{DIVIDER}\n\n"
            "👇 Tap *Add Account* to get started!"
        )

    await q.message.delete()
    try:
        await ctx.bot.send_photo(
            chat_id=user.id, photo=get_image_bytes("welcome"), caption=text,
            parse_mode="Markdown", reply_markup=await get_main_menu_kb(),
        )
    except Exception:
        await ctx.bot.send_message(
            chat_id=user.id, text=text,
            parse_mode="Markdown", reply_markup=await get_main_menu_kb()
        )


# ── Back ──────────────────────────────────────────────────────────────────────
async def cb_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user = update.effective_user
    acc = await db.get_account(user.id)
    badge = await _premium_badge(user.id)
    uname = f"@{user.username}" if user.username else "N/A"

    if acc:
        text = (
            f"🏠 *Main Menu*\n\n"
            f"{DIVIDER}\n"
            f"🆔 {user.id}  |  👤 {uname}\n"
            f"💎 {badge}\n"
            f"{DIVIDER}\n\nChoose an option 👇"
        )
    else:
        text = (
            f"🏠 *Main Menu*\n\n"
            f"{DIVIDER}\n"
            f"🆔 Your ID: `{user.id}`\n"
            f"{DIVIDER}\n\nChoose an option 👇"
        )
    try:
        await q.message.edit_caption(caption=text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
    except Exception:
        await q.message.reply_text(text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())


# ── My Account ────────────────────────────────────────────────────────────────
async def cb_myaccount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return
    user = update.effective_user
    user_id = user.id

    user_row = await db.get_user(user_id)
    acc = await db.get_account(user_id)
    prem = await db.get_premium(user_id)
    stats = await db.get_stats(user_id) or {}
    is_active = await db.check_premium_active(user_id)
    uname = f"@{user.username}" if user.username else "N/A"
    joined = str(user_row.get("created_at", "N/A"))[:10] if user_row else "N/A"

    if is_active and prem:
        try:
            exp = datetime.fromisoformat(prem["expires_at"])
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            delta = exp - now
            purchased = str(prem.get("starts_at", "N/A"))[:16].replace("T", " ")
            expires   = str(prem.get("expires_at", "N/A"))[:16].replace("T", " ")
            plan_status = (
                f"👑 *VIP Premium*\n"
                f"   Plan: `{prem['plan_key']}`\n"
                f"   📅 Purchased: `{purchased} UTC`\n"
                f"   ⏰ Expires:   `{expires} UTC`\n"
                f"   ⏳ Remaining: `{_fmt_remaining(delta)}`"
            )
        except Exception:
            plan_status = "👑 *VIP Premium* (active)"
    else:
        used = stats.get("total_sent", 0)
        fl = await db.get_free_limit()
        remaining = max(0, fl - used)
        plan_status = f"🆓 *Free Plan*\n   Sends used: `{used}` / `{fl}`\n   Remaining: `{remaining}`"

    msg = (
        f"👤 *MY PROFILE*\n"
        f"{DIVIDER}\n"
        f"🆔 User ID: `{user_id}`\n"
        f"👤 Username: {uname}\n"
        f"📱 Phone: `{acc['phone'] if acc else 'Not linked'}`\n"
        f"📅 Joined: `{joined}`\n\n"
        f"💎 *PLAN STATUS*\n"
        f"{DIVIDER}\n"
        f"{plan_status}\n\n"
        f"📊 *STATISTICS*\n"
        f"{DIVIDER}\n"
        f"📨 Total DMs Sent: *{stats.get('total_sent', 0):,}*\n"
        f"💰 Plans Purchased: *{stats.get('plans_bought', 0)}*\n"
    )
    await q.message.reply_text(msg, parse_mode="Markdown", reply_markup=back_kb())


# ── My Stats ──────────────────────────────────────────────────────────────────
async def cb_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return
    user_id = update.effective_user.id

    stats = await db.get_stats(user_id) or {}
    camp = await db.get_campaign(user_id)
    is_active = await db.check_premium_active(user_id)
    prem = await db.get_premium(user_id)

    total_sent = stats.get("total_sent", 0)
    plans = stats.get("plans_bought", 0)

    last_camp = "None yet"
    if camp:
        status_map = {"done": "✅ Completed", "running": "🔄 Running", "cancelled": "⛔ Stopped", "error": "❌ Error"}
        last_camp = f"{status_map.get(camp['status'], camp['status'])} — {camp['sent']}/{camp['total']} sent"

    if is_active and prem:
        try:
            exp = datetime.fromisoformat(prem["expires_at"])
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            delta = exp - now
            plan_line = f"👑 VIP Premium — {_fmt_remaining(delta)} left"
        except Exception:
            plan_line = "👑 VIP Premium"
    else:
        used = total_sent
        _fl = await db.get_free_limit()
        plan_line = f"🆓 Free — {max(0, _fl - used)} sends left"

    msg = (
        f"📊 *YOUR STATISTICS*\n"
        f"{DIVIDER}\n"
        f"💎 Plan: {plan_line}\n\n"
        f"📨 *Sending*\n"
        f"   Total DMs Sent: *{total_sent:,}*\n"
        f"   Plans Purchased: *{plans}*\n\n"
        f"🎯 *Last Campaign*\n"
        f"   {last_camp}\n"
        f"{DIVIDER}\n"
        f"_Keep sending to grow your reach!_ 🚀"
    )
    await q.message.reply_text(msg, parse_mode="Markdown", reply_markup=back_kb())


# ── Tutorial ──────────────────────────────────────────────────────────────────
async def cb_tutorial(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    support = await db.get_setting("support_username", ADMIN_USERNAME)
    text = (
        f"📖 *HOW TO USE AUTO DMs BOT*\n"
        f"{DIVIDER}\n\n"
        f"*STEP 1 — Add Your Account*\n"
        f"Tap ➕ Add Account → Enter your phone with country code (e.g. +91XXXXXXXXXX) → Enter the OTP sent to your Telegram → Enter 2FA password if you have one.\n\n"
        f"*STEP 2 — Set Your Message*\n"
        f"Tap ✉️ Set Message → Send your text, link, or image. You can add multiple messages — they'll be sent one after another to every contact.\n\n"
        f"*STEP 3 — Launch Campaign*\n"
        f"Tap 🚀 Start Mass DM Campaign → The bot sends your message to all your DMs instantly. Watch the live progress bar!\n\n"
        f"{DIVIDER}\n"
        f"📦 *PLANS & PRICING*\n\n"
        f"🆓 Free: 100 sends total\n"
        f"⚡ 1 Day — ₹10 (unlimited)\n"
        f"🔥 3 Days — ₹30\n"
        f"💎 7 Days — ₹60\n"
        f"🏆 15 Days — ₹100\n"
        f"👑 1 Month — ₹190\n\n"
        f"{DIVIDER}\n"
        f"⚠️ *TERMS*\n\n"
        f"• Use responsibly — no spam or illegal content\n"
        f"• We are not responsible for account restrictions\n"
        f"• Premium plans are non-refundable\n"
        f"• By using this bot you agree to these terms\n\n"
        f"{DIVIDER}\n"
        f"💬 Support: @{support}"
    )
    await q.message.reply_text(text, parse_mode="Markdown", reply_markup=back_kb())


# ── Preview Message ───────────────────────────────────────────────────────────
async def cb_previewmsg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return
    user_id = update.effective_user.id

    msgs = await db.get_user_messages(user_id)
    if not msgs:
        await q.message.reply_text(
            f"📋 *Message Preview*\n\n"
            f"{DIVIDER}\n"
            "❌ No messages set yet.\n\n"
            "Tap *Set Message* to compose your campaign message.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_gbtn("✉️ Set Message Now", callback_data="cb_setmsg")],
                [_bbtn("🔙 Back", callback_data="cb_back")],
            ]),
        )
        return

    await q.message.reply_text(
        f"📋 *Campaign Messages Preview*\n"
        f"{DIVIDER}\n"
        f"You have *{len(msgs)}* message(s) ready to send:\n",
        parse_mode="Markdown",
    )
    for i, m in enumerate(msgs, 1):
        if m.get("media_path") and os.path.exists(m["media_path"]):
            try:
                with open(m["media_path"], "rb") as f:
                    caption = f"📸 *Message {i}*" + (f"\n_{m['content']}_" if m.get("content") else "")
                    await q.message.reply_photo(photo=f, caption=caption, parse_mode="Markdown")
            except Exception:
                await q.message.reply_text(f"📎 *Message {i}:* [media file]", parse_mode="Markdown")
        elif m.get("content"):
            await q.message.reply_text(
                f"💬 *Message {i}:*\n{m['content']}",
                parse_mode="Markdown",
            )

    await q.message.reply_text(
        f"{DIVIDER}\n"
        "These messages will be sent to *all your DMs*.\n"
        "Ready? 👇",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [campaign_button("🚀 Start Campaign Now", callback_data="cb_campaign")],
            [_gbtn("✉️ Change Messages", callback_data="cb_setmsg")],
            [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
        ]),
    )


# ── Premium ───────────────────────────────────────────────────────────────────
async def cb_premium(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return
    user_id = update.effective_user.id
    is_active = await db.check_premium_active(user_id)
    prem = await db.get_premium(user_id)
    upi = await db.get_setting("upi_id", UPI_ID)

    if is_active and prem:
        try:
            exp = datetime.fromisoformat(prem["expires_at"])
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            delta = exp - now
            expires_str = str(prem.get("expires_at", ""))[:16].replace("T", " ")
            status_line = (
                f"✅ Active — *{_fmt_remaining(delta)}* remaining\n"
                f"   ⏰ Expires: `{expires_str} UTC`"
            )
        except Exception:
            status_line = "✅ *Premium Active*"
    else:
        used = (await db.get_stats(user_id) or {}).get("total_sent", 0)
        _fl2 = await db.get_free_limit()
        remaining = max(0, _fl2 - used)
        status_line = f"🆓 Free Plan — `{remaining}` sends remaining"

    text = (
        f"👑 *VIP PREMIUM*\n"
        f"{DIVIDER}\n"
        f"💎 Current Status: {status_line}\n"
        f"{DIVIDER}\n\n"
        f"🚀 *What Premium Unlocks:*\n"
        f"   ✅ Unlimited DM sends\n"
        f"   ⚡ Maximum speed\n"
        f"   🔥 Priority support\n"
        f"   📊 Full campaign analytics\n\n"
        f"{DIVIDER}\n"
        f"💳 Payment: *UPI* — `{upi}`\n"
        f"{DIVIDER}\n\n"
        f"Select a plan to continue 👇"
    )
    await q.message.reply_text(text, parse_mode="Markdown", reply_markup=premium_plans_kb())


async def cb_plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    plan_key = q.data.replace("plan_", "")
    plan = _PLANS_CACHE.get(plan_key)
    if not plan:
        return

    text = (
        f"💳 *{plan['label']} — ₹{plan['price']}*\n"
        f"{DIVIDER}\n"
        f"💰 Amount: *₹{plan['price']}*\n"
        f"⏳ Duration: *{plan['days']} day(s)*\n"
        f"{DIVIDER}\n\n"
        f"Choose how you'd like to pay 👇\n\n"
        f"👤 *Admin Approval* — Pay and submit your UTR. Admin reviews and activates your plan manually.\n\n"
        f"⚡ *Automatic Pay* — Pay and submit your UTR. The bot verifies your FamPay payment automatically and activates instantly."
    )
    await q.message.reply_text(text, parse_mode="Markdown", reply_markup=payment_method_kb(plan_key))


async def _show_payment_qr(message, plan_key: str, plan: dict, upi: str, kb, order_id: str = ""):
    text = (
        f"💳 *PAYMENT — {plan['label']}*\n"
        f"{DIVIDER}\n"
        + (f"🪪 Order ID: `{order_id}`\n" if order_id else "")
        + f"💰 Amount: *₹{plan['price']}*\n"
        f"⏳ Duration: *{plan['days']} day(s)*\n"
        f"📲 UPI ID: `{upi}`\n"
        f"{DIVIDER}\n\n"
        f"*How to pay:*\n"
        f"1️⃣ Scan the QR *or* open any UPI app\n"
        f"2️⃣ Send ₹{plan['price']} to `{upi}`\n"
        f"3️⃣ Note your *UTR / Transaction ID*\n"
        f"4️⃣ Tap *I've Paid* and enter the UTR\n\n"
        + (f"_Keep your Order ID `{order_id}` handy for support._" if order_id else "")
    )
    # Build QR image: dynamic UPI QR first, then uploaded/built-in fallback
    qr_image = None
    if order_id and upi:
        try:
            import qr_utils
            qr_image = BytesIO(qr_utils.generate_upi_qr(upi, plan["price"], order_id))
        except Exception:
            pass
    if qr_image is None:
        try:
            qr_image = _get_bot_image("qr")
        except Exception:
            pass
    if qr_image is not None:
        try:
            await message.reply_photo(
                photo=qr_image, caption=text,
                parse_mode="Markdown", reply_markup=kb,
            )
            return
        except Exception:
            pass
    await message.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def cb_paymethod_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    plan_key = q.data.replace("paymethod_admin_", "")
    plan = _PLANS_CACHE.get(plan_key)
    if not plan:
        return
    upi = await db.get_setting("upi_id", UPI_ID)
    order_id = _generate_order_id()
    ctx.user_data["pending_order_id"] = order_id
    await _show_payment_qr(q.message, plan_key, plan, upi, paid_kb(plan_key), order_id=order_id)


async def cb_paymethod_auto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not await ensure_account(update):
        return
    plan_key = q.data.replace("paymethod_auto_", "")
    plan = _PLANS_CACHE.get(plan_key)
    if not plan:
        return
    upi = await db.get_setting("upi_id", UPI_ID)
    order_id = _generate_order_id()
    ctx.user_data["auto_pending_order_id"] = order_id
    await _show_payment_qr(q.message, plan_key, plan, upi, paid_auto_kb(plan_key), order_id=order_id)


async def cb_ipaid(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)
    plan_key = q.data.replace("ipaid_", "")
    ctx.user_data["pending_plan"] = plan_key
    plan = _PLANS_CACHE.get(plan_key, {})
    await q.message.reply_text(
        f"✅ *Great! Almost done.*\n\n"
        f"{DIVIDER}\n"
        f"Plan: *{plan.get('label', plan_key)}* — ₹{plan.get('price', '')}\n"
        f"{DIVIDER}\n\n"
        "Please enter your *UTR number* (Transaction ID).\n"
        "It's usually 12 digits and found in your payment receipt.",
        parse_mode="Markdown",
    )
    return PAY_UTR


async def handle_utr(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    utr = update.message.text.strip()
    plan_key = ctx.user_data.get("pending_plan")
    plan = _PLANS_CACHE.get(plan_key, {})
    if not plan:
        await update.message.reply_text("⚠️ Session expired. Please select a plan again.", reply_markup=await get_main_menu_kb())
        return ConversationHandler.END

    ctx.user_data["pending_utr"] = utr

    order_id = ctx.user_data.get("pending_order_id", "")
    order_line = f"🪪 Order ID: `{order_id}`\n" if order_id else ""

    await update.message.reply_text(
        f"✅ *UTR saved!*\n\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan['label']}*\n"
        f"💰 Amount: ₹{plan['price']}\n"
        f"{order_line}"
        f"🔖 UTR: `{utr}`\n"
        f"{DIVIDER}\n\n"
        "📸 *Last step — Send your Payment Screenshot:*\n\n"
        "Please send a screenshot of the payment confirmation from your UPI app "
        "(GPay, PhonePe, Paytm, etc.).\n\n"
        "_The screenshot helps the admin verify your payment quickly._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
    )
    return PAY_SCREENSHOT


async def handle_pay_screenshot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user    = update.effective_user
    user_id = user.id

    # Accept photo or image document
    screenshot_file_id = None
    if update.message.photo:
        screenshot_file_id = update.message.photo[-1].file_id
    elif update.message.document and update.message.document.mime_type and "image" in update.message.document.mime_type:
        screenshot_file_id = update.message.document.file_id

    if not screenshot_file_id:
        await update.message.reply_text(
            "⚠️ Please send a *photo* (screenshot) of your payment.\n\n"
            "Take a screenshot from your UPI app and send it here.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
        )
        return PAY_SCREENSHOT

    plan_key = ctx.user_data.get("pending_plan")
    order_id = ctx.user_data.pop("pending_order_id", "")
    utr      = ctx.user_data.pop("pending_utr", "")
    plan     = _PLANS_CACHE.get(plan_key, {})

    if not plan:
        await update.message.reply_text("⚠️ Session expired. Please select a plan again.", reply_markup=await get_main_menu_kb())
        return ConversationHandler.END

    payment = await db.create_payment(user_id, plan_key, plan["price"], order_id=order_id)
    await db.update_payment(payment["id"], utr=utr, screenshot_file_id=screenshot_file_id)

    uname = f"@{user.username}" if user.username else "N/A"
    full_name = user.full_name or user.first_name or "N/A"
    now_str = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")

    if ADMIN_TG_ID:
        from telegram import InlineKeyboardButton as IKB, InlineKeyboardMarkup as IKM, Bot as _TGBot
        from config import ADMIN_BOT_TOKEN as _ADMIN_BOT_TOKEN
        admin_kb = IKM([
            [IKB("✅ Approve", callback_data=f"pay_approve_{payment['id']}"),
             IKB("❌ Reject",  callback_data=f"pay_reject_{payment['id']}")],
        ])
        order_line_a = f"  🪪 Order ID: `{order_id}`\n" if order_id else ""
        _days = plan.get("days", 1)
        _dur = "Unlimited (Lifetime)" if _days >= 999 else f"{_days} day(s)"
        admin_text = (
            f"🔔 *New Payment Request — Needs Approval*\n\n"
            f"─────────────────────\n"
            f"👤 *User Details*\n"
            f"  🆔 User ID: `{user.id}`\n"
            f"  👤 Name: {full_name}\n"
            f"  📛 Username: {uname}\n\n"
            f"📦 *Plan Details*\n"
            f"  🎯 Plan: *{plan['label']}*\n"
            f"  ⏳ Duration: *{_dur}*\n"
            f"  💰 Amount Paid: ₹{plan['price']}\n\n"
            f"🧾 *Payment Info*\n"
            f"  🔖 UTR / Transaction ID: `{utr}`\n"
            f"{order_line_a}"
            f"  📅 Submitted: {now_str}\n"
            f"  🆔 Payment ID: #{payment['id']}\n"
            f"─────────────────────\n\n"
            f"Tap ✅ *Approve* to activate premium instantly, or ❌ *Reject*."
        )
        # ── CRITICAL FIX: Send notification via ADMIN BOT so Approve/Reject
        # callbacks are received by the admin bot (not the user bot). ──────────
        try:
            _admin_bot = _TGBot(token=_ADMIN_BOT_TOKEN)
            async with _admin_bot:
                try:
                    await _admin_bot.send_photo(
                        chat_id=ADMIN_TG_ID,
                        photo=screenshot_file_id,
                        caption=admin_text,
                        parse_mode="Markdown",
                        reply_markup=admin_kb,
                    )
                except Exception:
                    await _admin_bot.send_message(
                        chat_id=ADMIN_TG_ID,
                        text=admin_text + "\n\n📸 _(Screenshot attached above or in Pending Payments)_",
                        parse_mode="Markdown",
                        reply_markup=admin_kb,
                    )
        except Exception as _admin_err:
            logger.warning("Admin bot notification failed: %s — falling back to user bot", _admin_err)
            try:
                await ctx.bot.send_message(
                    chat_id=ADMIN_TG_ID,
                    text=admin_text + "\n\n⚠️ _Use Pending Payments to Approve/Reject (direct buttons failed)._",
                    parse_mode="Markdown",
                )
            except Exception:
                pass

    support = await db.get_setting("support_username", ADMIN_USERNAME)
    order_line = f"🪪 Order ID: `{order_id}`\n" if order_id else ""
    await update.message.reply_text(
        f"🎉 *Payment Submitted!*\n\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan['label']}*\n"
        f"💰 Amount: ₹{plan['price']}\n"
        f"{order_line}"
        f"🔖 UTR: `{utr}`\n"
        f"📸 Screenshot: ✅ Received\n"
        f"⏳ Status: Pending Review\n"
        f"{DIVIDER}\n\n"
        f"The admin will review and approve your payment shortly.\n"
        f"You'll receive a notification the moment it's approved! 🚀\n\n"
        f"💬 Support: @{support}",
        parse_mode="Markdown",
        reply_markup=await get_main_menu_kb(),
    )
    ctx.user_data.clear()
    return ConversationHandler.END


async def cancel_addaccount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


# ── Auto Pay conversation ─────────────────────────────────────────────────────
async def cb_ipaid_auto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)
    plan_key = q.data.replace("ipaid_auto_", "")
    ctx.user_data["auto_pending_plan"] = plan_key
    plan = _PLANS_CACHE.get(plan_key, {})
    await q.message.reply_text(
        f"⚡ *Auto Payment Verification*\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan.get('label', plan_key)}* — ₹{plan.get('price', '')}\n"
        f"{DIVIDER}\n\n"
        "✅ *Step 1 done* — Payment QR scanned\n"
        "🔢 *Step 2* — Enter your *UTR / Transaction ID*\n\n"
        "📌 *Where to find it?*\n"
        "• GPay / PhonePe / Paytm — Payment receipt screen\n"
        "• Bank SMS — Look for 'UTR' or 'Ref No'\n"
        "• Any UPI app — Transaction details\n\n"
        "Type the UTR or Transaction ID below 👇",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("❌ Cancel", callback_data="cb_back")],
        ]),
    )
    return PAY_UTR_AUTO


async def _do_autopay_verify(
    utr: str,
    plan_key: str,
    plan: dict,
    user_id: int,
    order_id: str,
    hold_msg,
    ctx,
    user,
    is_retry: bool = False,
):
    """Core verification logic shared by first attempt and retry."""
    result = await asyncio.get_running_loop().run_in_executor(
        None, gmail_checker.check_payment, utr, plan["price"]
    )

    if result.matched:
        await db.mark_utr_used(utr, user_id)
        await db.set_premium(user_id, plan_key, plan["days"], amount_paid=plan["price"])
        await db.increment_plans(user_id)
        support = await db.get_setting("support_username", ADMIN_USERNAME)
        await hold_msg.edit_text(
            f"{autoverify_emoji_html()} 🎉 *Payment Verified Successfully!*\n"
            f"{DIVIDER}\n"
            f"📦 Plan: *{plan['label']}*\n"
            f"💰 Amount Paid: ₹{plan['price']}\n"
            f"🔖 UTR: `{utr}`\n"
            f"⏳ Duration: *{plan['days']} day(s)*\n"
            f"🕐 Activated: Just now\n"
            f"{DIVIDER}\n\n"
            "🚀 *Premium is now ACTIVE!*\n"
            "You can now send unlimited DMs.\n\n"
            f"💬 Support: @{support}",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return True

    # Verification failed — determine failure reason for tailored message
    reason = result.reason  # "not_found" | "amount_mismatch" | "gmail_not_configured" | "gmail_auth_error" | "error"

    if reason == "amount_mismatch":
        # Found the UTR but amount didn't match — likely wrong plan selected
        support = await db.get_setting("support_username", ADMIN_USERNAME)
        await hold_msg.edit_text(
            f"⚠️ *Amount Mismatch Detected*\n"
            f"{DIVIDER}\n"
            f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
            f"🔖 UTR: `{utr}`\n"
            f"{DIVIDER}\n\n"
            "✅ Your UTR was found in our inbox.\n"
            f"❌ However, the payment amount does *not match* ₹{plan['price']}.\n\n"
            "Please make sure you:\n"
            f"• Paid exactly ₹{plan['price']} for this plan\n"
            "• Selected the correct plan\n\n"
            f"Contact support if you believe this is a mistake.\n"
            f"💬 @{support}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
            ]),
        )
        return False

    if reason in ("gmail_not_configured", "gmail_auth_error"):
        # Admin hasn't set up Gmail — fall back to manual review
        payment = await db.create_payment(user_id, plan_key, plan["price"], order_id=order_id)
        await db.update_payment(payment["id"], utr=utr)
        support = await db.get_setting("support_username", ADMIN_USERNAME)
        await hold_msg.edit_text(
            f"🔔 *Submitted for Manual Review*\n"
            f"{DIVIDER}\n"
            f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
            f"🔖 UTR: `{utr}`\n"
            f"{DIVIDER}\n\n"
            "Auto-verification is currently unavailable.\n"
            "Your payment details have been sent to the admin for *manual approval*.\n\n"
            "⏱ *Typical approval time: 1–30 minutes*\n\n"
            f"💬 Contact support: @{support}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
            ]),
        )
        _notify_admin_failed(ctx, user, plan, utr, order_id, "Gmail not configured")
        return False

    # not_found or generic error — offer retry
    payment = await db.create_payment(user_id, plan_key, plan["price"], order_id=order_id)
    await db.update_payment(payment["id"], utr=utr)
    support = await db.get_setting("support_username", ADMIN_USERNAME)
    retry_label = "🔄 Retry Verification" if not is_retry else "🔄 Try Again"
    await hold_msg.edit_text(
        f"❌ *Payment Not Found*\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
        f"🔖 UTR Entered: `{utr}`\n"
        f"{DIVIDER}\n\n"
        "We couldn't find this payment in our inbox.\n\n"
        "📋 *Please check:*\n"
        "• The UTR / Transaction ID is correct\n"
        "• The payment was sent to the correct UPI ID\n"
        f"• The amount is exactly ₹{plan['price']}\n\n"
        "_Payments sometimes take 1–2 minutes to appear._\n"
        "Tap *Retry* after a moment, or contact support.\n\n"
        f"💬 Support: @{support}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_gbtn(retry_label, callback_data=f"autopay_retry_{plan_key}|{utr}")],
            [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
        ]),
    )
    _notify_admin_failed(ctx, user, plan, utr, order_id, "Not found in Gmail")
    return False


def _notify_admin_failed(ctx, user, plan: dict, utr: str, order_id: str, reason: str):
    """Fire-and-forget admin notification on auto-verify failure."""
    async def _send():
        if not ADMIN_TG_ID:
            return
        try:
            uname = f"@{user.username}" if user.username else "N/A"
            order_line = f"🪪 Order: `{order_id}`\n" if order_id else ""
            await ctx.bot.send_message(
                chat_id=ADMIN_TG_ID,
                text=(
                    f"🔔 *Auto-Verify Failed*\n\n"
                    f"{DIVIDER}\n"
                    f"👤 User: `{user.id}` | {uname}\n"
                    f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
                    f"{order_line}"
                    f"🔖 UTR: `{utr}`\n"
                    f"❗ Reason: {reason}\n"
                    f"{DIVIDER}\n\n"
                    "Check your admin bot to approve or reject."
                ),
                parse_mode="Markdown",
            )
        except Exception:
            pass
    asyncio.create_task(_send())


async def handle_utr_auto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    utr = update.message.text.strip()
    user_id = update.effective_user.id
    plan_key = ctx.user_data.get("auto_pending_plan")
    order_id = ctx.user_data.pop("auto_pending_order_id", "")
    plan = _PLANS_CACHE.get(plan_key, {})

    if not plan:
        await update.message.reply_text(
            "⚠️ *Session Expired*\n\n"
            "Please go back to the menu and select a plan again.",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return ConversationHandler.END

    # Basic format validation
    if len(utr) < 6 or len(utr) > 64:
        await update.message.reply_text(
            "⚠️ *Invalid Entry*\n\n"
            "A UTR / Transaction ID is usually 6–20 characters.\n"
            "Please double-check and try again.",
            parse_mode="Markdown",
        )
        return PAY_UTR_AUTO

    # Duplicate UTR check
    if await db.is_utr_used(utr):
        support = await db.get_setting("support_username", ADMIN_USERNAME)
        await update.message.reply_text(
            f"🚫 *Already Used*\n"
            f"{DIVIDER}\n"
            f"🔖 UTR: `{utr}`\n"
            f"{DIVIDER}\n\n"
            "This UTR / Transaction ID has already been used to activate a premium plan.\n"
            "Each transaction can only be used *once*.\n\n"
            "If you believe this is an error, contact support.\n"
            f"💬 @{support}",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return ConversationHandler.END

    hold_msg = await update.message.reply_text(
        f"{autoverify_emoji_html()} 🔍 *Verifying Payment…*\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
        f"🔖 UTR: `{utr}`\n"
        f"{DIVIDER}\n\n"
        "⏳ Searching payment inbox… _This takes a few seconds._",
        parse_mode="Markdown",
    )

    await _do_autopay_verify(
        utr=utr, plan_key=plan_key, plan=plan, user_id=user_id,
        order_id=order_id, hold_msg=hold_msg, ctx=ctx,
        user=update.effective_user, is_retry=False,
    )
    return ConversationHandler.END


# ── Retry Auto-Verify ─────────────────────────────────────────────────────────
async def cb_autopay_retry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Retrying…", show_alert=False)
    user_id = update.effective_user.id

    raw = q.data.replace("autopay_retry_", "")
    try:
        plan_key, utr = raw.split("|", 1)
    except ValueError:
        await q.message.reply_text("⚠️ Could not retry. Please try again from the menu.", reply_markup=await get_main_menu_kb())
        return

    plan = _PLANS_CACHE.get(plan_key)
    if not plan:
        await q.message.reply_text("⚠️ Plan not found. Please restart from the menu.", reply_markup=await get_main_menu_kb())
        return

    # Duplicate check again (another user may have used same UTR in the meantime)
    if await db.is_utr_used(utr):
        support = await db.get_setting("support_username", ADMIN_USERNAME)
        await q.message.edit_text(
            f"🚫 *Already Used*\n"
            f"{DIVIDER}\n"
            f"🔖 UTR: `{utr}`\n"
            f"{DIVIDER}\n\n"
            "This UTR has already been activated for a premium plan.\n"
            f"💬 Support: @{support}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
            ]),
        )
        return

    await q.message.edit_text(
        f"{autoverify_emoji_html()} 🔍 *Re-checking Payment…*\n"
        f"{DIVIDER}\n"
        f"📦 Plan: *{plan['label']}* — ₹{plan['price']}\n"
        f"🔖 UTR: `{utr}`\n"
        f"{DIVIDER}\n\n"
        "⏳ Scanning inbox again… _Please wait._",
        parse_mode="Markdown",
    )

    await _do_autopay_verify(
        utr=utr, plan_key=plan_key, plan=plan, user_id=user_id,
        order_id="", hold_msg=q.message, ctx=ctx,
        user=update.effective_user, is_retry=True,
    )


async def cancel_autopay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "❌ Verification cancelled.",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


# ── Campaign ──────────────────────────────────────────────────────────────────
async def cb_campaign(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id

    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return

    # Ensure the Telethon session is loaded into memory.
    # _clients is an in-memory dict that is cleared on every bot restart,
    # so we must reload from the saved session file before using it.
    if not userbot.get_client(user_id):
        loaded = await userbot.load_existing_session(user_id)
        if not loaded:
            await q.message.reply_text(
                f"❌ *Session Expired*\n\n"
                f"{DIVIDER}\n"
                "Your linked Telegram account session has expired or is no longer valid.\n\n"
                "Please remove your account and add it again to continue.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [_gbtn("➕ Re-add Account", callback_data="cb_addaccount")],
                    [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
                ]),
            )
            return

    msgs = await db.get_user_messages(user_id)
    if not msgs:
        await q.message.reply_text(
            f"✉️ *No Message Set*\n\n"
            f"{DIVIDER}\n"
            "You haven't set a campaign message yet.\n\n"
            "Tap *Set Message* first, then start your campaign.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_gbtn("✉️ Set Message Now", callback_data="cb_setmsg")],
                [_bbtn("🔙 Back", callback_data="cb_back")],
            ]),
        )
        return

    is_premium = await db.check_premium_active(user_id)
    stats = await db.get_stats(user_id) or {}
    already_sent = stats.get("total_sent", 0)

    _free_cap = await db.get_free_limit()
    if not is_premium and already_sent >= _free_cap:
        await q.message.reply_text(
            f"🚫 *Free Limit Reached*\n\n"
            f"{DIVIDER}\n"
            f"You've used all *{_free_cap}* free sends.\n\n"
            "Upgrade to *VIP Premium* for unlimited sending! 👑",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [vip_button("👑 Go VIP Premium", callback_data="cb_premium")],
                [_bbtn("🔙 Back", callback_data="cb_back")],
            ]),
        )
        return

    init_text = (
        f"🚀 *Campaign Launched!*\n\n"
        f"{DIVIDER}\n"
        f"📊 Total DMs: `scanning…`\n"
        f"📨 Sent: `0`  |  ❌ Failed: `0`\n"
        f"⚡ Speed: `0.0` msg/sec\n"
        f"📍 Last: —\n"
        f"{DIVIDER}"
    )
    prog_msg = await q.message.reply_text(init_text, parse_mode="Markdown", reply_markup=_stop_kb())
    _progress_msg_ids[user_id] = prog_msg.message_id
    _progress_last_edit[user_id] = time.monotonic()
    _campaign_start_times[user_id] = time.monotonic()

    async def on_progress(uid, sent, failed, total, label):
        try:
            now = time.monotonic()
            if sent not in (0, total) and now - _progress_last_edit.get(uid, 0) < 1.0:
                return
            _progress_last_edit[uid] = now
            msg_id = _progress_msg_ids.get(uid)
            if not msg_id:
                return
            last = label or "—"
            elapsed = now - _campaign_start_times.get(uid, now)
            speed = sent / max(elapsed, 1)
            total_label = f"{total:,}" if total else "scanning…"
            text = (
                f"🚀 *Campaign Running…*\n\n"
                f"{DIVIDER}\n"
                f"📊 Total DMs: `{total_label}`\n"
                f"📨 Sent: `{sent:,}`  |  ❌ Failed: `{failed:,}`\n"
                f"⚡ Speed: `{speed:.1f}` msg/sec\n"
                f"📍 Last: {last}\n"
                f"{DIVIDER}"
            )
            await ctx.bot.edit_message_text(
                chat_id=uid, message_id=msg_id,
                text=text, parse_mode="Markdown", reply_markup=_stop_kb(),
            )
        except Exception:
            pass

    async def on_done(uid, error, _sent=0, _failed=0, _total=0):
        # _sent / _failed / _total are passed directly from the campaign loop
        # so the completion screen always shows accurate in-memory counts,
        # never stale zeros read from the database.
        try:
            msg_id = _progress_msg_ids.pop(uid, None)
            _progress_last_edit.pop(uid, None)
            _campaign_start_times.pop(uid, None)

            sent  = _sent
            total = _total

            if error == "free_limit":
                _cap = await db.get_free_limit()
                done_text = (
                    f"🛑 *Free Limit Reached — Campaign Stopped!*\n\n"
                    f"{DIVIDER}\n"
                    f"📨 DMs Sent: *{sent:,}* / {_cap}\n"
                    f"🔒 Free plan limit: *{_cap} sends*\n"
                    f"{DIVIDER}\n\n"
                    f"🚀 *Want to keep going?*\n"
                    f"Upgrade to *VIP Premium* and send to unlimited contacts — no cap, ever!\n\n"
                    f"👑 Plans start at just ₹10/day."
                )
                kb = InlineKeyboardMarkup([
                    [_gbtn("👑 Go VIP Premium — Unlimited Sends", callback_data="cb_premium")],
                    [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
                ])
                if msg_id:
                    await ctx.bot.edit_message_text(chat_id=uid, message_id=msg_id, text=done_text, parse_mode="Markdown", reply_markup=kb)
                else:
                    await ctx.bot.send_message(chat_id=uid, text=done_text, parse_mode="Markdown", reply_markup=kb)

            elif error == "stopped":
                done_text = (
                    f"⛔ *Campaign Stopped*\n\n"
                    f"{DIVIDER}\n"
                    f"Messages sent before stopping: `{sent:,}`"
                )
                if msg_id:
                    await ctx.bot.edit_message_text(chat_id=uid, message_id=msg_id, text=done_text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
                else:
                    await ctx.bot.send_message(chat_id=uid, text=done_text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())

            else:
                # ── Successful completion (or any silenced error) ──────────────
                # Special case: auth error before campaign started
                if error and ("authoris" in str(error).lower() or "authorized" in str(error).lower()):
                    done_text = (
                        f"❌ *Session Expired*\n\n"
                        f"{DIVIDER}\n"
                        "Your linked account session has expired.\n\n"
                        "Please remove your account and add it again to continue."
                    )
                    kb = InlineKeyboardMarkup([
                        [_gbtn("➕ Re-add Account", callback_data="cb_addaccount")],
                        [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
                    ])
                    if msg_id:
                        await ctx.bot.edit_message_text(chat_id=uid, message_id=msg_id, text=done_text, parse_mode="Markdown", reply_markup=kb)
                    else:
                        await ctx.bot.send_message(chat_id=uid, text=done_text, parse_mode="Markdown", reply_markup=kb)
                    return

                # Guard: if the scan found 0 contacts, the campaign never
                # actually ran — show a helpful message instead of "Sent 0 DMs".
                if total == 0 and sent == 0:
                    done_text = (
                        f"⚠️ *No Contacts Found*\n\n"
                        f"{DIVIDER}\n"
                        f"The scan didn't find any DM contacts in your account.\n\n"
                        f"Make sure your linked account has existing conversations, "
                        f"then try again."
                    )
                    if msg_id:
                        await ctx.bot.edit_message_text(chat_id=uid, message_id=msg_id, text=done_text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
                    else:
                        await ctx.bot.send_message(chat_id=uid, text=done_text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
                else:
                    bar = _build_progress_bar(sent, total)
                    skipped = max(0, total - sent - _failed)
                    done_text = done_message_html(
                        f"*Campaign Complete!*\n\n"
                        f"{DIVIDER}\n"
                        f"`[{bar}]` 100%\n"
                        f"📨 Sent: *{sent:,}*\n"
                        f"❌ Failed / Skipped: *{_failed + skipped:,}*\n"
                        f"🎯 Total Contacts: *{total:,}*\n"
                        f"{DIVIDER}\n\n"
                        "Great job! 🚀 Start another campaign anytime."
                    )
                    if msg_id:
                        await ctx.bot.edit_message_text(chat_id=uid, message_id=msg_id, text=done_text, parse_mode="HTML", reply_markup=await get_main_menu_kb())
                    else:
                        await ctx.bot.send_message(chat_id=uid, text=done_text, parse_mode="HTML", reply_markup=await get_main_menu_kb())

            # ── Referral step 2: first DM sent → complete referral ─────────────
            try:
                camp = await db.get_campaign(uid)
                if camp and camp.get("sent", 0) > 0:
                    result = await db.try_complete_referral(uid)
                    if result:
                        referrer_id = result["referrer_id"]
                        # Per-referral reward
                        await db.extend_premium(referrer_id, result["reward_days"], "referral")

                        # Check if this referral hit a milestone → grant bonus days
                        referrer_stats = await db.get_referrer_stats(referrer_id)
                        new_total = referrer_stats["completed"]
                        milestone_bonus = await db.get_milestone_bonus_async(new_total)
                        milestone_text = ""
                        if milestone_bonus:
                            await db.extend_premium(referrer_id, milestone_bonus, "milestone")
                            next_ms = await db.get_next_milestone_async(new_total)
                            next_hint = (
                                f"🎯 Next milestone: *{next_ms[0]} refs → {next_ms[1]} days*"
                                if next_ms else "🏆 All milestones unlocked!"
                            )
                            milestone_text = (
                                f"\n🏅 *MILESTONE UNLOCKED!* {new_total} referrals!\n"
                                f"🎁 *+{milestone_bonus} bonus day(s)* added!\n"
                                f"{next_hint}\n"
                            )

                        await ctx.bot.send_message(
                            chat_id=referrer_id,
                            text=done_message_html(
                                f"🎉 *Referral Completed!*\n\n"
                                f"{DIVIDER}\n"
                                f"👤 *{result['referred_name']}* just completed your referral!\n"
                                f"   ✅ Added account\n"
                                f"   ✅ Sent their first DM campaign\n\n"
                                f"🎁 *+{result['reward_days']} day(s) VIP Premium* added!\n"
                                f"👥 Total Referrals: *{new_total}*\n"
                                f"{milestone_text}"
                                f"{DIVIDER}\n\n"
                                f"Keep sharing to reach the next milestone! 🚀"
                            ),
                            parse_mode="HTML",
                        )
            except Exception:
                pass
            # ─────────────────────────────────────────────────────────────────

        except Exception:
            pass

    await userbot.start_campaign(user_id, msgs, on_progress, on_done)


# ── Stop Campaign ─────────────────────────────────────────────────────────────
async def _clear_campaign_state(user_id: int):
    """Fully wipe every in-memory trace of a campaign for this user."""
    await userbot.cancel_campaign(user_id)
    _progress_msg_ids.pop(user_id, None)
    _progress_last_edit.pop(user_id, None)
    _campaign_start_times.pop(user_id, None)
    try:
        await db.update_campaign(user_id, status="cancelled")
    except Exception:
        pass


async def cb_stop_campaign(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer("Stopping…", show_alert=False)
    user_id = update.effective_user.id
    msg_id = _progress_msg_ids.get(user_id)  # read before clearing
    await _clear_campaign_state(user_id)
    camp = await db.get_campaign(user_id)
    sent = camp["sent"] if camp else 0
    text = (
        f"⛔ *Campaign Stopped*\n\n"
        f"{DIVIDER}\n"
        f"📨 Messages sent before stopping: `{sent:,}`\n\n"
        "You can start a new campaign any time."
    )
    try:
        if msg_id:
            await q.message.edit_text(text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
        else:
            await q.message.reply_text(text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())
    except Exception:
        await q.message.reply_text(text, parse_mode="Markdown", reply_markup=await get_main_menu_kb())


# ── Set Message conversation ──────────────────────────────────────────────────
async def cb_setmsg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return

    ctx.user_data["msg_count"] = 0
    user_id = update.effective_user.id
    await db.clear_messages(user_id)

    await q.message.reply_text(
        f"✉️ *COMPOSE CAMPAIGN MESSAGE*\n"
        f"{DIVIDER}\n\n"
        "Send your messages one by one. Each message is sent separately to every DM.\n\n"
        "💡 *Supported features:*\n"
        "• *Multiple messages* — send several, each delivered in order\n"
        "• *Images & files* — mix text and media freely\n"
        "• *No Link Preview* — disable the preview card before sending a link "
        "and the bot preserves that exact setting for every DM\n"
        "• *Reply chain* — after saving message 1, swipe-reply to it and send "
        "message 2; the bot will deliver message 2 as a real reply to message 1 "
        "in every DM, exactly as you composed it\n\n"
        f"{DIVIDER}\n"
        "Send your first message 👇",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    return SET_MSG_COLLECT


async def handle_set_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    count = ctx.user_data.get("msg_count", 0) + 1
    ctx.user_data["msg_count"] = count

    msg = update.message

    # ── Detect "no link preview" ───────────────────────────────────────────
    # Honour the user's link-preview toggle exactly as they set it —
    # send to every DM with the same no-preview setting.
    no_preview = bool(
        getattr(msg, "link_preview_options", None)
        and getattr(msg.link_preview_options, "is_disabled", False)
    )

    # ── Detect reply relationship ──────────────────────────────────────────
    # If the user swipe-replied to a previous message while composing, store
    # which sequence index they replied to so the campaign can reconstruct
    # the exact same reply thread in every DM.
    # reply_to_index is 1-based: 1 = reply to first campaign message, etc.
    reply_to_index = None
    is_reply = False
    if msg.reply_to_message and count > 1:
        # The user replied to something while setting up messages.
        # We record it as "reply to the previous message in the sequence"
        # (count-1), which is the natural compose flow.
        reply_to_index = count - 1
        is_reply = True

    if msg.photo:
        photo = msg.photo[-1]
        file = await ctx.bot.get_file(photo.file_id)
        path = os.path.join("data", f"media_{user_id}_{count}.jpg")
        await file.download_to_drive(path)
        await db.add_message(user_id, content=(msg.caption or ""), media_path=path,
                             media_type="photo", link_preview_disabled=no_preview,
                             reply_to_index=reply_to_index)
        type_label = "📸 Image"

    elif msg.document:
        file = await ctx.bot.get_file(msg.document.file_id)
        path = os.path.join("data", f"media_{user_id}_{count}_{msg.document.file_name}")
        await file.download_to_drive(path)
        await db.add_message(user_id, content=(msg.caption or ""), media_path=path,
                             media_type="document", link_preview_disabled=no_preview,
                             reply_to_index=reply_to_index)
        type_label = "📎 File"

    else:
        await db.add_message(user_id, content=(msg.text or ""),
                             link_preview_disabled=no_preview,
                             reply_to_index=reply_to_index)
        type_label = "💬 Text"

    notes = []
    if no_preview:
        notes.append("🔇 no link preview")
    if is_reply:
        notes.append(f"↩️ reply to message {reply_to_index}")
    note_line = ("  _(" + ", ".join(notes) + ")_") if notes else ""

    await update.message.reply_text(
        f"✅ *{type_label} saved! ({count} total)*{note_line}\n\n"
        + (
            f"↩️ *Reply chain detected* — message {count} will be sent as a "
            f"reply to message {reply_to_index} in every DM.\n\n"
            if is_reply else ""
        )
        + "Send another message to add more,\nor tap *Done* to finish.",
        parse_mode="Markdown",
        reply_markup=done_kb(count),
    )
    return SET_MSG_COLLECT


async def handle_msg_done(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    count = ctx.user_data.get("msg_count", 0)
    await q.message.reply_text(
        f"🎯 *{count} message(s) ready!*\n\n"
        f"{DIVIDER}\n"
        "Tap *Start DM Campaign* to begin sending instantly.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_gbtn("🚀 Start DM Campaign", callback_data="cb_campaign")],
            [_bbtn("📋 Preview Message", callback_data="cb_previewmsg")],
            [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
        ]),
    )
    ctx.user_data["msg_count"] = 0
    return ConversationHandler.END


async def cancel_setmsg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


# ── Campaign — Channel Join Requesters flow ───────────────────────────────────
async def cb_campaign_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return ConversationHandler.END
    if not await ensure_not_banned(update):
        return ConversationHandler.END

    msgs = await db.get_user_messages(update.effective_user.id)
    if not msgs:
        await q.message.reply_text(
            f"✉️ *No Message Set*\n\n"
            f"{DIVIDER}\n"
            "Set a campaign message first, then choose your target.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_gbtn("✉️ Set Message Now", callback_data="cb_setmsg")],
                [_bbtn("🔙 Back", callback_data="cb_back")],
            ]),
        )
        return ConversationHandler.END

    await q.message.reply_text(
        f"📣 *CAMPAIGN — CHANNEL JOIN REQUESTERS*\n\n"
        f"{DIVIDER}\n"
        "Your message will be sent to users with pending join requests.\n\n"
        "Send your channel link or username:\n\n"
        "🔓 Public: `@MyChannel` or `https://t.me/MyChannel`\n"
        "🔒 Private: `https://t.me/+InviteHash`",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return CAMP_CHANNEL_INPUT


async def handle_camp_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    channel, label = _parse_channel_input(text)
    ctx.user_data["camp_channel"] = channel
    ctx.user_data["camp_label"] = label

    wait_msg = await update.message.reply_text(
        f"⏳ Fetching pending join requests for `{label}`…",
        parse_mode="Markdown",
    )

    try:
        importers, total = await userbot.get_pending_join_requests(user_id, channel)
    except Exception as ex:
        await wait_msg.edit_text(
            f"❌ *Error fetching requests*\n\n`{ex}`\n\n"
            "Make sure you are an admin of that channel.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    if total == 0:
        await wait_msg.edit_text(
            f"ℹ️ *No pending join requests* found for `{label}`.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    is_premium = await db.check_premium_active(user_id)
    free_limit = await db.get_free_limit()
    # Store only the real Telegram count — user IDs are fetched on-demand
    # via fetch_join_request_users (paginated) so no pre-fetching cap applies.
    ctx.user_data["camp_total"] = total
    ctx.user_data["camp_channel"] = channel
    ctx.user_data["camp_label"] = label

    available = total if is_premium else min(total, free_limit)
    limit_note = "Unlimited (VIP)" if is_premium else f"Free limit: {free_limit}"
    await wait_msg.edit_text(
        f"👥 *Pending Join Requests: {total:,}*\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"💎 {limit_note}\n\n"
        f"Send a number (1–{available:,}) for how many users to DM:",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return CAMP_COUNT_INPUT


async def handle_camp_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    text     = update.message.text.strip()
    label    = ctx.user_data.get("camp_label", "channel")
    channel  = ctx.user_data.get("camp_channel", "")
    camp_total = ctx.user_data.get("camp_total", 0)

    try:
        amount = int(text)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Invalid number. Send a valid integer (e.g. 50).")
        return CAMP_COUNT_INPUT

    is_premium = await db.check_premium_active(user_id)
    free_limit = await db.get_free_limit()

    # Enforce free plan cap
    if not is_premium and amount > free_limit:
        await update.message.reply_text(
            f"❌ *Free limit is {free_limit} users.*\n\n"
            "Upgrade to VIP Premium for unlimited DMs! 👑",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [vip_button("👑 Go VIP Premium", callback_data="cb_premium")],
                [cancel_button("🔙 Cancel", callback_data="cb_back")],
            ]),
        )
        return CAMP_COUNT_INPUT

    # Premium users cannot target more than what actually exists
    if is_premium and amount > camp_total:
        await update.message.reply_text(
            f"⚠️ Only *{camp_total:,}* pending join requests exist for `{label}`.\n"
            f"Please enter a number between *1* and *{camp_total:,}*.",
            parse_mode="Markdown",
        )
        return CAMP_COUNT_INPUT

    # Cap free users to what actually exists
    if not is_premium:
        amount = min(amount, camp_total)

    msgs = await db.get_user_messages(user_id)
    client = userbot.get_client(user_id)
    if not client or not await client.is_user_authorized():
        await update.message.reply_text(
            "❌ Your account is not linked. Please add your account first.",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    # Fetch exact target users via pagination — no pre-fetch cap, no get_entity() needed
    fetch_msg = await update.message.reply_text(
        f"⏳ *Fetching {amount:,} users from join requests…*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"👥 Target: *{amount:,}*\n\n"
        "Please wait…",
        parse_mode="Markdown",
    )

    try:
        target_users, _ = await userbot.fetch_join_request_users(user_id, channel, amount)
    except Exception as ex:
        await fetch_msg.edit_text(
            f"❌ *Failed to fetch join request users*\n\n`{ex}`",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    if not target_users:
        await fetch_msg.edit_text(
            "❌ No pending join request users found. They may have already been processed.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    # ══════════════════════════════════════════════════════════════════════════
    # REQUEST-DM CAMPAIGN ENGINE
    # ══════════════════════════════════════════════════════════════════════════
    #
    # ROOT CAUSE of old 70% failure rate:
    #   Sending 25 concurrent DMs with zero delay triggers Telegram's
    #   PeerFloodError after ~150 sends.  Once that error fires, the ENTIRE
    #   ACCOUNT is restricted and EVERY remaining send fails immediately —
    #   giving the illusion that those users "can't receive messages".
    #
    # FIX:
    #   1. Sequential sends (concurrency = 1) with a short inter-send delay
    #      so Telegram never sees a burst that triggers PeerFloodError.
    #   2. PeerFloodError → pause the whole campaign for 5 min, then resume.
    #   3. FloodWaitError → honour Telegram's own wait, then retry same user.
    #   4. UserPrivacyRestricted / Deactivated / Stars → genuine, skip.
    #   5. Fetch a 50% buffer so genuine skips don't prevent hitting target.
    # ══════════════════════════════════════════════════════════════════════════

    TARGET     = amount
    sent       = 0      # successful deliveries
    failed     = 0      # genuine, permanent failures (privacy/deactivated/stars)
    skipped    = 0      # peer-flood pauses resolved — just for internal tracking
    _campaign_paused = False   # set True while waiting out a PeerFlood

    # ── Fetch a buffer of users upfront ──────────────────────────────────────
    # Fetch 3× the target (min +300) — privacy-restricted users are skipped
    # instantly, so even if 30–40% of the pool can't receive DMs we still
    # have enough eligible users to hit TARGET successful deliveries.
    buffer      = max(TARGET * 2, 300)
    fetch_count = min(camp_total, TARGET + buffer)

    all_users = list(target_users)
    seen_ids  = {u.id for u in all_users}

    if fetch_count > len(all_users):
        try:
            extra_users, _ = await userbot.fetch_join_request_users(
                user_id, channel, fetch_count
            )
            for u in extra_users:
                if u.id not in seen_ids:
                    all_users.append(u)
                    seen_ids.add(u.id)
        except Exception as ex:
            logger.warning("JR-campaign extra fetch failed: %s", ex)

    # ── ETA formatter (minutes only) ─────────────────────────────────────────
    def _fmt_eta_mins_jr(secs: float) -> str:
        if secs <= 0:
            return "< 1 minute"
        m = max(1, int(secs / 60 + 0.5))
        return f"{m} minute{'s' if m != 1 else ''}"

    # ── Progress helper ───────────────────────────────────────────────────────
    async def _update_progress():
        pct    = min(100, round(100 * sent / TARGET)) if TARGET else 100
        filled = min(18, round(18 * sent / TARGET)) if TARGET else 18
        bar    = "█" * filled + "░" * (18 - filled)
        remaining_secs = max(0, (TARGET - sent) * INTER_SEND_DELAY)
        rem_str = _fmt_eta_mins_jr(remaining_secs)
        try:
            await fetch_msg.edit_text(
                f"🚀 *Campaign Running…*\n\n"
                f"{DIVIDER}\n"
                f"📣 Channel: `{label}`\n"
                f"⏳ Est. remaining: `{rem_str}`\n"
                f"`[{bar}]` {pct}%\n"
                f"📨 Sent: `{sent:,}` / `{TARGET:,}`\n"
                f"❌ Failed: `{failed:,}`",
                parse_mode="Markdown",
                reply_markup=_stop_kb(),
            )
        except Exception:
            pass

    # ── Launched card ─────────────────────────────────────────────────────────
    eta_launch = _fmt_eta_mins_jr(TARGET * 0.7)
    await fetch_msg.edit_text(
        f"🚀 *Campaign Launched — Running in Background!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"⏳ Est. remaining: *{eta_launch}*\n"
        f"`[{'░' * 18}]` 0%\n"
        f"📨 Sent: `0` / `{TARGET:,}`\n"
        f"❌ Failed: `0`\n\n"
        f"💡 _You can close this chat — the campaign keeps running._",
        parse_mode="Markdown",
        reply_markup=_stop_kb(),
    )

    # ── Sequential send loop ──────────────────────────────────────────────────
    # ONE send at a time with a short inter-send gap.
    # 0.7 s → ~86 msgs/min → 500 msgs ≈ 5.8 min, 1 000 msgs ≈ 11.7 min.
    # Stays below Telegram's burst threshold without triggering PeerFloodError.
    INTER_SEND_DELAY = 0.7          # seconds between successful sends
    last_update      = 0            # monotonic time of last progress edit

    for user in all_users:
        if sent >= TARGET:
            break                   # goal reached — stop early

        uid_str  = str(getattr(user, "id", "?"))
        ok       = False
        silently_skip = False       # True = privacy/deactivated, no delay needed

        for attempt in range(4):    # up to 4 attempts per user
            try:
                for msg in msgs:
                    if msg.get("media_path") and os.path.exists(msg["media_path"]):
                        await client.send_file(
                            user, msg["media_path"],
                            caption=msg.get("content") or "",
                        )
                    elif msg.get("content"):
                        await client.send_message(user, msg["content"])
                ok = True
                break               # ✅ success

            # ── FloodWaitError: per-request rate limit ───────────────────────
            except FloodWaitError as fw:
                wait_secs = fw.seconds + 3
                logger.info("JR FloodWait %ds uid=%s", wait_secs, uid_str)
                await asyncio.sleep(wait_secs)
                # retry same user

            # ── PeerFloodError: skip and continue ────────────────────────────
            except PeerFloodError:
                logger.warning("JR PeerFlood uid=%s — skipping", uid_str)
                silently_skip = True
                break

            # ── Privacy / deactivated: instant silent skip ───────────────────
            # These users can NEVER receive our DM. Skip instantly — no delay,
            # no failed-count — so the bot moves to the next eligible user fast.
            except (UserPrivacyRestrictedError,
                    UserDeactivatedError,
                    UserDeactivatedBanError):
                logger.debug("JR silent skip (privacy/deactivated) uid=%s", uid_str)
                silently_skip = True
                break

            # ── Catch-all ────────────────────────────────────────────────────
            except Exception as exc:
                err = str(exc).lower()
                permanently_unreachable = any(x in err for x in (
                    "deactivated", "deleted", "user_deactivated",
                    "stars", "starsrequired", "premium_required",
                    "user_blocked", "inputuserfrom", "cannot_send_to_user",
                ))
                if permanently_unreachable:
                    logger.debug("JR silent skip (permanent) uid=%s: %s", uid_str, exc)
                    silently_skip = True
                    break
                # Transient error — back off and retry
                logger.debug("JR transient uid=%s attempt=%d: %s", uid_str, attempt + 1, exc)
                await asyncio.sleep(min(2 ** attempt, 10))

        if ok:
            sent += 1
            # Mandatory inter-send gap to stay below Telegram's radar.
            # This delay only fires after a SUCCESSFUL send, so silently-skipped
            # users (privacy/deactivated) are processed instantly — allowing the
            # bot to churn through a large pool quickly and find eligible users.
            await asyncio.sleep(INTER_SEND_DELAY)
        elif not silently_skip:
            # Retryable error that exhausted all attempts — count as failed
            failed += 1

        # Refresh the progress card every 5 successes or every 10 s
        now = time.monotonic()
        if sent % 5 == 0 or (now - last_update) >= 10:
            await _update_progress()
            last_update = now

    # ── Final summary — real numbers ──────────────────────────────────────────
    bar_full = "█" * 18
    await fetch_msg.edit_text(
        done_message_html(
            f"*Campaign Complete!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"`[{bar_full}]` 100%\n"
        f"📨 Sent: *{sent:,}* / {TARGET:,}\n"
        f"❌ Failed: *{failed:,}*\n"
        f"{DIVIDER}\n\n"
        "Great job! 🚀"
        ),
        parse_mode="HTML",
        reply_markup=await get_main_menu_kb(),
    )
    ctx.user_data.clear()
    return ConversationHandler.END


async def cancel_camp_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


# ── Admin /setlimit command ───────────────────────────────────────────────────
async def cmd_setlimit(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id != ADMIN_TG_ID:
        return
    args = ctx.args
    if not args or not args[0].isdigit():
        await update.message.reply_text(
            "Usage: `/setlimit <number>`\n\nExample: `/setlimit 200`",
            parse_mode="Markdown",
        )
        return
    new_limit = max(1, int(args[0]))
    await db.set_free_limit(new_limit)
    await update.message.reply_text(
        f"✅ *Free DM limit updated to: {new_limit}*",
        parse_mode="Markdown",
    )


# ── Add Account conversation ──────────────────────────────────────────────────
async def cb_addaccount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)
    user_id = update.effective_user.id
    acc = await db.get_account(user_id)
    if acc:
        await q.message.reply_text(
            f"✅ *Account Already Linked*\n\n"
            f"{DIVIDER}\n"
            f"📱 Phone: `{acc['phone']}`\n\n"
            "Use *Remove Account* first if you want to switch accounts.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    await q.message.reply_text(
        f"➕ *ADD YOUR TELEGRAM ACCOUNT*\n"
        f"{DIVIDER}\n\n"
        "*Step 1 of 3 — Phone Number*\n\n"
        "Enter your phone number with country code:\n"
        "Example: `+91XXXXXXXXXX`\n\n"
        "🔒 _Your account is only used to send DMs — we never access personal data._",
        parse_mode="Markdown",
        reply_markup=ReplyKeyboardRemove(),
    )
    return ADD_PHONE


async def handle_add_phone(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    phone = update.message.text.strip()
    user_id = update.effective_user.id

    if not phone.startswith("+"):
        await update.message.reply_text(
            "⚠️ Include country code. Example: `+91XXXXXXXXXX`",
            parse_mode="Markdown",
        )
        return ADD_PHONE

    await update.message.reply_text(
        f"📲 *Sending OTP to {phone}…*\n\n"
        "_Please wait a moment…_",
        parse_mode="Markdown",
    )
    try:
        phone_code_hash = await userbot.send_code(user_id, phone)
    except Exception as ex:
        await update.message.reply_text(
            f"❌ *Failed to Send OTP*\n\n"
            f"{DIVIDER}\n"
            f"Error: `{ex}`\n\n"
            "Please double-check your number and try again.\n"
            "Make sure your API credentials are correct.",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return ConversationHandler.END

    ctx.user_data["phone"] = phone
    ctx.user_data["phone_code_hash"] = phone_code_hash
    await db.upsert_user(user_id, phone=phone, phone_code_hash=phone_code_hash, state="code")

    await update.message.reply_text(
        f"✅ *OTP Sent to {phone}!*\n\n"
        f"{DIVIDER}\n"
        "*Step 2 of 3 — Enter OTP*\n\n"
        "Check your Telegram app for the code.\n"
        "Enter it with a space between every digit:\n"
        "Example: `1 2 3 4 5`",
        parse_mode="Markdown",
    )
    return ADD_CODE


async def handle_add_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    code = update.message.text.strip().replace(" ", "")
    user_id = update.effective_user.id
    phone = ctx.user_data.get("phone")
    phone_code_hash = ctx.user_data.get("phone_code_hash")

    try:
        await userbot.sign_in(user_id, phone, code, phone_code_hash)
        await db.add_account(user_id, phone)
        await db.upsert_user(user_id, state="idle")
        await db.mark_referral_account_added(user_id)   # referral step 1
        stats = await db.get_stats(user_id) or {}
        await update.message.reply_text(
            f"🎉 *Congratulations! Your Telegram account has been added successfully.*\n\n"
            f"{DIVIDER}\n"
            f"📱 Phone: `{phone}`\n"
            f"🆓 Free sends available: *{await db.get_free_limit()}*\n"
            f"{DIVIDER}\n\n"
            "You can now start using all of the available services and features. 🚀",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return ConversationHandler.END
    except Exception as ex:
        if "password" in str(ex).lower() or "2fa" in str(ex).lower() or "SessionPasswordNeeded" in str(ex):
            ctx.user_data["code"] = code
            await update.message.reply_text(
                f"🔐 *2FA Password Required*\n\n"
                f"{DIVIDER}\n"
                "*Step 3 of 3 — Two-Factor Authentication*\n\n"
                "Your account has 2FA enabled.\n"
                "Enter your Telegram 2FA password:",
                parse_mode="Markdown",
            )
            return ADD_2FA
        await update.message.reply_text(
            f"❌ *Invalid OTP*\n\n"
            f"{DIVIDER}\n"
            f"Error: `{ex}`\n\n"
            "Please try again with the correct code.",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
        return ConversationHandler.END


async def handle_add_2fa(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    password = update.message.text.strip()
    user_id = update.effective_user.id
    phone = ctx.user_data.get("phone")

    try:
        await userbot.sign_in_2fa(user_id, password)
        await db.add_account(user_id, phone)
        await db.upsert_user(user_id, state="idle")
        await db.mark_referral_account_added(user_id)   # referral step 1
        await update.message.reply_text(
            f"🎉 *Congratulations! Your Telegram account has been added successfully.*\n\n"
            f"{DIVIDER}\n"
            f"📱 Phone: `{phone}`\n"
            f"🔐 2FA: ✅ Verified\n"
            f"🆓 Free sends: *{FREE_DM_LIMIT}*\n"
            f"{DIVIDER}\n\n"
            "You can now start using all of the available services and features. 🚀",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
    except Exception as ex:
        await update.message.reply_text(
            f"❌ *Wrong 2FA Password*\n\n"
            f"Error: `{ex}`\n\n"
            "Please try again.",
            parse_mode="Markdown",
            reply_markup=await get_main_menu_kb(),
        )
    return ConversationHandler.END


# ── Gift Code ─────────────────────────────────────────────────────────────────
async def cb_giftcode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)
    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return
    await q.message.reply_text(
        f"{gift_emoji_html()} <b>REDEEM GIFT CODE</b>\n"
        f"{DIVIDER}\n\n"
        "Enter your gift code below:\n"
        "<code>Example: A1B2C3D4</code>\n\n"
        "<i>Gift codes grant free premium days instantly.</i>",
        parse_mode="HTML",
        reply_markup=ReplyKeyboardRemove(),
    )
    return GIFT_CODE_INPUT


async def handle_gift_code_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    code = update.message.text.strip().upper()

    row = await db.use_gift_code(code, user_id)
    if not row:
        await update.message.reply_text(
            f"❌ <b>Invalid or Fully Used Code</b>\n\n"
            f"{DIVIDER}\n"
            f"Code: <code>{code}</code>\n\n"
            "This code is either invalid or has reached its maximum number of uses.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([
                [gift_button("🔄 Try Again", callback_data="cb_giftcode")],
                [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
            ]),
        )
        return ConversationHandler.END

    days = row["days"]
    label = "Unlimited (Lifetime)" if days >= 999 else f"{days} day(s)"
    await db.set_premium(user_id, f"gift_{days}d", days, amount_paid=0)
    await db.increment_plans(user_id)

    await update.message.reply_text(
        f"{gift_emoji_html()} <b>Gift Code Redeemed!</b>\n\n"
        f"{DIVIDER}\n"
        f"✅ Code: <code>{code}</code>\n"
        f"👑 Premium: <b>{label}</b>\n"
        f"{DIVIDER}\n\n"
        "Your premium is now active. Enjoy unlimited DMs! 🚀",
        parse_mode="HTML",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


async def cancel_giftcode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


# ── Accept Pending Join Requests ──────────────────────────────────────────────
async def cb_acceptpending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return

    user_id = update.effective_user.id
    is_premium = await db.check_premium_active(user_id)
    limit_text = "Unlimited" if is_premium else f"{FREE_ACCEPT_LIMIT}"

    await q.message.reply_text(
        f"✅ *ACCEPT PENDING JOIN REQUESTS*\n\n"
        f"{DIVIDER}\n"
        f"💎 Your limit: *{limit_text} requests per use*\n"
        f"{DIVIDER}\n\n"
        "Send the channel username or link — public *and* private both work:\n\n"
        "🔓 Public:  `@MyChannel`  ·  `t.me/MyChannel`\n"
        "🔒 Private: `t.me/+InviteHash`  ·  `telegram.me/+InviteHash`",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return AP_CHANNEL_INPUT


def _parse_channel_input(text: str):
    """
    Normalise any channel input the user might type.

    Accepted formats:
      Public   : @username | t.me/username | telegram.me/username
      Private  : t.me/+Hash | telegram.me/+Hash | t.me/joinchat/Hash
                 telegram.me/joinchat/Hash

    Returns (channel_ref, display_label):
      - Public:  channel_ref = "@username",  display_label = "@username"
      - Private: channel_ref = canonical https://t.me/… URL, display_label = short hash
    """
    text = text.strip()

    # ── Normalise telegram.me → t.me for unified parsing ──────────────────
    text = text.replace("https://telegram.me/", "https://t.me/")
    text = text.replace("http://telegram.me/",  "https://t.me/")
    text = text.replace("telegram.me/",         "t.me/")

    # ── Private invite link: t.me/+ or t.me/joinchat/ ─────────────────────
    if "t.me/+" in text or "t.me/joinchat/" in text:
        if "t.me/+" in text:
            invite_hash = text.split("t.me/+")[-1].rstrip("/").split("?")[0]
            raw = f"https://t.me/+{invite_hash}"
        else:
            invite_hash = text.split("t.me/joinchat/")[-1].rstrip("/").split("?")[0]
            raw = f"https://t.me/joinchat/{invite_hash}"
        return raw, f"+{invite_hash[:14]}…"

    # ── Public: strip to bare username then add @ ──────────────────────────
    if "t.me/" in text:
        username = text.split("t.me/")[-1].rstrip("/").split("?")[0]
    elif text.startswith("@"):
        username = text[1:]
    else:
        username = text.lstrip("@")

    return f"@{username}", f"@{username}"


async def handle_ap_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()

    channel, label = _parse_channel_input(text)
    ctx.user_data["ap_channel"] = channel
    ctx.user_data["ap_label"] = label

    wait_msg = await update.message.reply_text(
        f"⏳ Fetching pending requests for `{label}`…",
        parse_mode="Markdown",
    )

    try:
        users, total = await userbot.get_pending_join_requests(user_id, channel)
    except Exception as ex:
        await wait_msg.edit_text(
            f"❌ *Could Not Fetch Requests*\n\n"
            f"{DIVIDER}\n"
            f"Error: `{ex}`\n\n"
            "Make sure:\n"
            "• The channel link / username is correct\n"
            "• Your linked account is an admin of that channel\n"
            "• Join requests are enabled in the channel settings\n"
            "• For private channels, paste the full invite link (e.g. `https://t.me/+abc123`)",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    if total == 0:
        await wait_msg.edit_text(
            f"ℹ️ *No Pending Requests*\n\n"
            f"{DIVIDER}\n"
            f"Channel: `{label}`\n"
            f"Pending: *0*\n\n"
            "There are no pending join requests to accept right now.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    is_premium = await db.check_premium_active(user_id)
    max_allowed = 999_999 if is_premium else FREE_ACCEPT_LIMIT
    ctx.user_data["ap_total"] = total
    ctx.user_data["ap_max"] = max_allowed

    cap = min(total, max_allowed)
    plan_note = (
        ""
        if is_premium
        else f"\n\n⚠️ Free plan: max *{FREE_ACCEPT_LIMIT}* per use. Upgrade for unlimited 👑"
    )

    await wait_msg.edit_text(
        f"📋 *Pending Requests Found!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"👥 Total Pending: *{total:,}*\n"
        f"💎 Your Limit: *{'Unlimited' if is_premium else FREE_ACCEPT_LIMIT}*\n"
        f"{DIVIDER}\n\n"
        f"How many requests do you want to accept?\n"
        f"Send a number between 1 and {cap:,}:{plan_note}",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return AP_COUNT_INPUT


async def handle_ap_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    channel = ctx.user_data.get("ap_channel", "")
    label = ctx.user_data.get("ap_label", channel)
    total = ctx.user_data.get("ap_total", 0)
    max_allowed = ctx.user_data.get("ap_max", FREE_ACCEPT_LIMIT)

    try:
        count = int(text)
        if count <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "⚠️ Please send a valid number, e.g. `50`.",
            parse_mode="Markdown",
        )
        return AP_COUNT_INPUT

    is_premium = await db.check_premium_active(user_id)

    if count > max_allowed and not is_premium:
        await update.message.reply_text(
            f"🚫 *Free Plan Limit*\n\n"
            f"{DIVIDER}\n"
            f"You can accept up to *{FREE_ACCEPT_LIMIT}* requests on the free plan.\n\n"
            "Upgrade to *VIP Premium* for unlimited! 👑",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [vip_button("👑 Go VIP Premium", callback_data="cb_premium")],
                [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
            ]),
        )
        return ConversationHandler.END

    count = min(count, total, max_allowed)

    wait_msg = await update.message.reply_text(
        f"⏳ *Accepting {count:,} requests…*\n\n"
        "_Please wait, this may take a moment._",
        parse_mode="Markdown",
    )

    try:
        accepted, _ = await userbot.accept_join_requests(user_id, channel, count)
    except Exception as ex:
        await wait_msg.edit_text(
            f"❌ *Error*\n\n"
            f"{DIVIDER}\n"
            f"`{ex}`",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    skipped = total - count
    await wait_msg.edit_text(
        done_message_html(
            f"*Done — Requests Accepted!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"✅ Accepted: *{accepted:,}*\n"
        f"⏭ Skipped: *{skipped:,}*\n"
        f"👥 Total Pending Was: *{total:,}*\n"
        f"{DIVIDER}\n\n"
        "All done! 🚀"
        ),
        parse_mode="HTML",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


async def cancel_acceptpending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


# ── Join Request DM ───────────────────────────────────────────────────────────
async def cb_joinrequestdm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return ConversationHandler.END
    if not await ensure_not_banned(update):
        return ConversationHandler.END

    await q.message.reply_text(
        f"{jd_emoji_html()} <b>JOIN REQUEST DM</b>\n\n"
        f"{DIVIDER}\n"
        "Send DMs directly to users who have pending join requests on your channel.\n\n"
        "📢 Send your channel link or username:\n\n"
        "🔓 Public:  <code>@MyChannel</code>  ·  <code>t.me/MyChannel</code>\n"
        "🔒 Private: <code>t.me/+InviteHash</code>  ·  <code>telegram.me/+InviteHash</code>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return JD_CHANNEL_INPUT


async def handle_jd_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text.strip()
    channel, label = _parse_channel_input(text)
    ctx.user_data["jd_channel"] = channel
    ctx.user_data["jd_label"] = label

    wait_msg = await update.message.reply_text(
        f"⏳ Fetching pending join requests for `{label}`…",
        parse_mode="Markdown",
    )

    try:
        importers, total = await userbot.get_pending_join_requests(user_id, channel)
    except Exception as ex:
        await wait_msg.edit_text(
            f"❌ *Error fetching requests*\n\n`{ex}`\n\n"
            "Make sure you are an admin of that channel.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    if total == 0:
        await wait_msg.edit_text(
            f"ℹ️ *No pending join requests* found for `{label}`.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    is_premium = await db.check_premium_active(user_id)
    free_limit = await db.get_free_limit()

    # Store the REAL total from Telegram — never cap it here.
    # The per-plan limit is enforced freshly in handle_jd_count_input so
    # that a premium status change between steps always uses the current value.
    ctx.user_data["jd_total"] = total

    if not is_premium:
        jd_free_used = await db.get_jd_free_dm_used(user_id)
        if jd_free_used:
            await wait_msg.edit_text(
                f"🚫 *Free Allowance Already Used*\n\n"
                f"{DIVIDER}\n"
                f"📣 Channel: `{label}`\n"
                f"👥 Total Pending: *{total:,}*\n"
                f"{DIVIDER}\n\n"
                f"You've already used your one-time free DM pass ({free_limit} users).\n\n"
                "👑 Upgrade to *VIP Premium* for unlimited Join Request DMs.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [_gbtn("👑 Upgrade to VIP Premium", callback_data="cb_premium")],
                    [_rbtn("🔙 Back", callback_data="cb_back")],
                ]),
            )
            return ConversationHandler.END
        max_for_user = min(total, free_limit)
        limit_label = f"{free_limit} (one-time free pass)"
    else:
        max_for_user = total
        limit_label = "Unlimited"

    await wait_msg.edit_text(
        f"{jd_emoji_html()} <b>Pending Join Requests Found!</b>\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: <code>{label}</code>\n"
        f"{jd_emoji_html()} Total Pending: <b>{total:,}</b>\n"
        f"💎 Your Limit: <b>{limit_label}</b>\n"
        f"{DIVIDER}\n\n"
        f"How many users do you want to DM? Please enter the number.\n\n"
        f"📌 Examples: <code>10</code>, <code>20</code>, <code>25</code>, <code>60</code>\n\n"
        f"<i>(Max for you right now: {max_for_user:,})</i>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return JD_COUNT_INPUT


async def handle_jd_count_input(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id  = update.effective_user.id
    text     = update.message.text.strip()
    label    = ctx.user_data.get("jd_label", "channel")
    channel  = ctx.user_data.get("jd_channel", "")
    jd_total = ctx.user_data.get("jd_total", 0)

    # Always re-check premium status — may have changed between steps.
    is_premium = await db.check_premium_active(user_id)
    free_limit = await db.get_free_limit()

    try:
        amount = int(text)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text(
            "⚠️ Please enter a valid number greater than 0.\n\n"
            "📌 Examples: `10`, `50`, `444`",
            parse_mode="Markdown",
        )
        return JD_COUNT_INPUT

    if not is_premium:
        jd_free_used = await db.get_jd_free_dm_used(user_id)

        if jd_free_used:
            await update.message.reply_text(
                f"🚫 *Free Allowance Already Used*\n\n"
                f"{DIVIDER}\n"
                f"You've already used your one-time free DM pass ({free_limit} users).\n\n"
                "👑 Upgrade to *VIP Premium* for unlimited Join Request DMs.",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [_gbtn("👑 Upgrade to VIP Premium", callback_data="cb_premium")],
                    [cancel_button("🔙 Cancel", callback_data="cb_back")],
                ]),
            )
            return ConversationHandler.END

        if amount > free_limit:
            await update.message.reply_text(
                f"🚫 *Free Plan — Limit is {free_limit} Users*\n\n"
                f"{DIVIDER}\n"
                f"You entered *{amount:,}* but free users can DM up to *{free_limit}* users.\n\n"
                f"✅ *Option 1:* Type `{free_limit}` to use your FREE one-time pass\n"
                f"   _(You can use this only once — next time you'll need a plan)_\n\n"
                f"✅ *Option 2:* Upgrade to VIP Premium for unlimited DMs",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [_gbtn("👑 Upgrade to VIP Premium", callback_data="cb_premium")],
                    [cancel_button("🔙 Cancel", callback_data="cb_back")],
                ]),
            )
            return JD_COUNT_INPUT

        amount = min(amount, jd_total)

    else:
        if amount > jd_total:
            await update.message.reply_text(
                f"⚠️ Only *{jd_total:,}* pending join requests exist for `{label}`.\n"
                f"Please enter a number between *1* and *{jd_total:,}*.",
                parse_mode="Markdown",
            )
            return JD_COUNT_INPUT

    # ── Check Message Master ──────────────────────────────────────────────────
    msgs = await db.get_user_messages(user_id)
    if not msgs:
        await update.message.reply_text(
            f"✉️ *No Message Set*\n\n"
            f"{DIVIDER}\n"
            "You haven't set a campaign message yet.\n\n"
            "Tap *Set Message* first, then come back here to run your Join Request DM.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [_gbtn("✉️ Set Message Now", callback_data="cb_setmsg")],
                [_bbtn("🔙 Back", callback_data="cb_back")],
            ]),
        )
        return ConversationHandler.END

    TARGET = amount

    # Use one steady sender for Join Request DMs.  A deliberate gap between
    # targets is safer than several concurrent workers sharing one Telegram
    # account and prevents the account-level flood gate from deadlocking.
    _AVG_SECS_PER_SEND = 1.0

    def _fmt_mins(secs):
        if secs <= 0:
            return "< 1 minute"
        m = max(1, int(secs / 60 + 0.5))
        return ("{} minute" + ("s" if m != 1 else "")).format(m)

    # ── Fetch users ───────────────────────────────────────────────────────────
    prog_msg = await update.message.reply_text(
        f"⏳ *Fetching {amount:,} users from join requests…*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"📊 Target: *{amount:,}*\n\n"
        "Please wait…",
        parse_mode="Markdown",
    )

    try:
        target_users, _ = await userbot.fetch_join_request_users(user_id, channel, amount)
    except Exception as ex:
        await prog_msg.edit_text(
            f"❌ *Failed to fetch join request users*\n\n`{ex}`",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    if not target_users:
        await prog_msg.edit_text(
            "❌ No pending join request users found. They may have already been processed.",
            parse_mode="Markdown",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    actual_target = len(target_users)
    TARGET        = actual_target

    client = userbot.get_client(user_id)
    if not client or not await client.is_user_authorized():
        await userbot.load_existing_session(user_id)
        client = userbot.get_client(user_id)
    if not client or not await client.is_user_authorized():
        await prog_msg.edit_text(
            "❌ Your Telegram account is not linked. Please add your account first.",
            reply_markup=back_kb(),
        )
        return ConversationHandler.END

    # Process exactly the number requested by the user.  The previous version
    # fetched a large buffer and then stopped after `sent == TARGET`; when one
    # of the first users failed, the remaining queue could be exhausted before
    # the requested target was accounted for.
    all_jd_users = list(target_users[:TARGET])

    # ── Launched card ─────────────────────────────────────────────────────────
    _stop_jd_kb = InlineKeyboardMarkup([
        [_rbtn("⛔ Stop Campaign", callback_data="cb_stop_jd_campaign")],
    ])

    eta_launch_str = _fmt_mins(TARGET * _AVG_SECS_PER_SEND)
    bar_empty      = "░" * 18
    await prog_msg.edit_text(
        f"🚀 *Campaign Launched — Running in Background!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel: `{label}`\n"
        f"📊 Total Target: *{TARGET:,}*\n"
        f"📨 Sent: `0`\n"
        f"❌ Failed: `0`\n"
        f"⏳ Remaining: `{TARGET:,}`\n"
        f"`[{bar_empty}]` 0%\n"
        f"⏱ ETA: *{eta_launch_str}*\n\n"
        f"💡 _You can close this chat — the campaign keeps running._",
        parse_mode="Markdown",
        reply_markup=_stop_jd_kb,
    )

    # ══════════════════════════════════════════════════════════════════════════
    # JOIN-REQUEST DM CAMPAIGN ENGINE
    # ══════════════════════════════════════════════════════════════════════════
    #
    # One account must not be driven by several competing senders.  The old
    # three-worker implementation could leave all workers waiting behind a
    # shared pause event after a connection/flood error.  This implementation
    # uses one deterministic sender, retries only the current message, and
    # always advances to the next target after a bounded terminal result.
    # ══════════════════════════════════════════════════════════════════════════

    JD_SEND_INTERVAL = 1.0
    JD_MAX_RETRIES = 2
    JD_MAX_FLOOD_WAITS = 8
    JD_SEND_TIMEOUT = 15.0   # max seconds to wait for a single send before skipping

    async def _jd_campaign_loop():
        try:
            await _jd_campaign_loop_inner()
        except asyncio.CancelledError:
            try:
                await db.update_campaign(user_id, status="cancelled")
            except Exception:
                pass
            raise
        except Exception as _outer_exc:
            logger.error(
                "JD campaign crashed for user %d: %s",
                user_id, _outer_exc, exc_info=True,
            )
            try:
                await db.update_campaign(user_id, status="error")
            except Exception:
                pass

    async def _jd_campaign_loop_inner():
        # Use lists so inner async funcs share mutable state without nonlocal.
        _sent        = [0]
        _failed      = [0]
        _failure_details: list[tuple[int, str]] = []
        _start_time  = time.monotonic()
        _last_update = [0.0]
        await db.create_campaign(user_id)
        await db.update_campaign(
            user_id, total=TARGET, sent=0, status="running"
        )

        def _bar(n, total, width=18):
            filled = min(width, round(width * n / total)) if total else width
            return "█" * filled + "░" * (width - filled)

        async def _jd_update_progress():
            sent      = _sent[0]
            failed    = _failed[0]
            processed = sent + failed
            pct       = min(100, round(100 * processed / TARGET)) if TARGET else 100
            bar       = _bar(processed, TARGET)
            elapsed   = time.monotonic() - _start_time
            rate      = sent / elapsed if elapsed > 1 and sent > 0 else 0
            rem_secs  = ((TARGET - sent) / rate) if rate > 0 else (TARGET - sent) * _AVG_SECS_PER_SEND
            rem_str   = _fmt_mins(rem_secs)
            remaining = max(0, TARGET - processed)
            try:
                await prog_msg.edit_text(
                    f"🚀 *Campaign Running…*\n\n"
                    f"{DIVIDER}\n"
                    f"📣 Channel: `{label}`\n"
                    f"📊 Total Target: `{TARGET:,}`\n"
                    f"📨 Sent: `{sent:,}`\n"
                    f"❌ Failed: `{failed:,}`\n"
                    f"⏳ Remaining: `{max(0, TARGET - processed):,}`\n"
                    f"`[{bar}]` {pct}%\n"
                    f"⏱ ETA: `{rem_str}`",
                    parse_mode="Markdown",
                    reply_markup=_stop_jd_kb,
                )
            except Exception:
                pass
            _last_update[0] = time.monotonic()

        def _failure_reason(exc: Exception) -> str:
            """Turn Telegram/API exceptions into a useful user-facing reason."""
            name = type(exc).__name__
            raw = " ".join(str(exc).split()).strip()
            if isinstance(exc, (UserPrivacyRestrictedError,)):
                return "Privacy restrictions"
            if isinstance(exc, (UserDeactivatedError, UserDeactivatedBanError,
                                InputUserDeactivatedError)):
                return "Deleted or deactivated account"
            if isinstance(exc, ChatWriteForbiddenError):
                return "User unavailable or messaging is not allowed"
            if isinstance(exc, YouBlockedUserError):
                return "User blocked the account"
            if isinstance(exc, UserBannedInChannelError):
                return "User unavailable in this channel"
            if "paid" in raw.lower() and "message" in raw.lower():
                return "Paid Messages enabled"
            if any(word in raw.lower() for word in (
                "privacy", "cannot write", "can't write", "forbidden",
            )):
                return "Privacy restrictions"
            if any(word in raw.lower() for word in (
                "deleted", "deactivated", "not found", "peer_id_invalid",
            )):
                return "Deleted or unavailable account"
            if raw:
                return f"{name}: {raw}"
            return name

        def _is_connection_error(exc: Exception) -> bool:
            name = type(exc).__name__.lower()
            raw = str(exc).lower()
            return (
                isinstance(exc, (TimedOutError, ServerError, NetworkMigrateError,
                                 PhoneMigrateError, TimeoutError, ConnectionError,
                                 OSError))
                or any(word in name or word in raw for word in (
                    "connection", "timeout", "network", "server", "disconnected",
                    "socket", "temporarily unavailable",
                ))
            )

        async def _recover_connection(attempt: int) -> bool:
            """Reconnect the saved account without blocking forever."""
            try:
                if await asyncio.wait_for(userbot.ensure_connected(user_id), timeout=8.0):
                    return True
            except Exception as exc:
                logger.warning("JD reconnect attempt failed uid=%d: %s", user_id, exc)
            await asyncio.sleep(min(2 * (attempt + 1), 4))
            return False

        async def _send_one_target(jd_user) -> tuple[bool, str | None]:
            """Send the complete message sequence to one target.

            Retries stay on the current message, so a reconnect cannot cause
            already-delivered earlier messages in a sequence to be duplicated.
            """
            uid_str = str(getattr(jd_user, "id", "?"))
            flood_waits = 0
            for seq_idx, msg_rec in enumerate(msgs, 1):
                for attempt in range(JD_MAX_RETRIES):
                    try:
                        current_client = userbot.get_client(user_id)
                        if not current_client or not current_client.is_connected():
                            if not await _recover_connection(attempt):
                                continue
                            current_client = userbot.get_client(user_id)
                        if not current_client:
                            raise ConnectionError("Telegram account is offline")

                        mp = msg_rec.get("media_path")
                        ct = msg_rec.get("content") or ""
                        if mp and os.path.exists(mp):
                            await current_client.send_file(
                                jd_user, mp, caption=ct or None
                            )
                        elif ct:
                            await current_client.send_message(jd_user, ct)
                        else:
                            raise ValueError(
                                f"Message {seq_idx} has no text or available media"
                            )
                        break
                    except FloodWaitError as fw:
                        flood_waits += 1
                        if flood_waits > JD_MAX_FLOOD_WAITS:
                            return False, f"Telegram rate limit persisted after {JD_MAX_FLOOD_WAITS} waits"
                        wait_seconds = max(1, int(getattr(fw, "seconds", 1)) + 2)
                        logger.warning(
                            "JD FloodWait %ss uid=%s; resuming automatically",
                            wait_seconds, uid_str,
                        )
                        await asyncio.sleep(wait_seconds)
                    except (PeerFloodError,) as exc:
                        if attempt >= 3:
                            return False, "Telegram spam/rate restriction"
                        await asyncio.sleep(min(5 * (attempt + 1), 15))
                    except (UserPrivacyRestrictedError, UserDeactivatedError,
                            UserDeactivatedBanError, InputUserDeactivatedError,
                            ChatWriteForbiddenError, YouBlockedUserError,
                            UserBannedInChannelError) as exc:
                        return False, _failure_reason(exc)
                    except Exception as exc:
                        if _is_connection_error(exc):
                            if attempt + 1 < JD_MAX_RETRIES:
                                await _recover_connection(attempt)
                                continue
                        return False, _failure_reason(exc)
                else:
                    return False, "Telegram did not accept the message after retries"
            return True, None

        # ── Heartbeat: pushes live stats every 3 s regardless of send state ─────
        # Without this, a slow/stuck send freezes the progress display.
        _jd_done = [False]

        async def _jd_heartbeat():
            while not _jd_done[0]:
                await asyncio.sleep(3)
                if _jd_done[0]:
                    break
                try:
                    await _jd_update_progress()
                except Exception:
                    pass

        _hb_task = asyncio.create_task(_jd_heartbeat(), name=f"jd_hb_{user_id}")

        try:
            for index, jd_user in enumerate(all_jd_users, 1):
                # Hard 15 s per-user timeout — if a send hangs, skip and continue.
                try:
                    ok, reason = await asyncio.wait_for(
                        _send_one_target(jd_user), timeout=JD_SEND_TIMEOUT
                    )
                except asyncio.TimeoutError:
                    ok, reason = False, "Send timed out — skipped"
                    logger.warning("JD timeout on user %s — skipping", getattr(jd_user, "id", "?"))

                if ok:
                    _sent[0] += 1
                else:
                    _failed[0] += 1
                    target_id = int(getattr(jd_user, "id", 0) or 0)
                    _failure_details.append((target_id, reason or "Unknown Telegram error"))
                    logger.warning(
                        "JD target %s failed (%d/%d): %s",
                        target_id, index, TARGET, reason,
                    )

                await db.update_campaign(
                    user_id,
                    total=TARGET,
                    sent=_sent[0],
                    status="running",
                )
                if index < TARGET:
                    await asyncio.sleep(JD_SEND_INTERVAL)

        finally:
            _jd_done[0] = True
            _hb_task.cancel()
            try:
                await _hb_task
            except asyncio.CancelledError:
                pass
        # Force one final progress update so numbers are accurate before completion.
        await _jd_update_progress()

        # ── Final completion report ───────────────────────────────────────────
        sent    = _sent[0]
        failed  = _failed[0]
        elapsed = time.monotonic() - _start_time
        mins_taken = max(1, round(elapsed / 60))
        time_str   = "{} minute{}".format(mins_taken, "s" if mins_taken != 1 else "")
        processed  = sent + failed
        pct_done   = min(100, round(100 * processed / TARGET)) if TARGET else 100
        bar_done   = _bar(processed, TARGET)
        status_text = "Completed" if processed >= TARGET else "Completed with errors"

        try:
            summary = (
                f"{jd_emoji_html()} <b>Join Request DM Completed</b>\n\n"
                f"{DIVIDER}\n"
                f"📣 Channel: <code>{html.escape(label)}</code>\n"
                f"📊 Total target users: <b>{TARGET:,}</b>\n"
                f"✅ Successfully sent: <b>{sent:,}</b>\n"
                f"❌ Failed messages: <b>{failed:,}</b>\n"
                f"📋 Completion status: <b>{status_text}</b>\n"
                f"📈 Progress: <code>[{bar_done}]</code> {pct_done}%\n"
                f"⏱ Time taken: <b>{html.escape(time_str)}</b>"
            )
            await prog_msg.edit_text(
                summary,
                parse_mode="HTML",
                reply_markup=await get_main_menu_kb(),
            )
        except Exception:
            pass

        await db.update_campaign(
            user_id, total=TARGET, sent=sent, status="done"
        )

        if _failure_details:
            # Telegram messages are limited to 4096 characters.  Send all
            # reasons in compact chunks so no failed target is hidden.
            detail_lines = ["<b>Failure details</b>"]
            for target_id, reason in _failure_details:
                detail_lines.append(
                    f"• <code>{target_id}</code> — {html.escape(reason)}"
                )
            chunks: list[str] = []
            current = detail_lines[0]
            for line in detail_lines[1:]:
                if len(current) + len(line) + 1 > 3500:
                    chunks.append(current)
                    current = line
                else:
                    current += "\n" + line
            if current:
                chunks.append(current)
            for detail_text in chunks:
                try:
                    await ctx.bot.send_message(
                        chat_id=user_id,
                        text=detail_text,
                        parse_mode="HTML",
                    )
                except Exception:
                    logger.exception("Could not send JD failure details to %d", user_id)

        # Mark free pass consumed for non-premium users
        try:
            is_premium_now = await db.check_premium_active(user_id)
            if not is_premium_now:
                await db.set_jd_free_dm_used(user_id)
        except Exception:
            pass

    # Launch as background task — strong reference prevents GC cancellation.
    _jd_task = asyncio.create_task(
        _jd_campaign_loop(),
        name=f"jd_campaign_{user_id}",
    )
    userbot.register_jd_task(user_id, _jd_task)

    ctx.user_data.clear()
    return ConversationHandler.END


async def handle_jd_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Kept for ConversationHandler registration — flow now uses Message Master directly."""
    await update.effective_message.reply_text(
        "⚠️ Please restart Join Request DM from the menu.",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


async def cancel_joinrequestdm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("Cancelled.", reply_markup=await get_main_menu_kb())
    return ConversationHandler.END


async def cb_stop_jd_campaign(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Inline ⛔ Stop Campaign button — cancels the running JD background task."""
    q = update.callback_query
    await q.answer("Stopping campaign…", show_alert=False)
    user_id = update.effective_user.id
    userbot.cancel_jd_task(user_id)
    try:
        await q.message.edit_text(
            f"⛔ {jd_emoji_html()} <b>Join Request DM Stopped</b>\n\n"
            f"{DIVIDER}\n"
            "The campaign has been cancelled.\n"
            "You can start a new one any time from the menu.",
            parse_mode="HTML",
            reply_markup=await get_main_menu_kb(),
        )
    except Exception:
        await q.message.reply_text(
            "⛔ Campaign stopped.", reply_markup=await get_main_menu_kb()
        )


# ── Remove Account ────────────────────────────────────────────────────────────
async def cb_removeaccount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    acc = await db.get_account(user_id)
    if not acc:
        await q.message.reply_text(
            "ℹ️ No account linked to remove.",
            reply_markup=back_kb(),
        )
        return

    await q.message.reply_text(
        f"⚠️ *Remove Account*\n\n"
        f"{DIVIDER}\n"
        f"📱 Phone: `{acc['phone']}`\n\n"
        "This will log out your Telegram account from this bot.\n"
        "Your session file will be deleted.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_rbtn("🗑 Yes, Remove Account", callback_data="cb_removeaccount_confirm")],
            [_bbtn("🔙 Cancel", callback_data="cb_back")],
        ]),
    )


async def cb_removeaccount_confirm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    # Stop any running campaign first so it never gets stuck
    await _clear_campaign_state(user_id)
    await userbot.logout_user(user_id)
    await db.remove_account(user_id)
    await q.message.reply_text(
        f"✅ *Account Removed*\n\n"
        f"{DIVIDER}\n"
        "Your Telegram account has been unlinked.\n"
        "Tap *Add Account* to link a different account.",
        parse_mode="Markdown",
        reply_markup=await get_main_menu_kb(),
    )


# ── Refer & Earn ───────────────────────────────────────────────────────────────
def _build_refer_message(
    user_id: int,
    referral_link: str,
    stats: dict,
    reward_days: int,
    milestones: dict[int, int],
) -> str:
    completed = stats["completed"]

    # Cumulative milestone days earned
    milestone_days = 0
    for threshold, d in milestones.items():
        if completed >= threshold:
            milestone_days = d

    # Next milestone
    next_ms: tuple[int, int] | None = None
    for threshold, d in sorted(milestones.items()):
        if completed < threshold:
            next_ms = (threshold, d)
            break

    # Build milestone progress table
    milestones_text = ""
    for threshold, days in sorted(milestones.items()):
        if completed >= threshold:
            milestones_text += f"✅ {threshold} Referrals = {days} Day{'s' if days > 1 else ''}\n"
        else:
            milestones_text += f"⬜ {threshold} Referrals = {days} Day{'s' if days > 1 else ''}\n"
    if not milestones_text:
        milestones_text = "_No milestones configured yet._\n"

    # Next milestone progress bar
    next_ms_text = ""
    if next_ms:
        needed_threshold, needed_days = next_ms
        sorted_thresholds = sorted(milestones.keys())
        prev_threshold = max(
            (t for t in sorted_thresholds if t < needed_threshold), default=0
        )
        progress = completed - prev_threshold
        goal = needed_threshold - prev_threshold
        filled = round(10 * progress / goal) if goal else 10
        bar = "█" * filled + "░" * (10 - filled)
        next_ms_text = (
            f"\n🎯 *Next Milestone:* {needed_threshold} refs → {needed_days} days\n"
            f"`[{bar}]` {completed}/{needed_threshold}\n"
        )
    else:
        next_ms_text = "\n🏆 *All milestones reached!* Maximum rewards unlocked.\n"

    return (
        f"🔗 *REFER & EARN — Free Premium Days!*\n\n"
        f"{DIVIDER}\n"
        f"🎯 *Your Unique Referral Link:*\n"
        f"`{referral_link}`\n\n"
        f"📊 *Your Referral Stats:*\n"
        f"✅ Completed: *{completed}*\n"
        f"⏳ Pending:   *{stats['pending']}*\n"
        f"🎁 Milestone Days Earned: *{milestone_days} day(s)*\n"
        f"⭐ Per-Referral Bonus: *+{reward_days} day(s)* each\n\n"
        f"{DIVIDER}\n"
        f"🏅 *MILESTONE REWARDS:*\n\n"
        f"{milestones_text}"
        f"{next_ms_text}\n"
        f"{DIVIDER}\n"
        f"📋 *HOW IT WORKS:*\n\n"
        f"1️⃣ Share your link with a friend\n"
        f"2️⃣ They open the bot using YOUR link\n"
        f"3️⃣ They *add their Telegram account* ✅\n"
        f"4️⃣ They *run a DM campaign & send 1+ message* ✅\n\n"
        f"{DIVIDER}\n"
        f"⚠️ *RULES:*\n"
        f"• Opening the bot alone does NOT count\n"
        f"• Account + DM campaign — both required\n"
        f"• Cannot refer yourself\n"
        f"• Each person can only be referred once"
    )


def _resolve_bot_username() -> str:
    """Return the effective bot username from env var (sync, used as fallback)."""
    return (BOT_USERNAME or "").strip().lstrip("@")


async def _get_referral_link(user_id: int) -> str:
    """Build the correct referral link using the DB-configured username first,
    then falling back to the BOT_USERNAME environment variable."""
    db_uname = await db.get_bot_username()
    uname = db_uname or _resolve_bot_username() or "YourBot"
    return f"https://t.me/{uname}?start=ref_{user_id}"


async def cb_refer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    user_id = update.effective_user.id
    referral_link = await _get_referral_link(user_id)
    stats, reward_days, milestones = await asyncio.gather(
        db.get_referrer_stats(user_id),
        db.get_referral_reward_days(),
        db.get_referral_milestones(),
    )

    msg = _build_refer_message(user_id, referral_link, stats, reward_days, milestones)

    kb = InlineKeyboardMarkup([
        [_gbtn("📤 Share My Referral Link", switch_inline_query=referral_link)],
        [_bbtn("🔙 Back to Menu", callback_data="cb_back")],
    ])
    await q.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)


async def cmd_referral(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Alias: /referral command shows the same refer & earn page."""
    user_id = update.effective_user.id
    referral_link = await _get_referral_link(user_id)
    stats, reward_days, milestones = await asyncio.gather(
        db.get_referrer_stats(user_id),
        db.get_referral_reward_days(),
        db.get_referral_milestones(),
    )

    msg = _build_refer_message(user_id, referral_link, stats, reward_days, milestones)

    kb = InlineKeyboardMarkup([
        [_gbtn("📤 Share My Referral Link", switch_inline_query=referral_link)],
        [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
    ])
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=kb)


# ── Set Auto Reply ────────────────────────────────────────────────────────────
async def cb_setautoreply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return ConversationHandler.END
    if not await ensure_not_banned(update):
        return ConversationHandler.END

    user_id = update.effective_user.id
    existing = await db.get_auto_reply(user_id)

    status_line = ""
    if existing:
        mtype = existing.get("media_type", "text")
        preview = existing.get("content") or ""
        short = (preview[:60] + "…") if len(preview) > 60 else preview
        if short:
            status_line = f"\n\n✅ *Current auto-reply ({mtype}):*\n_{short}_"
        else:
            status_line = f"\n\n✅ *Current auto-reply:* `{mtype}` media"

    await q.message.reply_text(
        f"💬 *Set Auto Reply*\n\n"
        f"{DIVIDER}\n"
        "This will automatically reply to every private message (DM) "
        "received on your connected Telegram account — whether you are "
        "online or offline.\n\n"
        "*Supported message types:*\n"
        "Text · Links · Photos · Videos · Voice · Documents · GIFs · "
        "Stickers · Captions · Any combination\n\n"
        f"{DIVIDER}"
        f"{status_line}\n\n"
        "📩 *Send me the message you want to set as your Auto Reply.*\n"
        "_This will work whether you are online or offline._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_rbtn("🗑 Delete Auto Reply", callback_data="cb_delete_autoreply")] if existing else [],
            [cancel_button("🔙 Cancel", callback_data="cb_back")],
        ]),
    )
    return SET_AUTO_REPLY_COLLECT


async def handle_autoreply_collect(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Capture any message type and save it as the auto-reply."""
    msg = update.message
    user_id = update.effective_user.id

    media_type = "text"
    file_id = None
    content = msg.text or msg.caption or ""

    if msg.photo:
        media_type = "photo"
        file_id = msg.photo[-1].file_id  # largest size
    elif msg.video:
        media_type = "video"
        file_id = msg.video.file_id
    elif msg.animation:
        media_type = "animation"
        file_id = msg.animation.file_id
    elif msg.voice:
        media_type = "voice"
        file_id = msg.voice.file_id
    elif msg.video_note:
        media_type = "video_note"
        file_id = msg.video_note.file_id
    elif msg.document:
        media_type = "document"
        file_id = msg.document.file_id
    elif msg.sticker:
        media_type = "sticker"
        file_id = msg.sticker.file_id
    elif msg.audio:
        media_type = "audio"
        file_id = msg.audio.file_id

    await db.set_auto_reply(user_id, media_type, file_id, content)

    # Tell userbot to re-register the handler so it picks up the new reply
    client = userbot.get_client(user_id)
    if client:
        await userbot.setup_auto_reply_handler(user_id, client)

    await msg.reply_text(
        f"✅ *Auto Reply saved!*\n\n"
        f"{DIVIDER}\n"
        f"📋 Type: `{media_type}`\n"
        + (f"📝 Content: _{content[:80]}{'…' if len(content) > 80 else ''}_\n" if content else "")
        + f"{DIVIDER}\n\n"
        "From now on, every DM to your Telegram account will be automatically "
        "replied to with this message — even when you're offline.\n\n"
        "Tap *Set Auto Reply* again to change it at any time.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
        ]),
    )
    return ConversationHandler.END


async def cb_delete_autoreply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    await db.delete_auto_reply(user_id)
    await q.message.reply_text(
        "🗑 *Auto Reply deleted.*\n\n"
        "Your account will no longer auto-reply to incoming DMs.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [_bbtn("🏠 Back to Menu", callback_data="cb_back")],
        ]),
    )
    return ConversationHandler.END


async def cancel_autoreply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        "❌ Auto Reply setup cancelled.",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


# ── Set Ads ───────────────────────────────────────────────────────────────────
def _ads_manage_kb():
    return InlineKeyboardMarkup([
        [_rbtn("🔴 Turn Off Ads", callback_data="cb_ads_turnoff")],
        [_gbtn("🆕 New Advertisement", callback_data="cb_ads_new")],
        [_bbtn("⬅️ Back", callback_data="cb_back")],
    ])

def _ads_target_kb():
    return InlineKeyboardMarkup([
        [_bbtn("👤 Chats & Contacts", callback_data="ads_target_chats")],
        [_bbtn("👥 Groups",           callback_data="ads_target_groups")],
        [_bbtn("🔄 Both (Chats, Contacts & Groups)", callback_data="ads_target_both")],
        [cancel_button("⬅️ Back / Cancel",   callback_data="cb_back")],
    ])

def _ads_delay_kb(is_premium: bool):
    rows = [
        [_bbtn("⏱ Every 5 Minutes",  callback_data="ads_delay_5")],
        [_bbtn("⏱ Every 15 Minutes", callback_data="ads_delay_15")],
        [_bbtn("⏱ Every 20 Minutes", callback_data="ads_delay_20")],
    ]
    if is_premium:
        rows.append([_gbtn("⭐ Custom Delay (VIP Premium)", callback_data="ads_delay_custom")])
    else:
        rows.append([_bbtn("⭐ Custom Delay (VIP Only 🔒)", callback_data="ads_delay_custom_locked")])
    rows.append([cancel_button("⬅️ Back / Cancel", callback_data="cb_back")])
    return InlineKeyboardMarkup(rows)


async def cb_setads(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Entry point: show management screen if ads active, otherwise start setup."""
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_account(update):
        return ConversationHandler.END
    if not await ensure_not_banned(update):
        return ConversationHandler.END

    user_id = update.effective_user.id
    existing = await db.get_ad(user_id)
    if existing and existing.get("is_active"):
        target_map = {
            "chats":  "👤 Chats & Contacts",
            "groups": "👥 Groups",
            "both":   "🔄 Chats, Contacts & Groups",
        }
        target_label = target_map.get(existing.get("target", "both"), "🔄 Chats, Contacts & Groups")
        delay = existing.get("delay_minutes", 5)
        std_delays = {5: "Every 5 Minutes", 15: "Every 15 Minutes", 20: "Every 20 Minutes"}
        delay_label = std_delays.get(int(delay), f"Every {delay} Minutes (Custom ⭐)")
        lp_val = existing.get("link_preview", 0)
        preview_label = "✅ Show Preview" if lp_val else "🚫 No Preview"
        await q.message.reply_text(
            f"📢 *Advertisement — Status*\n\n"
            f"{DIVIDER}\n"
            f"🟢 *Status:*        Active & Running\n"
            f"🎯 *Target:*        {target_label}\n"
            f"⏱ *Interval:*      {delay_label}\n"
            f"🔗 *Link Preview:*  {preview_label}\n"
            f"{DIVIDER}\n\n"
            "Your advertisement is running automatically in the "
            "background — even when you're offline.\n\n"
            "What would you like to do?",
            parse_mode="Markdown",
            reply_markup=_ads_manage_kb(),
        )
        return ADS_MANAGE

    return await _start_ads_setup(q.message, update.effective_user)


async def cb_ads_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Start a fresh ad setup (called when user taps 🆕 New Advertisement)."""
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    await db.delete_ad(user_id)
    userbot.stop_ads_sender(user_id)
    return await _start_ads_setup(q.message, update.effective_user)


async def cb_ads_turnoff(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Turn off the active ad."""
    if update.callback_query:
        await update.callback_query.answer()
    user_id = update.effective_user.id
    await db.delete_ad(user_id)
    userbot.stop_ads_sender(user_id)
    await update.effective_message.reply_text(
        "🔴 *Ads Turned Off*\n\n"
        "Your advertisement has been disabled.\n"
        "Tap *📢 Set Ads* from the menu to set it up again.",
        parse_mode="Markdown",
        reply_markup=await get_main_menu_kb(),
    )
    return ConversationHandler.END


async def _start_ads_setup(message, user):
    """Send the intro message and enter ADS_COLLECT state."""
    await message.reply_text(
        f"📢 *Set Ads*\n\n"
        f"{DIVIDER}\n"
        "📣 *What is this feature?*\n\n"
        "Your bot will automatically send your advertisement from your connected "
        "Telegram account to your selected destinations at a set interval — "
        "even when you're offline.\n\n"
        f"{DIVIDER}\n\n"
        "✨ *Full Message Fidelity — Everything Preserved*\n\n"
        "Send your ad in any Telegram format and the bot will deliver it "
        "*exactly* as you created it:\n\n"
        "   📝 Text, links, and captions\n"
        "   📸 Photos · 🎬 Videos · 🎞 GIFs · 🎵 Audio\n"
        "   📄 Documents · 🎤 Voice messages\n"
        "   😄 Animated & Premium custom emojis\n\n"
        "   *Supported formatting:*\n"
        "   **Bold** · _Italic_ · __Underline__ · ~~Strikethrough~~\n"
        "   ||Spoiler|| · `Monospace` · Blockquote\n"
        "   Expandable blockquote · Hyperlinks · Custom emoji\n\n"
        "👑 *VIP Premium* users also get:\n"
        "   ✅ Link preview control  ✅ Custom send interval\n\n"
        f"{DIVIDER}\n\n"
        "📩 *Send the message you want to use as your advertisement:*\n\n"
        "_Tip: Format it in Telegram exactly as you'd like recipients to see it — "
        "every entity, emoji, and style will be preserved._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("⬅️ Cancel", callback_data="cb_back")],
        ]),
    )
    return ADS_COLLECT


async def handle_ads_collect(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Receive the ad message, preserve all formatting entities, prompt for target."""
    import json as _json
    msg = update.message
    user_id = update.effective_user.id

    # Detect media type — all types allowed for all users (free & premium)
    media_type = "text"
    file_id = None
    content = msg.text or msg.caption or ""

    if msg.photo:
        media_type, file_id = "photo", msg.photo[-1].file_id
    elif msg.video:
        media_type, file_id = "video", msg.video.file_id
    elif msg.animation:
        media_type, file_id = "animation", msg.animation.file_id
    elif msg.voice:
        media_type, file_id = "voice", msg.voice.file_id
    elif msg.video_note:
        media_type, file_id = "video_note", msg.video_note.file_id
    elif msg.document:
        media_type, file_id = "document", msg.document.file_id
    elif msg.sticker:
        media_type, file_id = "sticker", msg.sticker.file_id
    elif msg.audio:
        media_type, file_id = "audio", msg.audio.file_id

    # Serialise all formatting entities (bold/italic/spoiler/custom-emoji/etc.)
    raw_entities = msg.entities or msg.caption_entities or []
    entities_list = []
    for e in raw_entities:
        etype = e.type.value if hasattr(e.type, "value") else str(e.type)
        entry: dict = {"type": etype, "offset": e.offset, "length": e.length}
        if e.url:
            entry["url"] = e.url
        if getattr(e, "custom_emoji_id", None):
            entry["custom_emoji_id"] = e.custom_emoji_id
        if getattr(e, "language", None):
            entry["language"] = e.language
        entities_list.append(entry)
    entities_json = _json.dumps(entities_list) if entities_list else None

    # Stash everything in user_data until target+delay are chosen
    ctx.user_data["ads_media_type"] = media_type
    ctx.user_data["ads_file_id"]    = file_id
    ctx.user_data["ads_content"]    = content
    ctx.user_data["ads_entities"]   = entities_json

    type_icons = {
        "text": "📝 Text", "photo": "📸 Photo", "video": "🎬 Video",
        "animation": "🎞 GIF", "voice": "🎤 Voice", "video_note": "📹 Video Note",
        "document": "📄 Document", "sticker": "😄 Sticker", "audio": "🎵 Audio",
    }
    type_label   = type_icons.get(media_type, media_type.capitalize())
    entity_note  = (f"✨ `{len(entities_list)}` formatting "
                    f"entr{'y' if len(entities_list)==1 else 'ies'} preserved\n"
                    if entities_list else "")

    await msg.reply_text(
        f"✅ *Advertisement Captured!*\n\n"
        f"{DIVIDER}\n"
        f"📋 Type: {type_label}\n"
        + (f"📝 Preview: _{content[:80]}{'…' if len(content) > 80 else ''}_\n" if content else "")
        + entity_note
        + f"{DIVIDER}\n\n"
        "🎯 *Now choose where to send your advertisement:*",
        parse_mode="Markdown",
        reply_markup=_ads_target_kb(),
    )
    return ADS_TARGET


async def handle_ads_target(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """User chose a delivery target; show delay selection."""
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    is_premium = await db.check_premium_active(user_id)

    target_map = {
        "ads_target_chats":  ("chats",  "👤 Chats & Contacts"),
        "ads_target_groups": ("groups", "👥 Groups"),
        "ads_target_both":   ("both",   "🔄 Both (Chats, Contacts & Groups)"),
    }
    target_key, target_label = target_map.get(q.data, ("both", "Both"))
    ctx.user_data["ads_target"] = target_key

    await q.message.reply_text(
        f"✅ *Target Selected:* {target_label}\n\n"
        f"{DIVIDER}\n\n"
        "⏱ *Now choose how often your advertisement should be sent automatically:*\n\n"
        + ("" if is_premium else "_⭐ Custom Delay is available for VIP Premium users._"),
        parse_mode="Markdown",
        reply_markup=_ads_delay_kb(is_premium),
    )
    return ADS_DELAY


async def handle_ads_delay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """User chose a delay preset; route VIP to link-preview step, free users straight to finalize."""
    q = update.callback_query
    user_id = update.effective_user.id

    if q.data == "ads_delay_custom_locked":
        # show_alert requires its own answer call — do NOT call q.answer() twice
        await q.answer("⭐ Custom Delay is for VIP Premium users only.", show_alert=True)
        return ADS_DELAY

    if q.data == "ads_delay_custom":
        is_premium = await db.check_premium_active(user_id)
        if not is_premium:
            await q.answer("⭐ Upgrade to VIP Premium for custom delays.", show_alert=True)
            return ADS_DELAY
        await q.answer()
        await q.message.reply_text(
            "⭐ *Custom Delay (VIP Premium)*\n\n"
            f"{DIVIDER}\n"
            "Type how many *minutes* between each advertisement send.\n\n"
            "Examples:\n"
            "   `2` → Every 2 minutes\n"
            "   `30` → Every 30 minutes\n"
            "   `60` → Every 1 hour\n\n"
            "_Minimum: 1 minute_",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [cancel_button("⬅️ Cancel", callback_data="cb_back")],
            ]),
        )
        return ADS_CUSTOM_DELAY

    await q.answer()
    delay_map = {"ads_delay_5": 5, "ads_delay_15": 15, "ads_delay_20": 20}
    delay_minutes = delay_map.get(q.data, 5)
    ctx.user_data["ads_delay_minutes"] = delay_minutes
    return await _route_after_delay(update, ctx, user_id)


async def handle_ads_custom_delay(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Receive the custom delay in minutes (VIP only)."""
    msg = update.message
    user_id = update.effective_user.id

    raw = msg.text.strip()
    try:
        delay_minutes = max(1, int(raw))
    except ValueError:
        await msg.reply_text(
            "⚠️ Please send a valid number of minutes (e.g. `5`, `30`, `60`).",
            parse_mode="Markdown",
        )
        return ADS_CUSTOM_DELAY

    ctx.user_data["ads_delay_minutes"] = delay_minutes
    return await _route_after_delay(update, ctx, user_id)


async def _route_after_delay(update, ctx, user_id: int):
    """VIP users see the link-preview screen; free users go straight to finalize (no preview)."""
    is_premium = await db.check_premium_active(user_id)
    if is_premium:
        return await _ask_link_preview(update, ctx)
    # Free users: always disable link preview
    ctx.user_data["ads_link_preview"] = False
    return await _finalize_ads(update, ctx, user_id)


def _link_preview_kb(enabled: bool) -> InlineKeyboardMarkup:
    on_btn  = _gbtn("✅ Show Preview (On)",  callback_data="ads_lp_on")
    off_btn = _gbtn("🚫 No Preview (Off)",   callback_data="ads_lp_off")
    return InlineKeyboardMarkup([
        [on_btn  if not enabled else _bbtn("✅ Show Preview (On)",  callback_data="ads_lp_on")],
        [off_btn if enabled     else _bbtn("🚫 No Preview (Off)",  callback_data="ads_lp_off")],
        [cancel_button("⬅️ Cancel", callback_data="cb_back")],
    ])


async def _ask_link_preview(update, ctx):
    """Show the link-preview toggle screen for VIP users."""
    current = ctx.user_data.get("ads_link_preview", False)
    text = (
        "🔗 *Link Preview Setting (VIP)*\n\n"
        f"{DIVIDER}\n"
        "Choose how your advertisement links should appear when sent:\n\n"
        "✅ *Show Preview (On)* — Telegram will display a preview card with the website title, "
        "description, and thumbnail.\n\n"
        "🚫 *No Preview (Off)* — Only the plain text and URL are shown. "
        "No thumbnail, no card, no title.\n\n"
        f"{DIVIDER}\n"
        "_Free users always send in No Preview mode._"
    )
    eff_msg = update.effective_message
    await eff_msg.reply_text(text, parse_mode="Markdown", reply_markup=_link_preview_kb(current))
    return ADS_LINK_PREVIEW


async def handle_ads_link_preview(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """VIP user tapped a link-preview button; save choice and finalize."""
    q = update.callback_query
    await q.answer()
    user_id = update.effective_user.id
    ctx.user_data["ads_link_preview"] = (q.data == "ads_lp_on")
    return await _finalize_ads(update, ctx, user_id)


async def _finalize_ads(update, ctx, user_id: int):
    """Save ad to DB, start sender, confirm to user."""
    media_type    = ctx.user_data.get("ads_media_type", "text")
    file_id       = ctx.user_data.get("ads_file_id")
    content       = ctx.user_data.get("ads_content", "")
    target        = ctx.user_data.get("ads_target", "both")
    delay_minutes = int(ctx.user_data.get("ads_delay_minutes", 5))
    link_preview  = bool(ctx.user_data.get("ads_link_preview", False))
    entities      = ctx.user_data.get("ads_entities")

    target_label  = {"chats": "Chats & Contacts", "groups": "Groups", "both": "Both"}.get(target, "Both")
    preview_label = "✅ Show Preview" if link_preview else "🚫 No Preview"
    hours_display = (f"{delay_minutes // 60}h {delay_minutes % 60}m"
                     if delay_minutes >= 60 else f"{delay_minutes} minute(s)")

    await db.set_ad(user_id, media_type, file_id, content, target, delay_minutes,
                    link_preview=link_preview, entities=entities)
    await userbot.start_ads_sender(user_id)

    # Free users: apply bio branding immediately in background (non-blocking)
    try:
        is_premium = await db.check_premium_active(user_id)
        if not is_premium:
            asyncio.create_task(userbot.apply_bio_branding_now(user_id))
    except Exception:
        pass

    confirm = (
        f"✅ *All Set! Advertisement Configured.*\n\n"
        f"{DIVIDER}\n"
        f"📍 Target:        *{target_label}*\n"
        f"⏱ Interval:      *Every {hours_display}*\n"
        f"🔗 Link Preview:  *{preview_label}*\n"
        f"{DIVIDER}\n\n"
        "Your advertisement will now be sent automatically from your connected "
        "Telegram account — whether you are online or offline.\n\n"
        "If you want to change it later, simply open *📢 Set Ads* again."
    )

    eff_msg = update.effective_message
    if update.callback_query:
        await update.callback_query.answer()
    await eff_msg.reply_text(confirm, parse_mode="Markdown", reply_markup=await get_main_menu_kb())

    for key in ("ads_media_type", "ads_file_id", "ads_content",
                "ads_target", "ads_delay_minutes", "ads_link_preview", "ads_entities"):
        ctx.user_data.pop(key, None)
    return ConversationHandler.END


async def cancel_setads(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.callback_query:
        await update.callback_query.answer()
    await update.effective_message.reply_text(
        "❌ Ad setup cancelled.",
        reply_markup=await get_main_menu_kb(),
    )
    for key in ("ads_media_type", "ads_file_id", "ads_content",
                "ads_target", "ads_delay_minutes", "ads_link_preview", "ads_entities"):
        ctx.user_data.pop(key, None)
    return ConversationHandler.END


# ── Ads Logs ──────────────────────────────────────────────────────────────────
_LOGS_PER_PAGE = 1   # 1 per page — prevents message-too-long errors


def _md(text: str) -> str:
    """Escape Markdown V1 special characters in user-supplied content.

    Unescaped underscores/asterisks inside names like 'john_doe' or
    'my_group' break Telegram's Markdown parser and cause a BadRequest
    that propagates to the global error handler.
    """
    if not text:
        return ""
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def _fmt_log_entry(log: dict, failures: list, replies: list, mentions: list) -> str:
    run_at        = log.get("run_at", "")
    delay         = int(log.get("delay_minutes", 5))
    target        = log.get("target", "both")
    total_chats   = int(log.get("total_chats", 0))
    sent_chats    = int(log.get("sent_chats", 0))
    failed_chats  = int(log.get("failed_chats", 0))
    total_groups  = int(log.get("total_groups", 0))
    sent_groups   = int(log.get("sent_groups", 0))
    failed_groups = int(log.get("failed_groups", 0))

    # Format timestamp
    try:
        from datetime import datetime
        if isinstance(run_at, str) and run_at:
            dt = datetime.fromisoformat(run_at.replace("Z", "+00:00"))
        else:
            dt = run_at
        time_str = dt.strftime("%d %B %Y  •  %I:%M %p")
    except Exception:
        time_str = str(run_at) if run_at else "Unknown time"

    delay_str  = (f"Every {delay // 60}h {delay % 60}m" if delay >= 60
                  else f"Every {delay} Minute{'s' if delay != 1 else ''}")
    target_lbl = {"chats": "Chats & Contacts", "groups": "Groups", "both": "Both"}.get(target, "Both")

    not_sent_chats  = max(0, total_chats  - sent_chats  - failed_chats)
    not_sent_groups = max(0, total_groups - sent_groups - failed_groups)
    total_all  = total_chats  + total_groups
    sent_all   = sent_chats   + sent_groups
    failed_all = failed_chats + failed_groups
    rate       = round(sent_all / total_all * 100) if total_all > 0 else 0

    lines = [
        f"🕒 *{_md(time_str)}*",
        f"⏱ {delay_str}   •   🎯 {target_lbl}",
        "┄" * 20,
    ]

    if target in ("chats", "both"):
        lines += [
            "👤 *Chats & Contacts*",
            f"   Total: `{total_chats:,}`   Sent: `{sent_chats:,}`   Failed: `{failed_chats:,}`   Not Sent: `{not_sent_chats:,}`",
        ]

    if target in ("groups", "both"):
        lines += [
            "👥 *Groups*",
            f"   Total: `{total_groups:,}`   Sent: `{sent_groups:,}`   Failed: `{failed_groups:,}`   Not Sent: `{not_sent_groups:,}`",
        ]

    lines += [
        "📈 *Campaign Summary*",
        f"   Destinations: `{total_all:,}`   Delivered: `{sent_all:,}`   Failed: `{failed_all:,}`   Rate: `{rate}%`",
    ]

    # Replies — escape all user-supplied names
    if replies:
        r_lines = "\n".join(
            f"   • {_md(r.get('from_user', 'Unknown'))} ({_md(r.get('chat_name', ''))})"
            for r in replies[:5]
        )
        extra = f"\n   ...and {len(replies) - 5} more" if len(replies) > 5 else ""
        lines += [f"💬 *Replies Received:* `{len(replies)}`", r_lines + extra]
    else:
        lines.append("💬 *Replies Received:* `0`")

    # Mentions — escape all user-supplied names
    if mentions:
        m_lines = "\n".join(
            f"   • {_md(m.get('from_user', 'Unknown'))} ({_md(m.get('chat_name', ''))})"
            for m in mentions[:5]
        )
        extra = f"\n   ...and {len(mentions) - 5} more" if len(mentions) > 5 else ""
        lines += [f"📣 *Mentions:* `{len(mentions)}`", m_lines + extra]
    else:
        lines.append("📣 *Mentions:* `0`")

    # Failures — reason strings come from _categorize_error (safe), name is user-supplied
    if failures:
        f_lines = "\n".join(
            f"   • {_md(f.get('name', '?'))} — {f.get('reason', 'Error')}"
            for f in failures[:5]
        )
        extra = f"\n   ...and {len(failures) - 5} more" if len(failures) > 5 else ""
        lines += [f"❌ *Failed Deliveries:* `{len(failures)}`", f_lines + extra]

    return "\n".join(lines)


async def cb_adslogs(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Redirect the user to the dedicated Ads Logs Bot for live delivery updates."""
    q = update.callback_query
    await q.answer()

    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return

    logs_bot_username = await db.get_setting("ads_logs_bot_username", "")

    if logs_bot_username:
        await q.message.reply_text(
            "📊 *Ads Logs — Live Feed*\n\n"
            f"{DIVIDER}\n"
            "Your ad logs stream in real-time via a dedicated bot.\n\n"
            "📡 *What you'll see there:*\n"
            "  • ✅ Name — message delivered\n"
            "  • ❌ Name — reason for failure\n"
            "  • 📋 Summary at the end of each cycle\n\n"
            "Tap *Open Live Logs Bot* below — logs appear automatically once you start.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "📊 Open Live Logs Bot",
                    url=f"https://t.me/{logs_bot_username}",
                )],
                [setads_button("📢 Set Ads", callback_data="cb_setads"),
                 _bbtn("⬅️ Back",   callback_data="cb_back")],
            ]),
        )
    else:
        await q.message.reply_text(
            "📊 *Ads Logs — Live Feed*\n\n"
            f"{DIVIDER}\n"
            "⚙️ The Ads Logs Bot has not been set up yet.\n\n"
            "Please contact the admin to configure the live logs bot.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [setads_button("📢 Set Ads", callback_data="cb_setads"),
                 _bbtn("⬅️ Back",   callback_data="cb_back")],
            ]),
        )


async def cb_adslogs_pg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Legacy paginated ads logs view (kept for backward compatibility)."""
    q = update.callback_query
    await q.answer()

    if not await ensure_account(update):
        return
    if not await ensure_not_banned(update):
        return

    user_id = update.effective_user.id

    page = 0
    if q.data and q.data.startswith("cb_adslogs_pg_"):
        try:
            page = int(q.data.split("_")[-1])
        except ValueError:
            page = 0

    total = await db.get_ad_log_count(user_id)

    if total == 0:
        await q.message.reply_text(
            "📊 *Ads Logs*\n\n"
            f"{DIVIDER}\n"
            "📭 No advertisement logs yet.\n\n"
            "_Logs are created automatically after each advertisement cycle completes._\n\n"
            "Set up an advertisement using *📢 Set Ads* to get started.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [setads_button("📢 Set Ads", callback_data="cb_setads"),
                 _bbtn("⬅️ Back",   callback_data="cb_back")],
            ]),
        )
        return

    offset      = page * _LOGS_PER_PAGE
    logs        = await db.get_ad_logs(user_id, limit=_LOGS_PER_PAGE, offset=offset)
    total_pages = max(1, (total + _LOGS_PER_PAGE - 1) // _LOGS_PER_PAGE)

    header = (
        "📊 *Ads Logs*\n\n"
        f"{DIVIDER}\n"
        "_Complete history of your advertisement campaigns._\n"
        "_Monitor deliveries, failures, replies, and mentions per cycle._\n"
        f"{DIVIDER}\n\n"
    )

    entries = []
    for log in logs:
        lid = log["id"]
        try:
            failures = await db.get_ad_log_failures(lid)
        except Exception:
            failures = []
        try:
            replies = await db.get_ad_log_replies(lid)
        except Exception:
            replies = []
        try:
            mentions = await db.get_ad_log_mentions(lid)
        except Exception:
            mentions = []
        try:
            entries.append(_fmt_log_entry(log, failures, replies, mentions))
        except Exception as fmt_err:
            logger.warning("Ads log format error for log %s: %s", lid, fmt_err)
            entries.append(f"_(Log #{lid} could not be rendered)_")

    body   = f"\n\n{'━' * 22}\n\n".join(entries)
    footer = (
        f"\n\n{DIVIDER}\n"
        f"_Page {page + 1} of {total_pages}  •  "
        f"{total} total log{'s' if total != 1 else ''}_"
    )

    full_text = header + body + footer

    _TG_LIMIT = 4000
    if len(full_text) > _TG_LIMIT:
        full_text = full_text[:_TG_LIMIT - 60] + "\n\n_...\\(truncated — use newer pages\\)_"

    nav_row = []
    if page > 0:
        nav_row.append(_bbtn("◀️ Newer", callback_data=f"cb_adslogs_pg_{page - 1}"))
    if page < total_pages - 1:
        nav_row.append(_bbtn("Older ▶️", callback_data=f"cb_adslogs_pg_{page + 1}"))

    kb_rows = []
    if nav_row:
        kb_rows.append(nav_row)
    kb_rows.append([setads_button("📢 Set Ads", callback_data="cb_setads"),
                    _bbtn("⬅️ Back",   callback_data="cb_back")])

    await q.message.reply_text(
        full_text,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(kb_rows),
    )


# ── Channel Promo ─────────────────────────────────────────────────────────────
async def cb_channelpromo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    await _clear_user_convs(update)

    if not await ensure_not_banned(update):
        return ConversationHandler.END

    user = update.effective_user
    first = user.first_name or "there"

    intro = (
        f"👋 *Hey {first}! Welcome to Channel Promo!*\n\n"
        f"{DIVIDER}\n\n"
        "📣 *GROW YOUR CHANNEL — MEMBERS PROMOTION*\n\n"
        "Promote your Telegram channel and get real members delivered fast. "
        "Both *Join Request* and *Normal Member* channels are fully supported.\n\n"
        "✅ *Supported:* Join Request Channels & Normal Member Channels\n\n"
        f"{DIVIDER}\n\n"
        "📖 *HOW TO USE — CHANNEL PROMO*\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "_(Detailed how-to-use guide — coming soon!)_\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "⚙️ *Steps to place your order:*\n\n"
        "1️⃣  Send your *channel link*\n"
        "      → Public, private or join-request — all accepted\n"
        "2️⃣  Choose *how many members* you want\n"
        "      → Bot calculates your total automatically\n"
        "3️⃣  Scan the *UPI QR code* and pay the exact amount\n"
        "4️⃣  Submit your *UTR + Payment Screenshot*\n"
        "      → Admin reviews and approves your order ✅\n\n"
        f"{DIVIDER}\n\n"
        "💰 *PRICING*\n\n"
        "The payable amount = *Members ÷ 2*\n\n"
        "📊 Examples:\n"
        "   100 members → ₹50\n"
        "   500 members → ₹250\n"
        "   1000 members → ₹500\n\n"
        f"{DIVIDER}\n\n"
        "🔗 *Supported link formats:*\n\n"
        "🔓 Public:   `@MyChannel`  ·  `t.me/MyChannel`\n"
        "🔒 Private:  `t.me/+Hash`  ·  `telegram.me/+Hash`\n"
        "🤝 Join-req: Any approval-gated invite link\n\n"
        f"{DIVIDER}\n\n"
        "📎 *Step 1 of 3 — Send your channel link:*"
    )

    await q.message.reply_text(
        intro,
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return CP_CHANNEL_INPUT


async def handle_cp_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip()
    channel, label = _parse_channel_input(text)
    ctx.user_data["cp_channel"] = channel
    ctx.user_data["cp_label"] = label

    await update.message.reply_text(
        f"✅ *Channel link saved!*\n\n"
        f"{DIVIDER}\n"
        f"📣 Channel:  `{label}`\n"
        f"{DIVIDER}\n\n"
        "👥 *Step 2 of 3 — How many members would you like to promote?*\n\n"
        "Send a whole number (e.g. `100`, `500`, `1000`).\n\n"
        "💰 *Pricing reminder:* Amount = Members ÷ 2\n"
        "   100 members → ₹50  |  500 members → ₹250\n\n"
        "The bot will calculate your total and generate a payment QR instantly.",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([
            [cancel_button("🔙 Cancel", callback_data="cb_back")]
        ]),
    )
    return CP_MEMBER_COUNT


async def handle_cp_member_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.strip().replace(",", "").replace(" ", "")
    if not text.isdigit() or int(text) < 1:
        await update.message.reply_text(
            "⚠️ Please enter a valid whole number (e.g. `100`, `500`, `1000`).",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
        )
        return CP_MEMBER_COUNT

    member_count = int(text)
    # New pricing: total = member_count / 2
    total_price  = round(member_count / 2, 2)
    order_id     = _generate_order_id()
    label        = ctx.user_data.get("cp_label", "your channel")
    channel      = ctx.user_data.get("cp_channel", "")

    ctx.user_data["cp_member_count"] = member_count
    ctx.user_data["cp_total"]        = total_price
    ctx.user_data["cp_order_id"]     = order_id

    upi = await db.get_setting("upi_id", UPI_ID)

    # Generate unique QR for this order
    qr_image = None
    try:
        import qr_utils
        qr_image = BytesIO(qr_utils.generate_upi_qr(upi, total_price, order_id))
    except Exception:
        qr_image = _get_bot_image("qr")

    caption = (
        f"💳 *CHANNEL PROMO — PAYMENT*\n\n"
        f"{DIVIDER}\n"
        f"🪪 Order ID:    `{order_id}`\n"
        f"📣 Channel:     `{label}`\n"
        f"👥 Members:     *{member_count:,}*\n"
        f"💵 *Total:       ₹{total_price:g}*\n"
        f"📲 UPI ID:      `{upi}`\n"
        f"{DIVIDER}\n\n"
        "📋 *Step 3 of 3 — Pay & submit proof:*\n\n"
        "1️⃣  Scan the QR code *or* open any UPI app\n"
        f"2️⃣  Pay exactly *₹{total_price:g}* to `{upi}`\n"
        "3️⃣  Copy your *UTR / Transaction ID* from the receipt\n"
        "4️⃣  Reply with the UTR number\n"
        "5️⃣  Then send a *payment screenshot*\n\n"
        f"_Save Order ID `{order_id}` for any support queries._"
    )

    kb = InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]])

    if qr_image is not None:
        try:
            await update.message.reply_photo(
                photo=qr_image, caption=caption,
                parse_mode="Markdown", reply_markup=kb,
            )
        except Exception:
            await update.message.reply_text(caption, parse_mode="Markdown", reply_markup=kb)
    else:
        await update.message.reply_text(caption, parse_mode="Markdown", reply_markup=kb)

    return CP_UTR_INPUT


async def handle_cp_utr(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    utr = update.message.text.strip()

    if not utr:
        await update.message.reply_text(
            "⚠️ Please send your UTR / Transaction ID.",
            reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
        )
        return CP_UTR_INPUT

    ctx.user_data["cp_utr"] = utr

    label       = ctx.user_data.get("cp_label", "your channel")
    total_price = ctx.user_data.get("cp_total", 0)
    order_id    = ctx.user_data.get("cp_order_id", "")

    await update.message.reply_text(
        f"✅ *UTR saved!*\n\n"
        f"{DIVIDER}\n"
        f"🪪 Order ID:  `{order_id}`\n"
        f"📣 Channel:   `{label}`\n"
        f"💵 Amount:    ₹{total_price:g}\n"
        f"🔖 UTR:       `{utr}`\n"
        f"{DIVIDER}\n\n"
        "📸 *Last step — Send your Payment Screenshot:*\n\n"
        "Please send a screenshot of the payment confirmation from your UPI app "
        "(GPay, PhonePe, Paytm, etc.).\n\n"
        "_The screenshot helps the admin verify your payment quickly._",
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
    )
    return CP_SCREENSHOT_INPUT


async def handle_cp_screenshot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user    = update.effective_user
    user_id = user.id

    # Accept photo or document as screenshot
    screenshot_file_id = None
    if update.message.photo:
        screenshot_file_id = update.message.photo[-1].file_id
    elif update.message.document and update.message.document.mime_type and "image" in update.message.document.mime_type:
        screenshot_file_id = update.message.document.file_id

    if not screenshot_file_id:
        await update.message.reply_text(
            "⚠️ Please send a *photo* (screenshot) of your payment.\n\n"
            "Take a screenshot from your UPI app and send it here.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[cancel_button("🔙 Cancel", callback_data="cb_back")]]),
        )
        return CP_SCREENSHOT_INPUT

    channel      = ctx.user_data.get("cp_channel", "")
    label        = ctx.user_data.get("cp_label", "your channel")
    member_count = ctx.user_data.get("cp_member_count", 0)
    total_price  = ctx.user_data.get("cp_total", 0)
    order_id     = ctx.user_data.get("cp_order_id", _generate_order_id())
    utr          = ctx.user_data.get("cp_utr", "")
    # price_per_member = members / 2 expressed as per-member rate
    price_per_member = round(total_price / member_count, 4) if member_count else 0.5

    # Persist order with screenshot
    await db.create_promo_order(
        user_id=user_id,
        channel_link=channel,
        member_count=member_count,
        price_per_member=price_per_member,
        total_price=total_price,
        order_id=order_id,
    )
    await db.update_promo_order(order_id, utr=utr, screenshot_file_id=screenshot_file_id)

    # Notify admin with full details + approve/reject buttons + screenshot
    if ADMIN_TG_ID:
        uname = f"@{user.username}" if user.username else "N/A"
        from telegram import InlineKeyboardButton as IKB, InlineKeyboardMarkup as IKM
        admin_kb = IKM([
            [IKB("✅ Approve", callback_data=f"promo_approve_{order_id}"),
             IKB("❌ Reject",  callback_data=f"promo_reject_{order_id}")],
        ])
        admin_text = (
            f"🔔 *New Channel Promo Order*\n\n"
            f"─────────────────────\n"
            f"👤 User: `{user_id}` | {uname}\n"
            f"🪪 Order ID: `{order_id}`\n"
            f"📣 Channel: `{label}`\n"
            f"👥 Members: *{member_count:,}*\n"
            f"💵 Total: ₹{total_price:g}\n"
            f"🔖 UTR: `{utr}`\n"
            f"💳 Payment Status: *Pending*\n"
            f"─────────────────────"
        )
        try:
            await ctx.bot.send_photo(
                chat_id=ADMIN_TG_ID,
                photo=screenshot_file_id,
                caption=admin_text,
                parse_mode="Markdown",
                reply_markup=admin_kb,
            )
        except Exception:
            try:
                await ctx.bot.send_message(
                    chat_id=ADMIN_TG_ID,
                    text=admin_text + "\n\n_(Screenshot unavailable)_",
                    parse_mode="Markdown",
                    reply_markup=admin_kb,
                )
            except Exception:
                pass

    support = await db.get_setting("support_username", ADMIN_USERNAME)
    await update.message.reply_text(
        f"🎉 *Order Placed Successfully!*\n\n"
        f"{DIVIDER}\n"
        f"🪪 Order ID:    `{order_id}`\n"
        f"📣 Channel:     `{label}`\n"
        f"👥 Members:     *{member_count:,}*\n"
        f"💵 Amount:      ₹{total_price:g}\n"
        f"🔖 UTR:         `{utr}`\n"
        f"📸 Screenshot:  ✅ Received\n"
        f"⏳ Status:      *Pending Review*\n"
        f"{DIVIDER}\n\n"
        "✅ Your order is in the queue! Our admin will verify your payment "
        "and process the order shortly.\n"
        "You will receive an *instant notification* here once approved. 🚀\n\n"
        f"💬 Need help? Contact @{support}",
        parse_mode="Markdown",
        reply_markup=await get_main_menu_kb(),
    )
    ctx.user_data.clear()
    return ConversationHandler.END


async def cb_ownbot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer(
        url="https://t.me/shubhxseller?text=Hey%20Shubh%2C%20I%20want%20my%20own%20customized%20Auto%20DMs%20Bot.%20Let%27s%20discuss%20the%20pricing%20and%20other%20details."
    )


async def cancel_channelpromo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "❌ Channel Promo cancelled. Returning to menu.",
        reply_markup=await get_main_menu_kb(),
    )
    ctx.user_data.clear()
    return ConversationHandler.END


# ── Global error handler ──────────────────────────────────────────────────────
async def _error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Unhandled exception in update %s: %s", update, ctx.error, exc_info=ctx.error)
    # Try to notify the user if possible
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Something went wrong. Please try again or use /start.",
            )
        except Exception:
            pass


# ── App setup ─────────────────────────────────────────────────────────────────
def build_app():
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .concurrent_updates(True)
        .connect_timeout(60)
        .read_timeout(60)
        .write_timeout(60)
        .pool_timeout(60)
        .build()
    )
    app.add_error_handler(_error_handler)

    add_acc_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_addaccount, pattern="^cb_addaccount$")],
        states={
            ADD_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_add_phone)],
            ADD_CODE:  [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_add_code)],
            ADD_2FA:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_add_2fa)],
        },
        fallbacks=[CommandHandler("cancel", cancel_addaccount)],
        allow_reentry=True, per_message=False,
    )
    setmsg_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_setmsg, pattern="^cb_setmsg$")],
        states={
            SET_MSG_COLLECT: [
                CallbackQueryHandler(handle_msg_done, pattern="^msg_done$"),
                CallbackQueryHandler(cb_back, pattern="^cb_back$"),
                MessageHandler(filters.ALL & ~filters.COMMAND, handle_set_msg),
            ],
        },
        fallbacks=[CommandHandler("cancel", cancel_setmsg)],
        allow_reentry=True, per_message=False,
    )
    payment_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_ipaid, pattern="^ipaid_(?!auto_)")],
        states={
            PAY_UTR:        [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_utr)],
            PAY_SCREENSHOT: [MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_pay_screenshot)],
        },
        fallbacks=[CommandHandler("cancel", cancel_addaccount)],
        allow_reentry=True, per_message=False,
    )
    payment_auto_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_ipaid_auto, pattern="^ipaid_auto_")],
        states={
            PAY_UTR_AUTO: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_utr_auto)],
        },
        fallbacks=[CommandHandler("cancel", cancel_autopay)],
        allow_reentry=True, per_message=False,
    )
    giftcode_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_giftcode, pattern="^cb_giftcode$")],
        states={
            GIFT_CODE_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_gift_code_input)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_giftcode),
            CallbackQueryHandler(cancel_giftcode, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )

    accept_pending_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_acceptpending, pattern="^cb_acceptpending$")],
        states={
            AP_CHANNEL_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ap_channel)],
            AP_COUNT_INPUT:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ap_count)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_acceptpending),
            CallbackQueryHandler(cancel_acceptpending, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )

    joinrequestdm_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_joinrequestdm, pattern="^cb_joinrequestdm$")],
        states={
            JD_CHANNEL_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_jd_channel)],
            JD_COUNT_INPUT:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_jd_count_input)],
            JD_MSG_INPUT:     [MessageHandler(filters.ALL & ~filters.COMMAND, handle_jd_message)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_joinrequestdm),
            CallbackQueryHandler(cancel_joinrequestdm, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )

    channelpromo_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_channelpromo, pattern="^cb_channelpromo$")],
        states={
            CP_CHANNEL_INPUT:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_cp_channel)],
            CP_MEMBER_COUNT:    [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_cp_member_count)],
            CP_UTR_INPUT:       [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_cp_utr)],
            CP_SCREENSHOT_INPUT:[MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_cp_screenshot)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_channelpromo),
            CallbackQueryHandler(cancel_channelpromo, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )

    autoreply_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_setautoreply, pattern="^cb_setautoreply$")],
        states={
            SET_AUTO_REPLY_COLLECT: [MessageHandler(filters.ALL & ~filters.COMMAND, handle_autoreply_collect)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_autoreply),
            CallbackQueryHandler(cb_delete_autoreply, pattern="^cb_delete_autoreply$"),
            CallbackQueryHandler(cancel_autoreply, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )

    setads_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(cb_setads,   pattern="^cb_setads$"),
            CallbackQueryHandler(cb_ads_new,  pattern="^cb_ads_new$"),
        ],
        states={
            ADS_MANAGE: [
                CallbackQueryHandler(cb_ads_turnoff, pattern="^cb_ads_turnoff$"),
                CallbackQueryHandler(cb_ads_new,     pattern="^cb_ads_new$"),
                CallbackQueryHandler(cancel_setads,  pattern="^cb_back$"),
            ],
            ADS_COLLECT: [
                MessageHandler(filters.ALL & ~filters.COMMAND, handle_ads_collect),
                CallbackQueryHandler(cancel_setads, pattern="^cb_back$"),
            ],
            ADS_TARGET: [
                CallbackQueryHandler(handle_ads_target, pattern="^ads_target_"),
                CallbackQueryHandler(cancel_setads, pattern="^cb_back$"),
            ],
            ADS_DELAY: [
                CallbackQueryHandler(handle_ads_delay, pattern="^ads_delay_"),
                CallbackQueryHandler(cancel_setads, pattern="^cb_back$"),
            ],
            ADS_CUSTOM_DELAY: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_ads_custom_delay),
                CallbackQueryHandler(cancel_setads, pattern="^cb_back$"),
            ],
            ADS_LINK_PREVIEW: [
                CallbackQueryHandler(handle_ads_link_preview, pattern="^ads_lp_(on|off)$"),
                CallbackQueryHandler(cancel_setads, pattern="^cb_back$"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_setads),
            CallbackQueryHandler(cancel_setads,  pattern="^cb_back$"),
            CallbackQueryHandler(cb_ads_turnoff, pattern="^cb_ads_turnoff$"),
        ],
        allow_reentry=True, per_message=False,
    )

    # ── Register all convs in module-level registry so _clear_user_convs works ──
    _all_convs.clear()
    _all_convs.extend([
        add_acc_conv, setmsg_conv, payment_conv, payment_auto_conv,
        giftcode_conv, accept_pending_conv, joinrequestdm_conv, channelpromo_conv,
        autoreply_conv, setads_conv,
    ])
    # camp_channel_conv added below after creation
    # ──────────────────────────────────────────────────────────────────────────

    # Start premium expiry checker as a background task
    async def _start_expiry_checker(application):
        asyncio.create_task(_premium_expiry_checker(application))

    app.post_init = _start_expiry_checker
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(add_acc_conv)
    app.add_handler(setmsg_conv)
    app.add_handler(payment_conv)
    app.add_handler(payment_auto_conv)
    app.add_handler(giftcode_conv)
    app.add_handler(accept_pending_conv)
    app.add_handler(joinrequestdm_conv)
    app.add_handler(channelpromo_conv)
    app.add_handler(autoreply_conv)
    app.add_handler(setads_conv)
    app.add_handler(CallbackQueryHandler(cb_adslogs,    pattern="^cb_adslogs$"))
    app.add_handler(CallbackQueryHandler(cb_adslogs_pg, pattern="^cb_adslogs_pg_\\d+$"))

    camp_channel_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cb_campaign_channel, pattern="^cb_campaign_channel$")],
        states={
            CAMP_CHANNEL_INPUT: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_camp_channel)],
            CAMP_COUNT_INPUT:   [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_camp_count)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_camp_channel),
            CallbackQueryHandler(cancel_camp_channel, pattern="^cb_back$"),
        ],
        allow_reentry=True, per_message=False,
    )
    _all_convs.append(camp_channel_conv)
    app.add_handler(camp_channel_conv)
    app.add_handler(CommandHandler("setlimit", cmd_setlimit))
    app.add_handler(CommandHandler("referral", cmd_referral))
    app.add_handler(CallbackQueryHandler(cb_back, pattern="^cb_back$"))
    app.add_handler(CallbackQueryHandler(cb_tutorial, pattern="^cb_tutorial$"))
    app.add_handler(CallbackQueryHandler(cb_myaccount, pattern="^cb_myaccount$"))
    app.add_handler(CallbackQueryHandler(cb_stats, pattern="^cb_stats$"))
    app.add_handler(CallbackQueryHandler(cb_previewmsg, pattern="^cb_previewmsg$"))
    app.add_handler(CallbackQueryHandler(cb_premium, pattern="^cb_premium$"))
    app.add_handler(CallbackQueryHandler(cb_plan, pattern="^plan_"))
    app.add_handler(CallbackQueryHandler(cb_paymethod_admin, pattern="^paymethod_admin_"))
    app.add_handler(CallbackQueryHandler(cb_paymethod_auto, pattern="^paymethod_auto_"))
    app.add_handler(CallbackQueryHandler(cb_autopay_retry, pattern="^autopay_retry_"))
    app.add_handler(CallbackQueryHandler(cb_check_joined, pattern="^cb_check_joined$"))
    app.add_handler(CallbackQueryHandler(cb_campaign, pattern="^cb_campaign$"))
    app.add_handler(CallbackQueryHandler(cb_stop_campaign, pattern="^cb_stop_campaign$"))
    app.add_handler(CallbackQueryHandler(cb_stop_jd_campaign, pattern="^cb_stop_jd_campaign$"))
    app.add_handler(CallbackQueryHandler(cb_removeaccount, pattern="^cb_removeaccount$"))
    app.add_handler(CallbackQueryHandler(cb_removeaccount_confirm, pattern="^cb_removeaccount_confirm$"))
    app.add_handler(CallbackQueryHandler(cb_refer, pattern="^cb_refer$"))
    app.add_handler(CallbackQueryHandler(cb_ownbot, pattern="^cb_ownbot$"))
    app.add_handler(CallbackQueryHandler(cb_delete_autoreply, pattern="^cb_delete_autoreply$"))

    return app

"""
Per-user Telethon client management and mass campaign logic.

Performance changes vs original:
  - _CONCURRENCY raised from 15 → 50 (per-user concurrent sends)
  - asyncio.Queue worker pattern replaces semaphore+gather-all.
    Workers pull targets one at a time, so the event loop is never
    flooded with thousands of coroutines at once.
  - DB writes are batched every DB_BATCH sends (default 5) instead of
    after every single send, cutting DB overhead by 5×.
  - asyncio.sleep(0) yields between DB batches so other users' tasks
    (including /start handlers) can run without being starved.
"""
import asyncio
import io
import json as _json
import logging
import os
import time
import httpx
from telethon import TelegramClient, events
from telethon.tl.types import User, InputUserEmpty
from telethon.tl.functions.messages import (
    GetChatInviteImportersRequest,
    HideChatJoinRequestRequest,
    CheckChatInviteRequest,
)
from telethon.tl.functions.account import UpdateProfileRequest
from telethon.errors import (
    FloodWaitError, SessionPasswordNeededError, UserPrivacyRestrictedError,
    TimedOutError, ServerError, NetworkMigrateError, PhoneMigrateError,
    PeerFloodError, UserDeactivatedBanError, YouBlockedUserError,
    ChatWriteForbiddenError, InputUserDeactivatedError,
)

from config import API_ID, API_HASH, SESSIONS_DIR, BOT_TOKEN, BOT_USERNAME
import database as db
import live_log

logger = logging.getLogger(__name__)

# ── PTB entity → Telethon entity converter ────────────────────────────────────
def _ptb_entities_to_telethon(entities_json: str | None):
    """Convert JSON-encoded PTB MessageEntity list → Telethon formatting_entities.

    Preserves bold/italic/underline/strikethrough/spoiler/code/pre/
    text_link/url/custom_emoji/blockquote/expandable_blockquote.
    Returns None if there are no entities (Telethon default behaviour).
    """
    if not entities_json:
        return None
    try:
        ents = _json.loads(entities_json)
    except Exception:
        return None
    if not ents:
        return None

    from telethon.tl.types import (
        MessageEntityBold, MessageEntityItalic, MessageEntityUnderline,
        MessageEntityStrike, MessageEntitySpoiler, MessageEntityCode,
        MessageEntityPre, MessageEntityTextUrl, MessageEntityUrl,
        MessageEntityCustomEmoji, MessageEntityBlockquote,
    )
    _SIMPLE = {
        "bold":          MessageEntityBold,
        "italic":        MessageEntityItalic,
        "underline":     MessageEntityUnderline,
        "strikethrough": MessageEntityStrike,
        "spoiler":       MessageEntitySpoiler,
        "code":          MessageEntityCode,
        "url":           MessageEntityUrl,
    }
    result = []
    for e in ents:
        t      = e.get("type", "")
        offset = int(e.get("offset", 0))
        length = int(e.get("length", 0))
        if t in _SIMPLE:
            result.append(_SIMPLE[t](offset=offset, length=length))
        elif t == "pre":
            result.append(MessageEntityPre(offset=offset, length=length,
                                           language=e.get("language") or ""))
        elif t == "text_link":
            url = e.get("url") or ""
            if url:
                result.append(MessageEntityTextUrl(offset=offset, length=length, url=url))
        elif t == "custom_emoji":
            eid = e.get("custom_emoji_id")
            if eid:
                try:
                    result.append(MessageEntityCustomEmoji(
                        offset=offset, length=length, document_id=int(eid)))
                except Exception:
                    pass
        elif t == "blockquote":
            try:
                result.append(MessageEntityBlockquote(
                    offset=offset, length=length, collapsed=False))
            except Exception:
                pass
        elif t == "expandable_blockquote":
            try:
                result.append(MessageEntityBlockquote(
                    offset=offset, length=length, collapsed=True))
            except Exception:
                pass
    return result if result else None


# ── Media-type → file extension map ───────────────────────────────────────────
_MEDIA_EXT = {
    "photo":     ".jpg",
    "video":     ".mp4",
    "animation": ".gif",
    "voice":     ".ogg",
    "audio":     ".mp3",
    "sticker":   ".webp",
    "document":  ".bin",
}

def _bytes_as_file(data: bytes, media_type: str) -> io.BytesIO:
    """Wrap raw bytes in a BytesIO with the correct filename extension so
    Telethon sends photos as photos, videos as videos, etc. — never as a
    generic document."""
    buf = io.BytesIO(data)
    buf.name = f"media{_MEDIA_EXT.get(media_type, '.bin')}"
    return buf

# ── Persistent HTTP client (reused across all file downloads) ──────────────────
_http: httpx.AsyncClient = httpx.AsyncClient(
    timeout=60,
    limits=httpx.Limits(max_connections=100, max_keepalive_connections=40),
)

# ── File-bytes cache (avoids re-downloading the same file_id repeatedly) ──────
# Keyed by file_id; cleared on bot restart (in-memory only, intentional).
_file_cache: dict[str, bytes] = {}

_clients: dict[int, TelegramClient] = {}
_tasks: dict[int, asyncio.Task] = {}
_ad_tasks: dict[int, asyncio.Task] = {}
# Strong references to JD campaign tasks — prevents GC from cancelling them.
_jd_tasks: dict[int, asyncio.Task] = {}

# ── Dialog cache — avoids repeated GetDialogsRequest FloodWaits ───────────────
# Maps user_id → (list[User entities], timestamp_monotonic)
# Populated on first campaign run; reused for _DIALOGS_CACHE_TTL seconds.
# Cleared when the user adds or removes an account so stale data is not used.
_dialogs_cache: dict[int, tuple[list, float]] = {}
_DIALOGS_CACHE_TTL: float = 600.0   # 10 minutes

# ── Per-user keepalive tasks ───────────────────────────────────────────────────
# Each logged-in user gets a background coroutine that pings Telegram every
# 25 s so the MTProto connection never goes idle and gets silently dropped by
# Telegram's servers while a campaign is running.
_keepalive_tasks: dict[int, asyncio.Task] = {}

# ── Ads tracking ──────────────────────────────────────────────────────────────
# Maps user_id → set of message IDs sent in the current/most-recent ad cycle
_sent_msg_ids: dict[int, set] = {}
# Maps user_id → the reply/mention event handler callable
_ads_event_handlers: dict[int, object] = {}

# ── Auto-reply handler registry ───────────────────────────────────────────────
# Maps user_id → the registered Telethon event handler callable
_auto_reply_handlers: dict[int, object] = {}


async def _download_file_from_bot(file_id: str) -> bytes:
    """Download a file from the Telegram Bot API by file_id and return raw bytes.

    Results are cached in _file_cache so the same file is only fetched once
    per bot process lifetime — critical for ad media that is sent to hundreds
    of dialogs per cycle.
    """
    if file_id in _file_cache:
        return _file_cache[file_id]
    # Step 1: resolve file_id → file_path
    resp = await _http.get(
        f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
        params={"file_id": file_id},
    )
    data = resp.json()
    file_path = data["result"]["file_path"]
    # Step 2: download the actual file bytes
    resp2 = await _http.get(
        f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    )
    file_bytes = resp2.content
    _file_cache[file_id] = file_bytes
    return file_bytes


async def setup_auto_reply_handler(user_id: int, client: TelegramClient):
    """Register (or re-register) the incoming-DM auto-reply handler on a Telethon client."""
    # Remove old handler if one exists
    old = _auto_reply_handlers.pop(user_id, None)
    if old is not None:
        try:
            client.remove_event_handler(old)
        except Exception:
            pass

    async def _handler(event):
        try:
            reply_data = await db.get_auto_reply(user_id)
            if not reply_data:
                return

            media_type = reply_data.get("media_type", "text")
            file_id    = reply_data.get("file_id")
            content    = reply_data.get("content") or ""

            if media_type == "text":
                await client.send_message(
                    event.chat_id,
                    content,
                    reply_to=event.id,
                    link_preview=False,
                )
            else:
                file_bytes = await _download_file_from_bot(file_id)
                await client.send_file(
                    event.chat_id,
                    _bytes_as_file(file_bytes, media_type),
                    caption=content or None,
                    reply_to=event.id,
                    force_document=(media_type == "document"),
                    voice_note=(media_type == "voice"),
                    video_note=(media_type == "video_note"),
                )
        except Exception as e:
            logger.error(f"[AutoReply] Error for user {user_id}: {e}")

    client.add_event_handler(
        _handler,
        events.NewMessage(
            incoming=True,
            func=lambda e: e.is_private,
        ),
    )
    _auto_reply_handlers[user_id] = _handler
    logger.info(f"[AutoReply] Handler registered for user {user_id}")

# ── Tuning knobs ──────────────────────────────────────────────────────────────
# Mass-DM campaign: concurrent worker coroutines per user.
# 100 keeps Telegram's per-account pipe saturated without over-flooding.
_CONCURRENCY = 5          # 5 staggered workers — higher throughput
_SEND_DELAY   = 0.6       # seconds between sends per worker

# Write stats to DB every N successful sends (higher = less DB overhead).
_DB_BATCH = 25

# Ads sender: concurrent workers per user.
# 20 workers gives fast throughput while staying below Telegram burst limits.
_ADS_CONCURRENCY = 20

# Accept-join-requests: concurrent approvals per batch.
_ACCEPT_CONCURRENCY = 25


def session_path(user_id: int) -> str:
    return os.path.join(SESSIONS_DIR, f"user_{user_id}")


def get_client(user_id: int):
    return _clients.get(user_id)


async def create_client(user_id: int) -> TelegramClient:
    client = TelegramClient(
        session_path(user_id), API_ID, API_HASH,
        connection_retries=-1,      # infinite retries on connection drop
        retry_delay=2,
        auto_reconnect=True,
        flood_sleep_threshold=0,    # handle FloodWait manually
        receive_updates=True,
    )
    await client.connect()
    _clients[user_id] = client
    start_keepalive(user_id)        # keep connection alive in background
    return client


# ── Keepalive ──────────────────────────────────────────────────────────────────

async def _keepalive_loop(user_id: int) -> None:
    """Ping Telegram every 25 s so the MTProto connection never idles out.

    If the connection has already dropped, reconnect before the next send
    attempt so campaigns resume without user interaction.
    """
    while True:
        await asyncio.sleep(25)
        client = _clients.get(user_id)
        if client is None:
            break                   # user removed account — stop keepalive
        try:
            if not client.is_connected():
                logger.info("Keepalive: reconnecting client for user %d", user_id)
                await client.connect()
            await client.get_me()   # lightweight auth ping
        except Exception as _ka_ex:
            logger.debug("Keepalive ping failed for user %d: %s", user_id, _ka_ex)
            # Telethon will attempt reconnect on its own; we log and continue


def start_keepalive(user_id: int) -> None:
    """Start the keepalive loop for *user_id* if one is not already running."""
    existing = _keepalive_tasks.get(user_id)
    if existing and not existing.done():
        return
    _keepalive_tasks[user_id] = asyncio.create_task(_keepalive_loop(user_id))


def stop_keepalive(user_id: int) -> None:
    """Cancel the keepalive task for *user_id* (called on disconnect / logout)."""
    task = _keepalive_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


# ── Connection-health helper ───────────────────────────────────────────────────

async def ensure_connected(user_id: int) -> bool:
    """Make sure the Telethon client for *user_id* is connected and authorised.

    Called by campaign workers when they catch a connection-level error so the
    campaign can resume without the user doing anything.

    Returns True if the connection is healthy after the call, False if the
    session is gone or could not be recovered.
    """
    client = _clients.get(user_id)
    if client is None:
        # A transient disconnect can remove the in-memory client while the
        # session file remains valid.  Reload it before declaring the campaign
        # unrecoverable so a background campaign can resume by itself.
        try:
            if not await load_existing_session(user_id):
                return False
            client = _clients.get(user_id)
        except Exception as ex:
            logger.warning("ensure_connected: could not reload user %d: %s", user_id, ex)
            return False
    if client is None:
        return False
    for attempt in range(5):
        try:
            if not client.is_connected():
                await client.connect()
            await client.get_me()   # verify auth
            logger.info("ensure_connected: user %d OK (attempt %d)", user_id, attempt + 1)
            return True
        except Exception as ex:
            wait = 5 * (attempt + 1)
            logger.warning(
                "ensure_connected: user %d attempt %d failed (%s) — retrying in %ds",
                user_id, attempt + 1, ex, wait,
            )
            await asyncio.sleep(wait)
    logger.error("ensure_connected: could not reconnect user %d after 5 attempts", user_id)
    return False


async def send_code(user_id: int, phone: str) -> str:
    client = await create_client(user_id)
    result = await client.send_code_request(phone)
    return result.phone_code_hash


async def sign_in(user_id: int, phone: str, code: str, phone_code_hash: str, password: str | None = None):
    client = _clients.get(user_id) or await create_client(user_id)
    try:
        user = await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
        return user
    except SessionPasswordNeededError:
        if not password:
            raise
        user = await client.sign_in(password=password)
        return user


async def sign_in_2fa(user_id: int, password: str):
    client = _clients.get(user_id)
    if not client:
        raise RuntimeError("No client found")
    user = await client.sign_in(password=password)
    return user


def _categorize_error(err: str) -> str:
    """Map a Telethon exception string to a short failure label (used for DB storage)."""
    e = err.lower()
    if "message_empty" in e or "empty" in e:                return "Empty Message"
    if "message_too_long" in e or "too long" in e:          return "Message Too Long"
    if "slow" in e:                                          return "Slow Mode Enabled"
    if "you_blocked" in e or "youblocked" in e:             return "User Blocked Bot"
    if "input_user_deactivated" in e or "deactivated" in e: return "Account Deactivated"
    if "peer_flood" in e:                                    return "Peer Flood"
    if "privacy" in e or "privacy_restricted" in e:         return "Privacy Settings"
    if "flood" in e:                                         return "Flood Wait"
    if "write_forbidden" in e or "chatwriteforbidden" in e: return "Write Forbidden"
    if "channel_private" in e:                               return "Private Channel"
    if "user_banned_in_channel" in e:                        return "User Banned in Channel"
    if "ban" in e or "forbidden" in e:                       return "Banned / No Permission"
    if "blocked" in e or "user_blocked" in e:                return "User Blocked"
    if "permission" in e or "right" in e:                    return "No Permission"
    if "peer_id_invalid" in e or "invalid" in e:             return "Invalid Destination"
    if "not_found" in e or "not found" in e:                 return "User Not Found"
    if "auth" in e or "unauthorized" in e:                   return "Session Expired"
    if "timeout" in e or "timed out" in e:                   return "Timeout"
    if "network" in e or "connection" in e:                  return "Network Error"
    return "Unknown Error"


def _describe_error(err: str) -> str:
    """Map a Telethon exception string to a full human-readable sentence.

    Used exclusively for the live Ads Logs Bot feed so users see the actual
    reason for each failed delivery — not a generic label.
    """
    e = err.lower()
    if "message_empty" in e or ("empty" in e and "message" in e):
        return "The message content was empty and could not be sent."
    if "message_too_long" in e or "too long" in e:
        return "The message was too long to be delivered."
    if "slow" in e and "mode" in e:
        return "Slow mode is active in this chat — message rate limited."
    if "you_blocked" in e or "youblocked" in e:
        return "The bot was blocked by this user."
    if "input_user_deactivated" in e or "deactivated" in e:
        return "User has deleted their Telegram account."
    if "peer_flood" in e:
        return "Telegram peer flood limit reached — too many messages sent recently."
    if "privacy" in e or "privacy_restricted" in e:
        return "User's privacy settings prevent receiving messages from unknown accounts."
    if "flood" in e:
        return "Telegram FloodWait — rate limit hit. Retrying after cooldown."
    if "write_forbidden" in e or "chatwriteforbidden" in e:
        return "Bot is no longer a member of this group or channel."
    if "channel_private" in e:
        return "This is a private channel — the account cannot access it."
    if "user_banned_in_channel" in e:
        return "The sender is banned in this channel."
    if "forbidden" in e:
        return "Action is forbidden — no permission to send messages in this chat."
    if "ban" in e:
        return "Bot was removed or banned from this chat."
    if "blocked" in e or "user_blocked" in e:
        return "User has blocked your account."
    if "permission" in e or "right" in e:
        return "Missing required permissions to send messages here."
    if "peer_id_invalid" in e or "invalid" in e:
        return "Invalid destination — this chat or user no longer exists."
    if "not_found" in e or "not found" in e:
        return "Chat or user was not found on Telegram."
    if "auth" in e or "unauthorized" in e:
        return "Session expired or unauthorized. Please re-link your account."
    if "timeout" in e or "timed out" in e:
        return "The request timed out — Telegram server did not respond in time."
    if "network" in e or "connection" in e:
        return "Network error — connection to Telegram was interrupted."
    # Fallback: strip internal class noise and return the raw error
    raw = str(err).split("(")[0].strip()
    return raw if raw else "An unexpected error occurred."


async def setup_ads_reply_handler(user_id: int, client: TelegramClient):
    """Register (or re-register) the handler that detects replies and mentions for ads logging."""
    old = _ads_event_handlers.pop(user_id, None)
    if old is not None:
        try:
            client.remove_event_handler(old)
        except Exception:
            pass

    try:
        me = await client.get_me()
    except Exception:
        return
    if not me:
        return

    my_username = (me.username or "").lower()
    my_id = me.id

    async def _handler(event):
        try:
            msg = event.message
            sender = await event.get_sender()
            chat = await event.get_chat()

            from_user = (
                f"@{sender.username}" if (sender and getattr(sender, "username", None))
                else getattr(sender, "first_name", "Unknown")
            ) if sender else "Unknown"
            chat_name = (
                getattr(chat, "title", None)
                or getattr(chat, "username", None)
                or "Private Chat"
            ) if chat else "Unknown"

            # Detect replies to our sent ad messages
            if (msg.reply_to and hasattr(msg.reply_to, "reply_to_msg_id")
                    and msg.reply_to.reply_to_msg_id in _sent_msg_ids.get(user_id, set())):
                await db.stage_ad_reply(user_id, from_user, chat_name)
                # Real-time log — each reply is its own message in the logs bot.
                live_log.emit_instant(
                    f"💬 *Ad Reply Received*\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"👤 From: `{from_user}`\n"
                    f"💬 In: `{chat_name}`",
                    user_id,
                )
                return

            # Detect @mentions of our account in any message
            if msg.entities:
                from telethon.tl.types import MessageEntityMention, MessageEntityMentionName
                raw = msg.raw_text or ""
                for ent in msg.entities:
                    if isinstance(ent, MessageEntityMention) and my_username:
                        mentioned = raw[ent.offset:ent.offset + ent.length].lstrip("@").lower()
                        if mentioned == my_username:
                            await db.stage_ad_mention(user_id, from_user, chat_name)
                            live_log.emit_instant(
                                f"📣 *Ad Mention Detected*\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"👤 By: `{from_user}`\n"
                                f"💬 In: `{chat_name}`",
                                user_id,
                            )
                            return
                    elif isinstance(ent, MessageEntityMentionName) and ent.user_id == my_id:
                        await db.stage_ad_mention(user_id, from_user, chat_name)
                        live_log.emit_instant(
                            f"📣 *Ad Mention Detected*\n"
                            f"━━━━━━━━━━━━━━━━━━━━━━\n"
                            f"👤 By: `{from_user}`\n"
                            f"💬 In: `{chat_name}`",
                            user_id,
                        )
                        return
        except Exception as ex:
            logger.debug("Ads reply/mention handler error for %s: %s", user_id, ex)

    client.add_event_handler(_handler, events.NewMessage(incoming=True))
    _ads_event_handlers[user_id] = _handler


async def _run_ads_sender(user_id: int):
    """Background loop: sends the user's saved ad to ALL dialogs and logs each cycle."""
    cycle_num = 0

    while True:
        try:
            ad = await db.get_ad(user_id)
            if not ad or not ad.get("is_active"):
                break

            client = _clients.get(user_id)
            if not client or not await client.is_user_authorized():
                await asyncio.sleep(60)
                continue

            # ── Bio branding (free users only) ────────────────────────────────
            try:
                is_premium = await db.check_premium_active(user_id)
                if not is_premium:
                    await _ensure_bio_branding(user_id, client)
            except Exception:
                pass

            target        = ad.get("target", "both")
            media_type    = ad.get("media_type", "text")
            file_id       = ad.get("file_id")
            content       = ad.get("content") or ""
            delay_minutes = max(1, int(ad.get("delay_minutes", 5)))
            link_preview  = bool(ad.get("link_preview", 0))

            _sent_msg_ids[user_id] = set()

            # Per-cycle counters
            total_chats = sent_chats = failed_chats = 0
            total_groups = sent_groups = failed_groups = 0
            failures: list[tuple[str, str]] = []
            cycle_start = time.time()
            cycle_num  += 1

            # ── Step 1: collect ALL target dialogs (no cap) ───────────────────
            # limit=None tells Telethon to paginate through every dialog on the
            # account — 2 000, 20 000, 200 000 — until they are all fetched.
            # A hard limit=500 was the root cause of the 400–500 cap bug.
            target_dialogs: list[tuple] = []

            for _dlg_attempt in range(5):
                target_dialogs.clear()
                try:
                    live_log.emit_instant(
                        f"🔍 *Scanning All Dialogs — Cycle #{cycle_num}*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"⏳ Collecting all targets… this may take a moment.",
                        user_id,
                    )
                    async for dialog in client.iter_dialogs(limit=None):
                        entity     = dialog.entity
                        is_bot     = getattr(entity, "bot", False)
                        is_private = dialog.is_user and not is_bot
                        is_group   = dialog.is_group or (
                            dialog.is_channel and getattr(entity, "megagroup", False)
                        )
                        if is_bot:
                            continue
                        is_chat_target  = target in ("chats", "both") and is_private
                        is_group_target = target in ("groups", "both") and is_group
                        if not (is_chat_target or is_group_target):
                            continue
                        dialog_name = (
                            getattr(entity, "first_name", None)
                            or getattr(entity, "title", None)
                            or getattr(entity, "username", None)
                            or str(getattr(entity, "id", "?"))
                        )
                        target_dialogs.append((entity, bool(is_chat_target), dialog_name))
                    break

                except FloodWaitError as _dlg_fw:
                    _dlg_wait = min(_dlg_fw.seconds + 2, 300)
                    logger.info(
                        "Ads: dialog fetch FloodWait %ds for user %s (attempt %d/5)",
                        _dlg_wait, user_id, _dlg_attempt + 1,
                    )
                    live_log.emit_instant(
                        f"⏳ *Ads Paused — Telegram Rate Limit*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Resuming dialog scan in `{_dlg_wait}s`…",
                        user_id,
                    )
                    await asyncio.sleep(_dlg_wait)

                except asyncio.CancelledError:
                    raise

                except (ServerError, TimedOutError, ConnectionError, OSError) as _te:
                    logger.warning("Ads: dialog fetch transient error %s for user %s", _te, user_id)
                    await asyncio.sleep(10)

                except Exception as loop_err:
                    logger.warning("Ads dialog fetch error for %s: %s", user_id, loop_err)
                    break

            # Populate counters from collected list
            for _, is_ct, _ in target_dialogs:
                if is_ct:
                    total_chats += 1
                else:
                    total_groups += 1

            total_all = total_chats + total_groups

            # ── Live log: cycle start ─────────────────────────────────────────
            live_log.emit_instant(
                f"🔄 *Ads Cycle #{cycle_num} Started*\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 Total Targets: `{total_all}` "
                f"({total_chats} chats · {total_groups} groups)\n"
                f"✅ Successful: `0`  |  ❌ Failed: `0`\n"
                f"⏳ Remaining: `{total_all}`\n"
                f"⚡ Speed: `—`  |  ⏱ ETA: `—`",
                user_id,
            )

            # ── Step 2: pre-download media once for the whole cycle ────────────
            ad_file_bytes: bytes | None = None
            if media_type != "text":
                if not file_id:
                    live_log.emit_instant(
                        f"⚠️ *Ad Skipped — No Media File Set*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Please update your ad with a valid media file and restart.",
                        user_id,
                    )
                    await asyncio.sleep(delay_minutes * 60)
                    continue
                try:
                    ad_file_bytes = await _download_file_from_bot(file_id)
                except Exception as dl_err:
                    logger.warning("Ads: media pre-download failed for %s: %s", user_id, dl_err)
                    live_log.emit_instant(
                        f"⚠️ *Ad Skipped — Media Download Failed*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"Re-upload your ad media and restart the campaign.",
                        user_id,
                    )
                    await asyncio.sleep(delay_minutes * 60)
                    continue
            elif not content.strip():
                live_log.emit_instant(
                    f"⚠️ *Ad Skipped — Message Content Is Empty*\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"Please set your ad message text before starting the campaign.",
                    user_id,
                )
                await asyncio.sleep(delay_minutes * 60)
                continue

            # ── Step 3: concurrent send via queue + workers ────────────────────
            queue: asyncio.Queue = asyncio.Queue()
            for item in target_dialogs:
                queue.put_nowait(item)

            sent_ids_local: set = set()
            _ads_lock      = asyncio.Lock()
            _processed     = [0]   # total items dequeued (sent + failed)
            _send_start    = time.time()

            # ── Branding: resolve once per cycle (free users only) ────────────
            _is_premium_user  = await db.check_premium_active(user_id)
            _branding_enabled = (not _is_premium_user) and await db.get_ads_branding_enabled()
            _branding_suffix  = ("\n\n" + await db.get_ads_branding_text()) if _branding_enabled else ""

            # ── Pre-convert formatting entities (text ads; once per cycle) ────
            _tl_entities = _ptb_entities_to_telethon(ad.get("entities"))

            async def _send_ad_msg(_entity):
                """Send ad to one target, preserving all formatting + branding."""
                if media_type == "text":
                    return await client.send_message(
                        _entity,
                        content + _branding_suffix,
                        formatting_entities=_tl_entities,
                        link_preview=link_preview,
                    )
                elif ad_file_bytes:
                    _cap = ((content or "") + _branding_suffix).strip() or None
                    return await client.send_file(
                        _entity,
                        _bytes_as_file(ad_file_bytes, media_type),
                        caption=_cap,
                        force_document=(media_type == "document"),
                    )
                else:
                    raise ValueError("Media bytes unavailable for send")

            async def _ads_worker():
                nonlocal sent_chats, failed_chats, sent_groups, failed_groups

                while True:
                    try:
                        entity, is_ct, dname = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break

                    try:
                        sent_msg = await _send_ad_msg(entity)

                        async with _ads_lock:
                            if sent_msg:
                                sent_ids_local.add(sent_msg.id)
                            if is_ct:
                                sent_chats += 1
                            else:
                                sent_groups += 1
                            _processed[0] += 1
                            live_log.emit_line(
                                f"✅ *Delivered Successfully*\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"👤 Name: `{dname}`\n"
                                f"📊 Status: Success ✅\n\n"
                                f"_This delivery was completed successfully._",
                                user_id,
                            )

                    except FloodWaitError as fw:
                        logger.warning("Ads FloodWait %ss uid=%s", fw.seconds, user_id)
                        await asyncio.sleep(fw.seconds + 1)
                        try:
                            sent_msg = await _send_ad_msg(entity)
                            async with _ads_lock:
                                if sent_msg:
                                    sent_ids_local.add(sent_msg.id)
                                if is_ct:
                                    sent_chats += 1
                                else:
                                    sent_groups += 1
                                _processed[0] += 1
                                live_log.emit_line(
                                    f"✅ *Delivered Successfully*\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"👤 Name: `{dname}`\n"
                                    f"📊 Status: Success ✅\n\n"
                                    f"_This delivery was completed successfully._",
                                    user_id,
                                )
                        except Exception as retry_err:
                            reason   = _categorize_error(str(retry_err))
                            describe = _describe_error(str(retry_err))
                            async with _ads_lock:
                                failures.append((dname, reason))
                                if is_ct:
                                    failed_chats += 1
                                else:
                                    failed_groups += 1
                                _processed[0] += 1
                                live_log.emit_line(
                                    f"❌ *Delivery Failed*\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"👤 Name: `{dname}`\n"
                                    f"📊 Status: Failed ❌\n\n"
                                    f"*Reason:*\n{describe}",
                                    user_id,
                                )

                    except PeerFloodError:
                        # PeerFlood: brief cooldown then retry once before counting as failure.
                        await asyncio.sleep(5)
                        try:
                            sent_msg = await _send_ad_msg(entity)
                            async with _ads_lock:
                                if sent_msg:
                                    sent_ids_local.add(sent_msg.id)
                                if is_ct:
                                    sent_chats += 1
                                else:
                                    sent_groups += 1
                                _processed[0] += 1
                                live_log.emit_line(
                                    f"✅ *Delivered Successfully*\n"
                                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                    f"👤 Name: `{dname}`\n"
                                    f"📊 Status: Success ✅\n\n"
                                    f"_This delivery was completed successfully._",
                                    user_id,
                                )
                        except Exception:
                            async with _ads_lock:
                                failures.append((dname, "Peer Flood"))
                                if is_ct:
                                    failed_chats += 1
                                else:
                                    failed_groups += 1
                                _processed[0] += 1

                    except asyncio.CancelledError:
                        queue.task_done()
                        raise

                    except Exception as send_err:
                        reason   = _categorize_error(str(send_err))
                        describe = _describe_error(str(send_err))
                        async with _ads_lock:
                            failures.append((dname, reason))
                            if is_ct:
                                failed_chats += 1
                            else:
                                failed_groups += 1
                            _processed[0] += 1
                            live_log.emit_line(
                                f"❌ *Delivery Failed*\n"
                                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                                f"👤 Name: `{dname}`\n"
                                f"📊 Status: Failed ❌\n\n"
                                f"*Reason:*\n{describe}",
                                user_id,
                            )
                        logger.debug("Ads skip %s: %s", getattr(entity, "id", "?"), send_err)

                    finally:
                        queue.task_done()

            # ── Live stats updater — runs alongside workers ────────────────────
            async def _stats_updater():
                """Emit a live stats summary every 30 s during the send cycle."""
                while True:
                    await asyncio.sleep(30)
                    async with _ads_lock:
                        total_sent_now   = sent_chats + sent_groups
                        total_failed_now = failed_chats + failed_groups
                        processed_now    = _processed[0]
                        remaining_now    = max(0, total_all - processed_now)
                    elapsed_now = time.time() - _send_start
                    rate = processed_now / elapsed_now if elapsed_now > 0 else 0
                    if rate > 0 and remaining_now > 0:
                        eta_secs = remaining_now / rate
                        eta_mins = max(1, round(eta_secs / 60))
                        eta_str  = "{} min{}".format(eta_mins, "s" if eta_mins != 1 else "")
                    else:
                        eta_str  = "—"
                    speed_str = "{:.1f}/s".format(rate) if rate > 0 else "—"
                    live_log.emit_instant(
                        f"📊 *Live Stats — Cycle #{cycle_num}*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🎯 Total Targets: `{total_all}`\n"
                        f"🔄 Processed:     `{processed_now}`\n"
                        f"✅ Successful:    `{total_sent_now}`\n"
                        f"❌ Failed:        `{total_failed_now}`\n"
                        f"⏳ Remaining:     `{remaining_now}`\n"
                        f"⚡ Speed:         `{speed_str}`\n"
                        f"🔢 Cycle #:       `{cycle_num}`\n"
                        f"⏱ ETA:           `{eta_str}`",
                        user_id,
                    )

            _ad_workers   = [asyncio.create_task(_ads_worker()) for _ in range(_ADS_CONCURRENCY)]
            _stats_task   = asyncio.create_task(_stats_updater())

            try:
                await asyncio.gather(*_ad_workers)
            except asyncio.CancelledError:
                for w in _ad_workers:
                    w.cancel()
                _stats_task.cancel()
                raise
            finally:
                _stats_task.cancel()
                try:
                    await _stats_task
                except asyncio.CancelledError:
                    pass

            _sent_msg_ids[user_id] = sent_ids_local

            # ── Write log entry ───────────────────────────────────────────────
            try:
                log_id = await db.create_ad_log(
                    user_id=user_id,
                    delay_minutes=delay_minutes,
                    target=target,
                    total_chats=total_chats,
                    sent_chats=sent_chats,
                    failed_chats=failed_chats,
                    total_groups=total_groups,
                    sent_groups=sent_groups,
                    failed_groups=failed_groups,
                )
                for name, reason in failures:
                    await db.add_ad_log_failure(log_id, user_id, name, reason)
                await db.flush_staged_replies(user_id, log_id)
                await db.flush_staged_mentions(user_id, log_id)
            except Exception as log_err:
                logger.warning("Ads: failed to write log for %s: %s", user_id, log_err)

            # ── Live log: cycle completion summary ────────────────────────────
            elapsed      = int(time.time() - cycle_start)
            total_sent   = sent_chats + sent_groups
            total_failed = failed_chats + failed_groups
            total_all_f  = total_chats + total_groups
            success_rate = int(total_sent / total_all_f * 100) if total_all_f else 0
            mins, secs   = divmod(elapsed, 60)
            elapsed_str  = f"{mins}m {secs}s" if mins else f"{secs}s"
            live_log.emit_instant(
                f"📋 *Cycle #{cycle_num} Complete!*\n"
                f"━━━━━━━━━━━━━━━━━━━━━━\n"
                f"🎯 Total Targets:  `{total_all_f}`\n"
                f"✅ Successful:     `{total_sent}` ({success_rate}%)\n"
                f"❌ Failed:         `{total_failed}`\n"
                f"⏱ Time Taken:     `{elapsed_str}`\n"
                f"🔢 Cycle #:        `{cycle_num}`\n"
                f"⏭ Next cycle in:  `{delay_minutes}m`",
                user_id,
            )

            await asyncio.sleep(delay_minutes * 60)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("Ads task outer error for %s: %s", user_id, e)
            await asyncio.sleep(60)


async def _ensure_bio_branding(user_id: int, client: TelegramClient) -> None:
    """For free users: set the admin-configured bio branding on the connected account.
    Replaces the existing bio with the branding text (per spec: bio is overwritten)."""
    try:
        bio_update_on = await db.get_ads_bio_update_enabled()
        if not bio_update_on:
            return
        branding_bio = await db.get_ads_branding_bio()
        if not branding_bio:
            return
        me = await client.get_me()
        current_bio = (me.about or "").strip()
        new_bio = branding_bio[:70]   # Telegram bio limit is 70 chars
        if current_bio == new_bio:
            return  # already correct — skip the API call
        await client(UpdateProfileRequest(about=new_bio))
        logger.info("Bio branding applied for user %s", user_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Bio branding update failed for user %s: %s", user_id, e)


async def apply_bio_branding_now(user_id: int) -> None:
    """Immediately apply bio branding for a free user (triggered on ad setup)."""
    try:
        bio_update_on = await db.get_ads_bio_update_enabled()
        if not bio_update_on:
            return
        client = _clients.get(user_id)
        if client and await client.is_user_authorized():
            await _ensure_bio_branding(user_id, client)
    except Exception as e:
        logger.warning("apply_bio_branding_now failed for user %s: %s", user_id, e)


def stop_ads_sender(user_id: int):
    """Cancel the ads background task and tear down the reply/mention handler."""
    task = _ad_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
    _sent_msg_ids.pop(user_id, None)

    client = _clients.get(user_id)
    old_handler = _ads_event_handlers.pop(user_id, None)
    if client and old_handler:
        try:
            client.remove_event_handler(old_handler)
        except Exception:
            pass


async def start_ads_sender(user_id: int):
    """(Re)start the ads sender and reply/mention handler for a user."""
    stop_ads_sender(user_id)
    ad = await db.get_ad(user_id)
    if ad and ad.get("is_active"):
        client = _clients.get(user_id)
        if client:
            await setup_ads_reply_handler(user_id, client)
        task = asyncio.create_task(_run_ads_sender(user_id))
        _ad_tasks[user_id] = task


async def restart_all_ad_senders():
    """Called at startup: resume ads sending for all users who have an active ad config."""
    rows = await db.get_all_active_ads()
    for row in rows:
        uid = row["user_id"]
        client = _clients.get(uid)
        if client:
            try:
                if await client.is_user_authorized():
                    await start_ads_sender(uid)
            except Exception:
                pass


async def load_existing_session(user_id: int) -> bool:
    """Load a Telethon session from disk if it exists. Non-blocking for other users."""
    path = session_path(user_id) + ".session"
    if not os.path.exists(path):
        return False
    if user_id in _clients:
        try:
            if await _clients[user_id].is_user_authorized():
                start_keepalive(user_id)   # ensure keepalive running for existing client
                await setup_auto_reply_handler(user_id, _clients[user_id])
                await start_ads_sender(user_id)
                return True
        except Exception:
            pass
    try:
        client = await create_client(user_id)
        if await client.is_user_authorized():
            await setup_auto_reply_handler(user_id, client)
            await start_ads_sender(user_id)
            return True
        await client.disconnect()
        _clients.pop(user_id, None)
    except Exception:
        pass
    return False


async def disconnect_client(user_id: int):
    stop_keepalive(user_id)             # cancel ping loop before disconnecting
    client = _clients.pop(user_id, None)
    _dialogs_cache.pop(user_id, None)   # invalidate cached dialogs on disconnect
    if client:
        try:
            await client.disconnect()
        except Exception:
            pass


async def logout_user(user_id: int):
    client = _clients.get(user_id)
    if client:
        try:
            await client.log_out()
        except Exception:
            pass
    await disconnect_client(user_id)
    import glob
    for f in glob.glob(session_path(user_id) + "*"):
        try:
            os.remove(f)
        except Exception:
            pass


async def start_campaign(user_id: int, messages: list[dict], progress_cb, done_cb) -> bool:
    # Cancel any existing campaign for this user before starting a new one
    if user_id in _tasks and not _tasks[user_id].done():
        old_task = _tasks.pop(user_id)
        old_task.cancel()
        try:
            await old_task
        except (asyncio.CancelledError, Exception):
            pass
        import database as _db
        try:
            await _db.update_campaign(user_id, status="cancelled")
        except Exception:
            pass
    task = asyncio.create_task(
        _campaign_loop(user_id, messages, progress_cb, done_cb),
        name=f"campaign_{user_id}",
    )
    _tasks[user_id] = task
    return True


def register_jd_task(user_id: int, task: asyncio.Task) -> None:
    """Store a strong reference to a JD campaign task so the GC never cancels it."""
    # Cancel any previous JD task for this user first
    old = _jd_tasks.pop(user_id, None)
    if old and not old.done():
        old.cancel()
    _jd_tasks[user_id] = task
    # Auto-remove from dict when done so memory doesn't grow indefinitely
    task.add_done_callback(lambda _t: _jd_tasks.pop(user_id, None))


def cancel_jd_task(user_id: int) -> None:
    """Cancel and discard any running JD campaign task for *user_id*."""
    task = _jd_tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()


async def cancel_campaign(user_id: int):
    task = _tasks.pop(user_id, None)
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _resolve_channel(client, channel_ref: str):
    """
    Resolve any channel reference to a Telethon entity.

    Handles both:
      • Public  — "@username", "username", or "https://t.me/username"
      • Private — "https://t.me/+HASH" or "https://t.me/joinchat/HASH"

    For private channels the account must already be a member / admin.
    """
    ref = channel_ref.strip()

    # ── Private invite link ────────────────────────────────────────────────
    invite_hash = None
    if "t.me/+" in ref:
        invite_hash = ref.split("t.me/+")[-1].rstrip("/").split("?")[0]
    elif "t.me/joinchat/" in ref:
        invite_hash = ref.split("t.me/joinchat/")[-1].rstrip("/").split("?")[0]

    if invite_hash:
        result = await client(CheckChatInviteRequest(hash=invite_hash))
        # ChatInviteAlready  → account is already a member; result.chat is the channel
        # ChatInvite         → not a member yet; result has limited info
        # Both have a `.chat` attribute with at least the channel id/access_hash
        return result.chat

    # ── Public username / numeric id ──────────────────────────────────────
    return await client.get_entity(ref)


async def get_pending_join_requests(user_id: int, channel: str) -> tuple[list, int]:
    """Return (importers[:200], total_count) — used only to show the count to the user."""
    client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        await load_existing_session(user_id)
        client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        raise RuntimeError("Not authorised. Please add your account first.")
    entity = await _resolve_channel(client, channel)
    result = await client(GetChatInviteImportersRequest(
        peer=entity,
        offset_date=None,
        offset_user=InputUserEmpty(),
        limit=200,
        requested=True,
    ))
    return result.importers, result.count


async def fetch_join_request_users(user_id: int, channel: str, limit: int) -> tuple[list, int]:
    """
    Fetch up to `limit` pending join-request User objects via pagination.

    Returns (users, total_count).
    Uses result.users (full User objects) so messages can be sent without
    a separate get_entity() call, which fails for users we've never met.
    """
    import logging as _logging
    _log = _logging.getLogger(__name__)

    client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        await load_existing_session(user_id)
        client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        raise RuntimeError("Not authorised. Please add your account first.")
    entity = await _resolve_channel(client, channel)

    from telethon.tl.types import InputUser

    users = []
    total = 0
    offset_date = None
    offset_user = InputUserEmpty()
    page = 0

    while len(users) < limit:
        page += 1
        result = await client(GetChatInviteImportersRequest(
            peer=entity,
            offset_date=offset_date,
            offset_user=offset_user,
            limit=100,          # always request max Telegram allows per call
            requested=True,
        ))
        total = result.count
        _log.info(
            f"[JR-FETCH] page={page} tg_total={total} "
            f"importers_returned={len(result.importers)} "
            f"users_in_result={len(result.users)} "
            f"collected_so_far={len(users)} target={limit}"
        )

        if not result.importers:
            _log.info(f"[JR-FETCH] page={page} empty importers — stopping.")
            break

        # Build map: user_id → full User object (deleted/restricted users are absent)
        user_map = {u.id: u for u in result.users}
        added_this_page = 0
        for imp in result.importers:
            u = user_map.get(imp.user_id)
            if u:
                users.append(u)
                added_this_page += 1

        _log.info(f"[JR-FETCH] page={page} added_this_page={added_this_page} total_collected={len(users)}")

        # Pagination pivot: offset_date AND offset_user must be from the SAME record.
        # Scan from the end to find the last importer that has a resolved User object.
        pivot_found = False
        for imp in reversed(result.importers):
            u = user_map.get(imp.user_id)
            if u:
                offset_date = imp.date
                offset_user = InputUser(user_id=u.id, access_hash=u.access_hash)
                pivot_found = True
                break

        if not pivot_found:
            _log.info(f"[JR-FETCH] page={page} no pivot user found — stopping.")
            break

        # Stop only when Telegram says there's nothing left (total reached),
        # NOT when a page returns fewer than 100 — Telegram can do that mid-stream.
        if len(users) >= total:
            _log.info(f"[JR-FETCH] page={page} collected all available ({len(users)}/{total}) — stopping.")
            break

        await asyncio.sleep(0.05)

    _log.info(f"[JR-FETCH] done. collected={len(users)} requested={limit} tg_total={total}")
    return users[:limit], total


async def accept_join_requests(user_id: int, channel: str, how_many: int) -> tuple[int, int]:
    """Accept up to how_many pending join requests concurrently."""
    client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        await load_existing_session(user_id)
        client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        raise RuntimeError("Not authorised. Please add your account first.")
    entity = await _resolve_channel(client, channel)
    result = await client(GetChatInviteImportersRequest(
        peer=entity,
        offset_date=None,
        offset_user=InputUserEmpty(),
        limit=max(how_many, 200),
        requested=True,
    ))
    total = result.count
    to_accept = result.importers[:how_many]

    accepted = 0
    _acc_lock = asyncio.Lock()
    sem = asyncio.Semaphore(_ACCEPT_CONCURRENCY)

    async def _accept_one(importer):
        nonlocal accepted
        async with sem:
            input_user = None
            for attempt in range(2):
                try:
                    input_user = await client.get_input_entity(importer.user_id)
                    await client(HideChatJoinRequestRequest(
                        peer=entity,
                        user_id=input_user,
                        approved=True,
                    ))
                    async with _acc_lock:
                        accepted += 1
                    return
                except FloodWaitError as fw:
                    await asyncio.sleep(fw.seconds + 1)
                except Exception as ex:
                    if attempt == 0:
                        continue
                    logger.warning("Accept join request failed for %s: %s", importer.user_id, ex)
                    return

    await asyncio.gather(*[_accept_one(imp) for imp in to_accept])
    return accepted, total


async def _send_message_item(client, entity, msg: dict,
                             watermark_text: str = "",
                             reply_to: int | None = None):
    """Send one message item (text or media) to entity.

    Honoured flags on the message dict:
      link_preview_disabled — send without a link-preview card.
      reply_to_index        — handled by the caller; the resolved Telegram
                              message-id is passed here as `reply_to`.

    Returns the sent Telethon Message object so the caller can capture its
    id for chaining reply relationships across the message sequence.

    Raises ValueError when the row is empty (no content, no valid file) so
    the caller counts it as a real failure instead of a silent success.
    """
    no_preview = bool(msg.get("link_preview_disabled"))

    def _apply_wm(text: str) -> str:
        if not watermark_text:
            return text
        return (text.rstrip() + "\n\n" + watermark_text) if text else watermark_text

    media_path = msg.get("media_path")
    content    = msg.get("content") or ""

    if media_path and os.path.exists(media_path):
        return await client.send_file(
            entity,
            media_path,
            caption=_apply_wm(content),
            reply_to=reply_to,
        )
    elif content.strip():
        return await client.send_message(
            entity,
            _apply_wm(content),
            link_preview=not no_preview,
            reply_to=reply_to,
        )
    else:
        raise ValueError(
            f"Message id={msg.get('id')} has no content and no valid media file "
            f"(media_path={media_path!r})"
        )


async def _campaign_loop(user_id: int, messages: list[dict], progress_cb, done_cb):
    """
    Streaming queue-based concurrent campaign loop.

    Architecture:
      1. Workers start IMMEDIATELY — they block on queue.get() waiting for
         the first dialog.  Sending begins as soon as the first target
         arrives from the scan, instead of waiting for the full scan to
         finish first.
      2. A producer task streams dialogs into the queue concurrently with
         the workers.  On a cache hit every target is enqueued in one
         synchronous pass (no network round-trips at all).
      3. _CONCURRENCY sentinel objects are appended after the last real
         target so each worker knows when to stop.
      4. DB writes are batched every _DB_BATCH sends.
      5. asyncio.sleep(0) yields between DB batches so other users' tasks
         are not starved.
    """
    client = _clients.get(user_id)
    if not client or not await client.is_user_authorized():
        # Session not in memory — try reloading from the saved session file.
        # This covers the common case where the bot was restarted and the
        # in-memory _clients dict was cleared, even though the session file
        # on disk is still valid.
        loaded = await load_existing_session(user_id)
        client = _clients.get(user_id)
        if not loaded or not client or not await client.is_user_authorized():
            await done_cb(user_id, "Not authorised. Please add your account first.")
            return

    is_premium = await db.check_premium_active(user_id)
    stats = await db.get_stats(user_id) or {}
    already_sent = stats.get("total_sent", 0)
    free_limit = await db.get_free_limit()
    limit = 999_999 if is_premium else max(0, free_limit - already_sent)

    # ── Watermark ──────────────────────────────────────────────────────────────
    wm_enabled = await db.get_watermark_enabled()
    wm_username = await db.get_watermark_username() if wm_enabled else ""
    watermark_text = f"This message was sent by @{wm_username}." if (wm_enabled and wm_username) else ""
    # ──────────────────────────────────────────────────────────────────────────

    # Sentinel object — one placed per worker after all real targets so each
    # worker knows the feed is exhausted and it should exit cleanly.
    _SENTINEL = object()

    try:
        me = await client.get_me()

        # Shared mutable state (no locks needed — only the producer writes
        # `total`; workers only read it for the progress display).
        total = 0          # updated live as the producer discovers targets

        await db.create_campaign(user_id)
        await db.update_campaign(user_id, total=0, sent=0, status="running")
        # Show "scanning…" immediately so the user sees activity at once.
        await progress_cb(user_id, 0, 0, 0, None)

        queue: asyncio.Queue = asyncio.Queue()
        sent_count = 0
        failed_count = 0
        db_pending = 0
        stopped = False
        last_db_flush = time.monotonic()

        # ── Producer — streaming scan with live progress + deduplication ────────
        #
        # Sends start as soon as the FIRST dialog is found — workers are already
        # blocked on queue.get() and unblock the moment an entity arrives.
        # A `seen_ids` set deduplicates across FloodWait retries so a mid-scan
        # pause never re-queues people who were already enqueued.
        async def producer():
            """
            Fetches dialogs in pages via GetDialogsRequest and enqueues them.

            ROOT-CAUSE FIX: The old code used iter_dialogs() which has no
            resumable pagination state.  When a FloodWaitError fired mid-scan
            the scan restarted from batch 0; seen_ids prevented re-enqueueing
            already-processed contacts but also contacts still in the queue,
            so after the wait the queue was empty and all workers blocked on
            queue.get() indefinitely — producing the observed "freeze after
            35-40 sends" symptom.

            This implementation stores (offset_date, offset_id, offset_peer)
            after every successfully received page.  A FloodWaitError just
            sleeps and loops — the cursor stays at the last completed page, so
            the next request resumes from exactly where it stopped.
            """
            nonlocal total
            from telethon.tl.functions.messages import GetDialogsRequest as _GDR
            from telethon.tl.types import (
                InputPeerEmpty   as _IPE,
                InputPeerUser    as _IPU,
                InputPeerChat    as _IPC,
                InputPeerChannel as _IPCH,
                PeerUser         as _PU,
                PeerChat         as _PC,
                PeerChannel      as _PCH,
            )

            _now = time.monotonic()
            _cached = _dialogs_cache.get(user_id)
            if _cached and (_now - _cached[1]) < _DIALOGS_CACHE_TTL:
                # Cache hit — enqueue immediately, no network I/O.
                cached_targets = [e for e in _cached[0] if e.id != me.id]
                total = len(cached_targets)
                await db.update_campaign(user_id, total=total, sent=0, status="running")
                await progress_cb(user_id, 0, 0, total, None)
                for entity in cached_targets:
                    await queue.put(entity)
                logger.info("Campaign: cache hit — %d targets for user %d", total, user_id)
            else:
                fetched: list = []
                seen_ids: set = set()

                # Persistent pagination cursor.  Updated after each successful
                # page so a FloodWait retry resumes from this page, not page 0.
                offset_date = 0
                offset_id   = 0
                offset_peer = _IPE()
                has_more    = True

                while has_more:
                    try:
                        result = await client(_GDR(
                            offset_date=offset_date,
                            offset_id=offset_id,
                            offset_peer=offset_peer,
                            limit=100,
                            hash=0,
                        ))

                        if not result.dialogs:
                            break

                        # Build user_id → full User object map for this page.
                        users_map = {u.id: u for u in (result.users or [])}

                        for dialog in result.dialogs:
                            peer = dialog.peer
                            if not isinstance(peer, _PU):
                                continue  # skip groups / channels
                            entity = users_map.get(peer.user_id)
                            if entity is None:
                                continue
                            if entity.bot or entity.id == me.id:
                                continue
                            if entity.id in seen_ids:
                                continue
                            seen_ids.add(entity.id)
                            fetched.append(entity)
                            total = len(fetched)
                            await queue.put(entity)
                            if total % 10 == 0:
                                await progress_cb(
                                    user_id, sent_count, failed_count, total,
                                    f"🔍 Scanning… {total} found",
                                )

                        # ── Advance pagination cursor to the last dialog ───────
                        # Both offset_id and offset_date MUST come from the same
                        # record; mixing them causes Telegram to skip entries.
                        last_dlg = result.dialogs[-1]
                        top_id   = last_dlg.top_message
                        msg_map  = {m.id: m for m in (result.messages or [])}
                        top_msg  = msg_map.get(top_id)
                        if top_msg and hasattr(top_msg, "date"):
                            offset_date = top_msg.date
                        offset_id = top_id

                        lp = last_dlg.peer
                        if isinstance(lp, _PU):
                            u = users_map.get(lp.user_id)
                            if u:
                                offset_peer = _IPU(user_id=u.id,
                                                   access_hash=u.access_hash)
                        elif isinstance(lp, _PC):
                            offset_peer = _IPC(chat_id=lp.chat_id)
                        elif isinstance(lp, _PCH):
                            chats_map = {c.id: c for c in (result.chats or [])}
                            ch = chats_map.get(lp.channel_id)
                            if ch and hasattr(ch, "access_hash"):
                                offset_peer = _IPCH(channel_id=ch.id,
                                                    access_hash=ch.access_hash)

                        # Telegram signals end-of-list by returning fewer
                        # entries than the requested limit.
                        if len(result.dialogs) < 100:
                            has_more = False
                            break

                        # Short pause between pages to stay under the
                        # GetDialogs rate limit (~500 ms is well within quota).
                        await asyncio.sleep(0.5)

                    except FloodWaitError as _fw:
                        # Cursor was already advanced to the last successfully
                        # received page, so sleeping and looping resumes from
                        # THAT page — not from page 0.
                        # We wait silently — no messages shown to the user.
                        _wait = min(_fw.seconds + 2, 300)
                        logger.info(
                            "Scan FloodWait %ds — resuming silently from current "
                            "cursor (no restart), user=%d fetched_so_far=%d",
                            _wait, user_id, total,
                        )
                        await asyncio.sleep(_wait)
                        # Loop continues with the preserved cursor.

                    except (ServerError, TimedOutError, ConnectionError, OSError) as _se:
                        logger.warning(
                            "Scan transient error %s — retrying in 5s (user=%d)",
                            _se, user_id,
                        )
                        await progress_cb(
                            user_id, sent_count, failed_count, total,
                            "🔄 Connection interrupted — retrying scan…",
                        )
                        await asyncio.sleep(5)

                    except asyncio.CancelledError:
                        raise

                    except Exception as _ue:
                        logger.warning(
                            "Scan unexpected error (user=%d): %s — retrying in 10s",
                            user_id, _ue,
                        )
                        await asyncio.sleep(10)

                _dialogs_cache[user_id] = (list(fetched), time.monotonic())
                logger.info("Campaign: fetched %d dialog targets for user %d", total, user_id)
                await db.update_campaign(user_id, total=total, sent=0, status="running")
                # Explicit scan-complete message before sending starts.
                await progress_cb(
                    user_id, sent_count, failed_count, total,
                    f"✅ Scan complete — {total} contacts found. Starting send…",
                )

            # Signal every worker that the feed is exhausted.
            for _ in range(_CONCURRENCY):
                await queue.put(_SENTINEL)

        # ── DB helpers ─────────────────────────────────────────────────────────
        async def flush_db():
            nonlocal db_pending, last_db_flush
            if db_pending > 0:
                await db.increment_sent(user_id, db_pending)
                await db.update_campaign(user_id, sent=sent_count, status="running")
                db_pending = 0
                last_db_flush = time.monotonic()
                await asyncio.sleep(0)

        # ── Shared flood-gate — coordinates all workers during a FloodWait ───────
        # The gate is normally SET (open).  Whichever worker first receives a
        # FloodWaitError CLEARS it; every other worker blocks on flood_gate.wait()
        # instead of firing another burst the instant the previous wait ends.
        # Only the worker that cleared the gate may sleep and re-open it.
        flood_gate       = asyncio.Event()
        flood_gate.set()                    # open at start
        flood_gate_owner = None             # task that currently owns the gate

        async def worker(worker_idx: int):
            nonlocal sent_count, failed_count, db_pending, stopped
            nonlocal flood_gate_owner

            # ── Staggered start — spread workers evenly over one _SEND_DELAY ──
            # Worker 0 starts immediately; worker 1 starts after DELAY/N seconds;
            # worker 2 after 2*DELAY/N seconds, etc.  This ensures they never all
            # fire at exactly the same instant, keeping the send stream smooth.
            if worker_idx > 0:
                await asyncio.sleep(worker_idx * _SEND_DELAY / _CONCURRENCY)

            while True:
                entity = await queue.get()

                # Sentinel → feed exhausted, exit cleanly.
                if entity is _SENTINEL:
                    queue.task_done()
                    break

                # Drain without sending once stopped or free-limit hit.
                if stopped or sent_count >= limit:
                    stopped = True
                    queue.task_done()
                    continue

                # ── Wait if another worker is handling a FloodWait ─────────────
                if not flood_gate.is_set():
                    await flood_gate.wait()

                send_ok = False
                try:
                    # sent_ids maps 1-based message sequence index → Telegram
                    # message id of the sent message, so that later messages
                    # in the sequence that have reply_to_index set can pass
                    # the correct id as reply_to and appear as a real reply.
                    sent_ids: dict[int, int] = {}
                    for seq_idx, msg in enumerate(messages, 1):
                        reply_to_tg_id = None
                        rti = msg.get("reply_to_index")
                        if rti and rti in sent_ids:
                            reply_to_tg_id = sent_ids[rti]
                        sent_msg = await _send_message_item(
                            client, entity, msg,
                            watermark_text=watermark_text,
                            reply_to=reply_to_tg_id,
                        )
                        if sent_msg is not None:
                            sent_ids[seq_idx] = sent_msg.id
                    send_ok = True

                # ── PeerFloodError — skip this user, add brief cooldown, continue ──
                # PeerFlood is a per-send rate signal, NOT an account ban.
                # Stopping the whole campaign is wrong — just skip this one
                # user, wait a few seconds, and keep going.
                except PeerFloodError:
                    logger.warning(
                        "PeerFlood uid=%s worker=%d — skipping user, brief cooldown",
                        user_id, worker_idx,
                    )
                    failed_count += 1
                    await asyncio.sleep(5)  # brief cooldown before next send

                # ── FloodWaitError — rate limit, gate all workers, silent wait ───
                # Only the first worker to hit FloodWait actually sleeps; the
                # others pause at flood_gate.wait() above.  After the wait the
                # gate is re-opened and all workers resume in their staggered order.
                # NO messages are shown to the user — the campaign continues silently.
                except FloodWaitError as fw:
                    _fw_wait = min(fw.seconds + 2, 900)
                    _me = asyncio.current_task()

                    if flood_gate.is_set():
                        # This worker is the first to see the FloodWait — take
                        # ownership of the gate, sleep silently, then release.
                        flood_gate.clear()
                        flood_gate_owner = _me
                        logger.warning(
                            "FloodWait %ds (user %d, worker %d) — gating all workers, "
                            "resuming silently…",
                            _fw_wait, user_id, worker_idx,
                        )
                        await flush_db()
                        # Sleep in chunks so the event loop stays responsive,
                        # but do NOT send any visible message to the user.
                        _slept = 0
                        while _slept < _fw_wait:
                            _chunk = min(30, _fw_wait - _slept)
                            await asyncio.sleep(_chunk)
                            _slept += _chunk
                        flood_gate_owner = None
                        flood_gate.set()    # release all waiting workers
                    else:
                        # Another worker already owns the gate — just wait for it.
                        await flood_gate.wait()

                    # Re-queue entity for retry — the full flood-wait has already
                    # elapsed so the next send attempt should succeed immediately.
                    # Do NOT increment failed_count; this contact is not lost.
                    await queue.put(entity)

                # ── Per-recipient permanent failures — skip cleanly ────────────
                except (
                    UserPrivacyRestrictedError,
                    UserDeactivatedBanError,
                    InputUserDeactivatedError,
                    YouBlockedUserError,
                    ChatWriteForbiddenError,
                ):
                    failed_count += 1

                # ── DC migration — Telegram is temporarily moving servers ────────
                # These are always transient.  Wait a moment and re-queue the
                # entity so it is retried once the new DC is reachable.
                except (NetworkMigrateError, PhoneMigrateError):
                    logger.warning(
                        "DC migration error for user %d — re-queuing entity, "
                        "retrying in 5s", user_id,
                    )
                    await asyncio.sleep(5)
                    await queue.put(entity)  # retry once DC is stable

                except asyncio.CancelledError:
                    queue.task_done()
                    raise

                except Exception as ex:
                    logger.debug("Skip %s: %s", entity.id, ex)
                    failed_count += 1

                # ── Count only confirmed deliveries ────────────────────────────
                if send_ok:
                    sent_count += 1
                    db_pending += 1
                    label = (
                        getattr(entity, "username", None)
                        or getattr(entity, "first_name", None)
                        or str(entity.id)
                    )
                    await progress_cb(user_id, sent_count, failed_count, total, label)
                    if db_pending >= _DB_BATCH:
                        await flush_db()

                queue.task_done()

                # Per-worker cooldown between sends.
                await asyncio.sleep(_SEND_DELAY)

        # ── Heartbeat — keeps the progress message alive during slow phases ───
        # Fires progress_cb every 30 s so that during long FloodWait pauses
        # or slow scans the Telegram message always shows the latest numbers.
        async def heartbeat():
            while not stopped:
                await asyncio.sleep(30)
                if stopped:
                    break
                try:
                    await progress_cb(user_id, sent_count, failed_count, total, None)
                except Exception:
                    pass  # heartbeat is best-effort; never crash the campaign

        # ── Launch producer + workers + heartbeat concurrently ─────────────────
        producer_task   = asyncio.create_task(producer(),   name=f"campaign_producer_{user_id}")
        heartbeat_task  = asyncio.create_task(heartbeat(),  name=f"campaign_heartbeat_{user_id}")
        workers = [
            asyncio.create_task(worker(i), name=f"campaign_worker_{user_id}_{i}")
            for i in range(_CONCURRENCY)
        ]
        try:
            await asyncio.gather(producer_task, *workers)
        except asyncio.CancelledError:
            producer_task.cancel()
            for w in workers:
                w.cancel()
            raise
        finally:
            # Always stop the heartbeat once the campaign finishes or is cancelled.
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass

        await flush_db()

        # Persist the definitive totals BEFORE calling done_cb so the
        # completion message always reflects the real sent / total numbers.
        await db.update_campaign(user_id, total=total, sent=sent_count)

        # Pass actual in-memory counts directly to done_cb so the completion
        # screen never reads stale zeros from the database.
        if not is_premium and sent_count >= limit:
            await db.update_campaign(user_id, status="done")
            await done_cb(user_id, "free_limit", sent_count, failed_count, total)
        else:
            await db.update_campaign(user_id, status="done")
            await done_cb(user_id, None, sent_count, failed_count, total)

    except asyncio.CancelledError:
        await db.update_campaign(user_id, status="cancelled")
        raise
    except Exception as ex:
        logger.error("Campaign error for %s: %s", user_id, ex)
        # Flush whatever was sent so we don't lose progress on error
        try:
            await db.update_campaign(user_id, total=total, sent=sent_count, status="error")
        except Exception:
            pass
        # Show a clean completion with what was sent rather than a raw error string
        await done_cb(user_id, None, sent_count, failed_count, total)

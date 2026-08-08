"""
Ads Logs Bot — real-time per-user advertisement delivery feed.

Each user sees ONLY their own ad delivery logs — complete isolation guaranteed
by routing each queue event exclusively to the subscriber whose Telegram user ID
matches the event's owner_id.  No cross-user data leakage is possible.

Activate by setting ADS_LOGS_BOT_TOKEN as an environment variable
(required at startup — see config.py).

Users subscribe by sending /start.  Live log lines are pushed by
userbot.py via live_log.emit_line() / live_log.emit_instant(), each
tagged with the owner's Telegram user_id.

Every delivery event is sent as its own individual Telegram message:

  Success:
    ✅ Delivered Successfully
    ━━━━━━━━━━━━━━━━━━━━━━
    👤 Name: John Doe
    📊 Status: Success ✅

    This delivery was completed successfully.

  Failure:
    ❌ Delivery Failed
    ━━━━━━━━━━━━━━━━━━━━━━
    👤 Name: Alex
    📊 Status: Failed ❌

    Reason:
    User has deleted their account.

  Cycle start / end / stats messages are also sent individually.
"""
import asyncio
import json
import logging

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

import database as db
import live_log

logger = logging.getLogger(__name__)

_app: Application | None = None
_consumer_task: asyncio.Task | None = None


# ── Subscription ──────────────────────────────────────────────────────────────

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Subscribe this user to their own live ad log feed."""
    user_id = update.effective_user.id
    live_log.add_subscriber(user_id)

    # Persist updated subscriber list to DB so it survives restarts.
    subs = list(live_log.get_subscribers())
    await db.set_setting("logs_bot_subscribers", json.dumps(subs))

    await update.message.reply_text(
        "📊 *Ads Logs — Your Personal Live Feed*\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "✅ *Subscribed!*  Your ad delivery logs will appear here in real-time.\n\n"
        "🔒 *Privacy Guarantee:*\n"
        "You only see logs from *your own* ads — never anyone else's.\n"
        "Every log is routed exclusively to its owner.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "📡 *What you'll see:*\n\n"
        "  🔍 `Scanning dialogs` — target discovery started\n"
        "  🔄 `Cycle Started` — send round begins with totals\n"
        "  ✅ `Delivered Successfully` — name + confirmation\n"
        "  ❌ `Delivery Failed` — name + exact reason\n"
        "  📊 `Live Stats` — periodic progress (every 30 s)\n"
        "  💬 `Ad reply` — someone replied to your ad\n"
        "  📣 `Ad mention` — someone mentioned your account\n"
        "  📋 `Cycle Complete` — full summary per round\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n"
        "Each event arrives as its own separate message so nothing gets lost.\n\n"
        "🔁 Logs continue automatically across every cycle.\n\n"
        "_Keep this chat open — no further action needed._",
        parse_mode="Markdown",
    )


# ── Private delivery ──────────────────────────────────────────────────────────

async def _send_to_owner(app: Application, owner_id: int, text: str) -> None:
    """Deliver a log message exclusively to the subscriber matching owner_id.

    This is the sole routing point — every log message passes through here.
    A subscriber only receives messages where their user_id == owner_id,
    making cross-user log leakage structurally impossible.
    """
    if owner_id not in live_log.get_subscribers():
        return
    try:
        await app.bot.send_message(owner_id, text, parse_mode="Markdown")
    except Exception as e:
        logger.debug("LogsBot → %s send error: %s", owner_id, e)


# ── Consumer ──────────────────────────────────────────────────────────────────

async def _consumer(app: Application) -> None:
    """
    Drain the shared live-log queue and route each event exclusively to the
    subscriber whose user_id matches the event's owner_id.

    Queue item format: (kind, text, owner_id)
      • "line"    — individual delivery result (success / failure)
      • "instant" — cycle-level message (start / stats / complete)

    Both kinds are routed the same way: one message, one recipient.
    """
    queue = live_log._queue
    if queue is None:
        return

    while True:
        try:
            _kind, text, owner_id = await queue.get()
            queue.task_done()
            await _send_to_owner(app, owner_id, text)

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning("LogsBot consumer error: %s", e)
            await asyncio.sleep(1)


# ── Lifecycle ─────────────────────────────────────────────────────────────────

def build_app(token: str) -> Application:
    global _app
    _app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .connect_timeout(60)
        .read_timeout(60)
        .write_timeout(60)
        .pool_timeout(60)
        .build()
    )
    _app.add_handler(CommandHandler("start", cmd_start))
    return _app


async def start_consumer(app: Application) -> None:
    global _consumer_task
    _consumer_task = asyncio.create_task(
        _consumer(app), name="logs_bot_consumer"
    )


async def stop_consumer() -> None:
    global _consumer_task
    if _consumer_task and not _consumer_task.done():
        _consumer_task.cancel()
        try:
            await _consumer_task
        except asyncio.CancelledError:
            pass
        _consumer_task = None

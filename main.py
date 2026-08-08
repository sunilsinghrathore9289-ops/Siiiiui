"""
Launcher — validates environment variables, API credentials, initialises DB,
then runs both bots (and optionally the Ads Logs Bot) concurrently.

All configuration is read from environment variables (see config.py).
The bot will exit immediately with a clear error list if any required
variable is missing — there are no silent defaults.

concurrent_updates=True is set on both Application instances so that
100 simultaneous users are all served in parallel instead of sequentially.
"""
import asyncio
import json
import logging

from telethon import TelegramClient
from telethon.errors import ApiIdInvalidError

# config.py validates all 9 required env vars and exits with a clear
# error message if any are missing — nothing below runs if that check fails.
import database as db
import bot as user_bot_module
import admin_bot as admin_bot_module
import live_log
import logs_bot as logs_bot_module
from config import (
    API_ID, API_HASH, SESSIONS_DIR,
    GMAIL_ADDRESS, GMAIL_APP_PASSWORD,
    ADS_LOGS_BOT_TOKEN,
)

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)


async def validate_api_credentials() -> bool:
    """
    Connect a temporary Telethon client to verify API_ID + API_HASH are valid.
    Returns True if valid, False (and logs the problem) if not.
    """
    import os, glob
    test_session = os.path.join(SESSIONS_DIR, "_cred_test")
    client = TelegramClient(test_session, API_ID, API_HASH)
    try:
        logger.info(f"Validating Telethon credentials (API_ID={API_ID})…")
        await client.connect()
        await client.get_me()
        logger.info("✅ API credentials are valid.")
        return True
    except ApiIdInvalidError:
        logger.error(
            "❌ TELEGRAM_API_ID / TELEGRAM_API_HASH are INVALID.\n"
            f"   API_ID in use : {API_ID}\n"
            "   Go to https://my.telegram.org → 'API development tools'\n"
            "   Copy the exact api_id (number) and api_hash (hex string)\n"
            "   and update your Railway environment variables."
        )
        return False
    except Exception as ex:
        logger.warning(f"Credential check skipped due to network/auth error: {ex}")
        return True
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass
        import glob, os as _os
        for f in glob.glob(test_session + "*"):
            try:
                _os.remove(f)
            except Exception:
                pass


async def main():
    # 1. Initialise the live-log queue immediately so userbot can emit safely.
    live_log.init()

    # 2. Validate Telethon API credentials up-front
    ok = await validate_api_credentials()
    if not ok:
        logger.error(
            "Bots will still attempt to start but 'Add Account' will fail "
            "until TELEGRAM_API_ID / TELEGRAM_API_HASH are fixed in Railway."
        )

    # 3. Initialise DB tables before either bot starts handling updates
    await db.init_db()
    logger.info("Database initialised.")

    # 4. Restore Ads Logs Bot subscribers from DB into the live-log module
    _raw_subs = await db.get_setting("logs_bot_subscribers", "[]")
    try:
        _sub_ids = json.loads(_raw_subs)
        live_log.load_subscribers([int(i) for i in _sub_ids])
        if _sub_ids:
            logger.info(f"✅ Ads Logs Bot: restored {len(_sub_ids)} subscriber(s).")
    except Exception:
        pass

    # 5. Seed Gmail credentials into gmail_checker.
    #    Priority order:
    #      a) DB-saved value (admin changed it via Admin Bot)  ← highest
    #      b) Environment variable (Railway config)            ← fallback
    import gmail_checker
    saved_gmail      = await db.get_setting("gmail_address",      "")
    saved_gmail_pass = await db.get_setting("gmail_app_password", "")

    gmail_checker.GMAIL_ADDRESS      = saved_gmail      or GMAIL_ADDRESS
    gmail_checker.GMAIL_APP_PASSWORD = saved_gmail_pass or GMAIL_APP_PASSWORD

    if gmail_checker.GMAIL_ADDRESS and gmail_checker.GMAIL_APP_PASSWORD:
        logger.info(
            f"✅ Gmail auto-verification ready → {gmail_checker.GMAIL_ADDRESS}"
            + (" (overridden from DB)" if saved_gmail else " (from env var)")
        )
    else:
        logger.warning(
            "⚠️  Gmail credentials are not configured. "
            "Automatic payment verification will not work. "
            "Set GMAIL_ADDRESS and GMAIL_APP_PASSWORD in Railway variables."
        )

    # 6. Load custom buttons and plans into the user bot's in-memory cache
    await user_bot_module.reload_custom_buttons()
    logger.info("Custom buttons loaded.")
    await user_bot_module.reload_plans()
    logger.info("Plans loaded.")

    # 7. Resolve Ads Logs Bot token — DB value wins over env var
    _logs_token_db = await db.get_setting("ads_logs_bot_token", "")
    _logs_token    = _logs_token_db or ADS_LOGS_BOT_TOKEN

    # 8. Build all bot applications
    user_app  = user_bot_module.build_app()
    admin_app = admin_bot_module.build_app()
    logs_app  = logs_bot_module.build_app(_logs_token) if _logs_token else None

    if logs_app:
        logger.info("✅ Ads Logs Bot token found — live log streaming enabled.")
    else:
        # This branch is only reached when the DB token override is blank AND
        # config.ADS_LOGS_BOT_TOKEN is empty — should not happen because the
        # startup check in config.py now requires it. Left as a safety net.
        logger.warning(
            "⚠️  ADS_LOGS_BOT_TOKEN resolved to empty — Ads Logs Bot is disabled. "
            "Check your Railway Variables and ensure ADS_LOGS_BOT_TOKEN is set."
        )

    # 9. Initialise and start all bots
    await user_app.initialize()
    await admin_app.initialize()
    if logs_app:
        await logs_app.initialize()

    await user_app.start()
    await admin_app.start()
    if logs_app:
        await logs_app.start()

    await user_app.updater.start_polling(
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query"],
    )
    await admin_app.updater.start_polling(
        drop_pending_updates=True,
        allowed_updates=["message", "callback_query"],
    )
    if logs_app:
        await logs_app.updater.start_polling(
            drop_pending_updates=True,
            allowed_updates=["message"],
        )
        await logs_bot_module.start_consumer(logs_app)
        logger.info("✅ Ads Logs Bot polling started — consumer running.")

        # Auto-save the logs bot username to the DB so the user-facing
        # "📊 Ads Logs" button can build the correct t.me/ link without
        # the admin having to set it manually via the settings panel.
        try:
            logs_me = await logs_app.bot.get_me()
            if logs_me.username:
                await db.set_setting("ads_logs_bot_username", logs_me.username)
                logger.info(f"✅ Ads Logs Bot username auto-saved: @{logs_me.username}")
        except Exception as _e:
            logger.warning(f"⚠️  Could not auto-save Ads Logs Bot username: {_e}")

    bot_count = 3 if logs_app else 2
    logger.info(
        f"✅ {bot_count} bot(s) running with concurrent_updates=True — "
        "all users served in parallel."
    )

    try:
        await asyncio.Event().wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        logger.info("Shutting down…")
        if logs_app:
            await logs_bot_module.stop_consumer()
            await logs_app.updater.stop()
        await user_app.updater.stop()
        await admin_app.updater.stop()
        if logs_app:
            await logs_app.stop()
            await logs_app.shutdown()
        await user_app.stop()
        await admin_app.stop()
        await user_app.shutdown()
        await admin_app.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
